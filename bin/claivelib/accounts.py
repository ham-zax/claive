"""Ordered per-engine account profile pools (CODEX_HOME / GEMINI_HOME) and failover policy.

This module manages path-only profile slots, never credentials. It enforces:
- Strict config validation (id + absolute/~ home only; no unknown/credential keys).
- Explicit environment or session overrides pin execution and bypass failover.
- Pre-execution failover only: never replay after tools, output, or completed model steps.
- Shared/policy restrictions and ambiguous errors never trigger cross-profile replay.
- A retained session moves only when its engine can carry it (Codex) and the turn has not started.
- Bounded attempts per turn, temporary on-disk cooldowns, and session-scoped retention.
- Safe, path-free, credential-free telemetry and exhaustion summaries.
"""
from contextlib import contextmanager
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time

PROFILE_ENV_VARS = {
    "codex": "CODEX_HOME",
    "agy": "GEMINI_HOME",
}
PROFILE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
DEFAULT_COOLDOWN_SECONDS = 900.0
MAX_COOLDOWN_SECONDS = 7 * 86400.0
COOLDOWN_FILENAME = "account-cooldowns.json"
LOCK_FILENAME = "account-cooldowns.lock"
STDERR_TAIL_BYTES = 8192

_POOL_KEYS = frozenset({"enabled", "cooldown_seconds", "max_attempts", "profiles"})
_ENTRY_KEYS = frozenset({"id", "home"})

# Failures eligible for pre-execution failover (when no tools/output/model step completed).
ELIGIBLE_REASONS = frozenset({
    "quota",
    "rate_limit",
    "auth",
    "model_access",
    "workspace_unavailable",
    "service_unavailable",
    "profile_missing",
})
# Reasons that should cool down the profile for subsequent launches even when replay is blocked.
COOLDOWN_ALWAYS_REASONS = frozenset({"quota", "rate_limit", "auth", "model_access", "workspace_unavailable"})
# Reasons scoped to a single model rather than the whole account profile.
MODEL_SCOPED_REASONS = frozenset({"model_access"})

# Shared, policy, or ambiguous failures must never bypass restrictions or replay across profiles.
_NON_FAILOVER_PATTERNS = (
    "content policy",
    "safety policy",
    "policy violation",
    "policy restriction",
    "blocked by policy",
    "restricted by policy",
    "denied by policy",
    "disallowed by policy",
    "organization policy",
    "org policy",
    "admin policy",
    "enterprise policy",
    "workspace policy",
    "security policy",
    "usage policy",
    "disabled by your organization",
    "disabled for your organization",
    "disabled by admin",
    "disabled by administrator",
    "moderation",
    "provider-wide",
    "provider wide",
    "service-wide",
    "service wide",
    "system-wide",
    "system wide",
    "platform-wide",
    "platform wide",
    "region-wide",
    "region wide",
    "across all accounts",
    "all accounts",
    "shared quota",
    "shared rate limit",
    "shared limit",
    "global rate limit",
    "global quota",
    "global limit",
    "timed out",
    "request timeout",
    "gateway timeout",
    "deadline exceeded",
    "deadline_exceeded",
    "connection reset",
    "connection aborted",
    "broken pipe",
    "unexpected eof",
    "context length",
    "context window",
    "context_length_exceeded",
    "maximum context",
    "prompt is too long",
    "autocompact",
    "explicitly disabled by the user",
    "workspaces allowlist",
)
_NON_FAILOVER_RE = re.compile(r"\b(?:timeout|time[- ]out)\b")

_QUOTA_PATTERNS = (
    "your workspace is out of credits",
    "workspace is out of credits",
    "out of credits",
    "credits exhausted",
    "usage limit",
    "quota exceeded",
    "exceeded your current quota",
    "insufficient_quota",
    "resource_exhausted",
    "resource exhausted",
    "billing hard limit",
    "plan limit reached",
    "daily limit reached",
    "weekly limit reached",
)

_WORKSPACE_UNAVAILABLE_PATTERNS = (
    "workspace is unavailable",
    "workspace unavailable",
    "workspace not found",
    "workspace is disabled",
    "workspace has been deactivated",
)

_RATE_LIMIT_PATTERNS = (
    "rate limit",
    "rate_limit_exceeded",
    "too many requests",
    "http 429",
    "status 429",
    "status code 429",
    "error code: 429",
    "429 too many requests",
    '"code":429',
    '"code": 429',
)

_AUTH_PATTERNS = (
    "unauthorized",
    "unauthenticated",
    "not authenticated",
    "not logged in",
    "please log in",
    "please login",
    "login required",
    "authentication failed",
    "authentication required",
    "invalid api key",
    "invalid_api_key",
    "invalid token",
    "token expired",
    "expired token",
    "access token could not be refreshed",
    "refresh token",
    "re-authenticate",
    "http 401",
    "status 401",
    "status code 401",
    "401 unauthorized",
)

_MODEL_ACCESS_PATTERNS = (
    "does not have access to model",
    "no access to model",
    "model is not available",
    "model unavailable",
    "model not found",
    "model_not_found",
    "not authorized to use model",
    "not supported when using codex with a chatgpt account",
    "not available for your account",
    "not available on your plan",
    "permission denied for model",
    "permission_denied",
    "http 403",
    "status 403",
    "status code 403",
    "403 forbidden",
)

_SERVICE_UNAVAILABLE_PATTERNS = (
    "http 503",
    "status 503",
    "status code 503",
    "503 service unavailable",
    "service unavailable",
    "temporarily unavailable",
    "server overloaded",
    "currently overloaded",
    "capacity exceeded",
)

_RETRY_AFTER_RE = re.compile(
    r"\bretry[- ]after[:= ]+(\d+(?:\.\d+)?)\s*(?:s|sec|secs|seconds)?\b",
    re.IGNORECASE,
)
_TRY_AGAIN_IN_RE = re.compile(
    r"\btry again in (\d+(?:\.\d+)?)\s*(s|sec|secs|seconds|m|min|mins|minutes|h|hr|hrs|hours)\b",
    re.IGNORECASE,
)


def env_var_for(engine_name):
    return PROFILE_ENV_VARS.get(engine_name)


def _resolve_home(raw):
    return str(Path(os.path.realpath(Path(raw).expanduser())))


def _home_hash(home):
    return hashlib.sha256(_resolve_home(home).encode("utf-8")).hexdigest()[:12]


def validate_config(value, engine_name, where):
    """Validate engines.<name>.account_profiles. Rejects unknown keys and duplicates."""
    if engine_name not in PROFILE_ENV_VARS:
        supported = ", ".join(PROFILE_ENV_VARS)
        raise ValueError(f"{where} is only supported for {supported}")
    if not isinstance(value, dict):
        raise ValueError(f"{where} must be an object")
    unknown = sorted(set(value) - _POOL_KEYS)
    if unknown:
        raise ValueError(f"{where}: unknown keys {', '.join(unknown)}")
    if "enabled" in value and not isinstance(value["enabled"], bool):
        raise ValueError(f"{where}.enabled must be true or false")
    if "cooldown_seconds" in value:
        cooldown = value["cooldown_seconds"]
        if isinstance(cooldown, bool) or not isinstance(cooldown, (int, float)) or not 0 < cooldown <= MAX_COOLDOWN_SECONDS:
            raise ValueError(f"{where}.cooldown_seconds must be a number > 0 and <= {int(MAX_COOLDOWN_SECONDS)}")
    if "max_attempts" in value:
        limit = value["max_attempts"]
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError(f"{where}.max_attempts must be an integer >= 1")
    profiles = value.get("profiles")
    if not isinstance(profiles, list) or not profiles:
        raise ValueError(f"{where}.profiles must be a nonempty list of {{\"id\": ..., \"home\": ...}} objects")
    seen_ids = set()
    seen_homes = set()
    for index, entry in enumerate(profiles):
        item_where = f"{where}.profiles[{index}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{item_where} must be an object")
        extra = sorted(set(entry) - _ENTRY_KEYS)
        if extra:
            raise ValueError(f"{item_where}: unknown keys {', '.join(extra)} (only id and home paths are allowed; no credentials)")
        profile_id = entry.get("id")
        if not isinstance(profile_id, str) or not PROFILE_ID_RE.fullmatch(profile_id):
            raise ValueError(f"{item_where}.id must match [A-Za-z0-9][A-Za-z0-9_.-]{{0,63}}")
        folded_id = profile_id.casefold()
        if folded_id in seen_ids:
            raise ValueError(f"{item_where}.id duplicates profile {profile_id!r}")
        seen_ids.add(folded_id)
        home = entry.get("home")
        if not isinstance(home, str) or not home or home != home.strip() or "\x00" in home:
            raise ValueError(f"{item_where}.home must be a nonempty absolute or ~ directory path")
        if not Path(home).expanduser().is_absolute():
            raise ValueError(f"{item_where}.home must be an absolute or ~ directory path")
        resolved = _resolve_home(home)
        if resolved in seen_homes:
            raise ValueError(f"{item_where}.home duplicates another profile directory")
        seen_homes.add(resolved)


def load_pool(engine_name, policy=None):
    """Return normalized pool dict when configured and enabled, else None."""
    env_var = PROFILE_ENV_VARS.get(engine_name)
    if not env_var:
        return None
    if policy is None:
        from claivelib import config
        policy = config.engine_policy(engine_name)
    raw = policy.get("account_profiles") if isinstance(policy, dict) else None
    if not isinstance(raw, dict) or raw.get("enabled") is False:
        return None
    profiles = [
        {"id": entry["id"], "home": _resolve_home(entry["home"]), "env": env_var}
        for entry in (raw.get("profiles") or [])
    ]
    if not profiles:
        return None
    cooldown = float(raw.get("cooldown_seconds", DEFAULT_COOLDOWN_SECONDS))
    configured_max = raw.get("max_attempts")
    max_attempts = len(profiles) if configured_max is None else min(int(configured_max), len(profiles))
    return {
        "engine": engine_name,
        "env": env_var,
        "cooldown_seconds": cooldown,
        "max_attempts": max_attempts,
        "configured_max_attempts": configured_max if configured_max is not None else len(profiles),
        "profiles": profiles,
    }


def pool_summary(engine_name, policy=None):
    """Safe summary for CLI inspection (no paths or credentials)."""
    pool = load_pool(engine_name, policy=policy)
    if pool is None:
        return None
    return {
        "env": pool["env"],
        "count": len(pool["profiles"]),
        "ids": [p["id"] for p in pool["profiles"]],
        "cooldown_seconds": pool["cooldown_seconds"],
        "max_attempts": pool["max_attempts"],
    }


def pinned_reason(engine_name, *, env=None, engine_env=None, model=None,
                  session_id=None, fork_session_id=None, fork_session_dir=None):
    """Return a concise reason when the pool must be bypassed (pinned), else None."""
    env_var = PROFILE_ENV_VARS.get(engine_name)
    if not env_var:
        return None
    if engine_name == "codex" and model:
        from claivelib.engines.codex import _web_model
        if _web_model(model):
            return "chatgpt-web uses CLAIVE_CODEX_WEB_HOME"
    if fork_session_id or fork_session_dir:
        return "fork keeps source session profile"
    if session_id:
        return "explicit session keeps its profile"
    env_map = os.environ if env is None else env
    raw_env = env_map.get(env_var)
    if isinstance(raw_env, str) and raw_env.strip():
        return f"explicit {env_var} environment override"
    if isinstance(engine_env, dict):
        cfg_env = engine_env.get(env_var)
        if isinstance(cfg_env, str) and cfg_env.strip():
            return f"engines.{engine_name}.env.{env_var} override"
    return None


def _state_base(base=None):
    if base is not None:
        return Path(base)
    from claivelib.cli import root
    return root(create=True)


@contextmanager
def _cooldown_lock(base_path):
    base_path.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = base_path / LOCK_FILENAME
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _load_entries_unlocked(path, now):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, dict):
        return {}
    live = {}
    for key, value in entries.items():
        if not isinstance(value, dict):
            continue
        until = value.get("until")
        if isinstance(until, (int, float)) and not isinstance(until, bool) and until > now:
            live[key] = value
    return live


def _save_entries_unlocked(path, entries):
    payload = json.dumps({"version": 1, "entries": entries}, sort_keys=True, separators=(",", ":"))
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".account-cooldowns-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _entry_key(engine_name, profile_id, model=None):
    return f"{engine_name}:{profile_id}:{model}" if model else f"{engine_name}:{profile_id}"


def read_cooldowns(base=None, now=None):
    """Return active (non-expired) cooldown entries without creating files."""
    now = time.time() if now is None else float(now)
    base_path = Path(base) if base is not None else _state_base(None)
    path = base_path / COOLDOWN_FILENAME
    if not path.is_file():
        return {}
    return _load_entries_unlocked(path, now)


def active_cooldown(engine_name, profile, model=None, *, entries=None, base=None, now=None):
    """Return the controlling active cooldown entry for profile (and optional model), or None."""
    now = time.time() if now is None else float(now)
    if entries is None:
        entries = read_cooldowns(base=base, now=now)
    profile_id = profile["id"] if isinstance(profile, dict) else str(profile)
    expected_hash = _home_hash(profile["home"]) if isinstance(profile, dict) and profile.get("home") else None
    candidates = []
    keys = [_entry_key(engine_name, profile_id)]
    if model:
        keys.append(_entry_key(engine_name, profile_id, model))
    for key in keys:
        item = entries.get(key)
        if not isinstance(item, dict):
            continue
        until = item.get("until")
        if not isinstance(until, (int, float)) or isinstance(until, bool) or until <= now:
            continue
        if expected_hash and item.get("home_hash") and item["home_hash"] != expected_hash:
            continue
        candidates.append(item)
    if not candidates:
        return None
    return max(candidates, key=lambda item: float(item["until"]))


def record_cooldown(engine_name, profile, reason, duration_seconds, *, model=None, base=None, now=None):
    """Persist a temporary cooldown for one profile (model-scoped for model_access)."""
    now = time.time() if now is None else float(now)
    bounded = min(MAX_COOLDOWN_SECONDS, max(1.0, float(duration_seconds)))
    until = now + bounded
    scoped_model = model if reason in MODEL_SCOPED_REASONS and model else None
    key = _entry_key(engine_name, profile["id"], scoped_model)
    base_path = _state_base(base)
    path = base_path / COOLDOWN_FILENAME
    record = {
        "engine": engine_name,
        "profile_id": profile["id"],
        "home_hash": _home_hash(profile["home"]),
        "model": scoped_model,
        "reason": reason,
        "until": round(until, 3),
        "recorded_at": round(now, 3),
    }
    with _cooldown_lock(base_path):
        entries = _load_entries_unlocked(path, now)
        existing = entries.get(key)
        if isinstance(existing, dict) and float(existing.get("until") or 0) > until:
            # Keep a longer existing cooldown (e.g. from an earlier explicit reset_at).
            return existing
        entries[key] = record
        _save_entries_unlocked(path, entries)
    return record


def clear_cooldown(engine_name, profile, *, base=None, now=None):
    """Forget a profile's account-wide cooldown, for example after its limit was reset."""
    now = time.time() if now is None else float(now)
    base_path = _state_base(base)
    path = base_path / COOLDOWN_FILENAME
    with _cooldown_lock(base_path):
        entries = _load_entries_unlocked(path, now)
        if entries.pop(_entry_key(engine_name, profile["id"]), None) is not None:
            _save_entries_unlocked(path, entries)


def reported_reset(engine_name, profile, reason, binary):
    """When the vendor says this exhausted profile works again, or None. Costs no tokens."""
    from claivelib import capabilities
    if engine_name != "codex" or reason not in {"quota", "rate_limit"} or not capabilities.enabled():
        return None
    try:
        return capabilities.codex_account(binary, profile["home"]).get("resets_at")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def format_iso(ts):
    if not isinstance(ts, (int, float)) or isinstance(ts, bool):
        return None
    return datetime.datetime.fromtimestamp(float(ts), tz=datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def read_stderr_tail(stderr_path, start_offset=0):
    """Read only stderr bytes written during the current attempt (bounded tail)."""
    try:
        path = Path(stderr_path)
        size = path.stat().st_size
        begin = max(0, int(start_offset or 0))
        if size <= begin:
            return ""
        read_from = max(begin, size - STDERR_TAIL_BYTES)
        with path.open("rb") as stream:
            stream.seek(read_from)
            return stream.read(size - read_from).decode("utf-8", errors="replace")
    except OSError:
        return ""


def _extract_agy_error_text(stderr_text):
    parts = []
    for line in stderr_text.splitlines():
        if "AGY_ERROR:" not in line:
            continue
        _, raw_json = line.split("AGY_ERROR:", 1)
        try:
            payload = json.loads(raw_json.strip())
        except ValueError:
            continue
        if isinstance(payload, dict):
            for key in ("status", "code", "short_error", "message"):
                val = payload.get(key)
                if val is not None:
                    parts.append(str(val))
    return "\n".join(parts)


def classify_failure(engine_name, *, state, stderr_text="", launch_error=None):
    """Classify an attempt failure into an eligible reason enum, or None if ineligible/ambiguous.

    Never returns an eligible reason for policy/safety/context/timeout/protocol errors.
    """
    if engine_name not in PROFILE_ENV_VARS:
        return None
    if launch_error == "profile_missing":
        return "profile_missing"
    failure_kind = state.get("failure_kind")
    if failure_kind in {"timeout", "stall_timeout", "tool_idle_timeout", "output_truncated",
                        "context_overflow", "protocol", "supervisor"}:
        return None
    if state.get("malformed_events"):
        return None

    chunks = []
    if state.get("terminal_reason"):
        chunks.append(str(state["terminal_reason"]))
    if state.get("error") and not str(state["error"]).startswith("exit="):
        chunks.append(str(state["error"]))
    if stderr_text:
        agy_structured = _extract_agy_error_text(stderr_text)
        if agy_structured:
            chunks.append(agy_structured)
        chunks.append(stderr_text)
    combined = "\n".join(chunks).casefold()

    if any(marker in combined for marker in _NON_FAILOVER_PATTERNS) or _NON_FAILOVER_RE.search(combined):
        return None
    if state.get("quota_exhausted") or any(marker in combined for marker in _QUOTA_PATTERNS):
        return "quota"
    if any(marker in combined for marker in _WORKSPACE_UNAVAILABLE_PATTERNS):
        return "workspace_unavailable"
    if any(marker in combined for marker in _RATE_LIMIT_PATTERNS):
        return "rate_limit"
    if any(marker in combined for marker in _AUTH_PATTERNS):
        return "auth"
    if any(marker in combined for marker in _MODEL_ACCESS_PATTERNS):
        return "model_access"
    if any(marker in combined for marker in _SERVICE_UNAVAILABLE_PATTERNS):
        return "service_unavailable"
    return None


def parse_cooldown_seconds(default_seconds, *, state=None, stderr_text="", now=None):
    """Extract a bounded retry delay from quota_reset_at or retry-after text, else default."""
    now = time.time() if now is None else float(now)
    state = state or {}
    reset_at = state.get("quota_reset_at")
    if isinstance(reset_at, (int, float)) and not isinstance(reset_at, bool):
        delta = float(reset_at) - now
        if delta > 0:
            return min(MAX_COOLDOWN_SECONDS, max(1.0, delta))
    elif isinstance(reset_at, str) and reset_at.strip():
        try:
            parsed = datetime.datetime.fromisoformat(reset_at.strip().replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=datetime.timezone.utc)
            delta = parsed.timestamp() - now
            if delta > 0:
                return min(MAX_COOLDOWN_SECONDS, max(1.0, delta))
        except ValueError:
            pass
    text = f"{state.get('terminal_reason') or ''}\n{stderr_text or ''}"
    match = _RETRY_AFTER_RE.search(text)
    if match:
        seconds = float(match.group(1))
        if seconds > 0:
            return min(MAX_COOLDOWN_SECONDS, max(1.0, seconds))
    match = _TRY_AGAIN_IN_RE.search(text)
    if match:
        amount = float(match.group(1))
        unit = match.group(2).lower()
        factor = 3600.0 if unit.startswith("h") else 60.0 if unit.startswith("m") else 1.0
        if amount > 0:
            return min(MAX_COOLDOWN_SECONDS, max(1.0, amount * factor))
    return min(MAX_COOLDOWN_SECONDS, max(1.0, float(default_seconds)))


def next_available(pool, *, model=None, exclude_ids=(), base=None, now=None):
    """Return (profile_or_None, skipped_cooling_list) respecting pool order and cooldowns."""
    now = time.time() if now is None else float(now)
    entries = read_cooldowns(base=base, now=now)
    excluded = set(exclude_ids)
    skipped = []
    for profile in pool["profiles"]:
        if profile["id"] in excluded:
            continue
        cd = active_cooldown(pool["engine"], profile, model=model, entries=entries, now=now)
        if cd is not None:
            skipped.append({
                "id": profile["id"],
                "reason": cd.get("reason") or "cooldown",
                "until": cd["until"],
            })
            continue
        return profile, skipped
    return None, skipped


def select_initial(engine_name, *, policy=None, model=None, env=None, engine_env=None,
                   session_id=None, fork_session_id=None, fork_session_dir=None, base=None, now=None):
    """Select the initial profile for a new worker launch.

    Returns (selected_profile_or_None, pin_reason_or_None).
    Raises ValueError when a pool is active (unpinned) and every profile is in cooldown.
    """
    pool = load_pool(engine_name, policy=policy)
    if pool is None:
        return None, None
    pin = pinned_reason(
        engine_name, env=env, engine_env=engine_env, model=model,
        session_id=session_id, fork_session_id=fork_session_id, fork_session_dir=fork_session_dir,
    )
    if pin is not None:
        return None, pin
    profile, skipped = next_available(pool, model=model, base=base, now=now)
    if profile is None:
        earliest = min((item["until"] for item in skipped), default=None)
        summary = format_exhaustion(
            engine_name, reason="cooldown", attempted=(), skipped=skipped,
            max_attempts=pool["max_attempts"], earliest_until=earliest,
        )
        raise ValueError(summary)
    return profile, None


def exhaustion_record(*, reason, attempted, skipped, max_attempts, earliest_until=None, blocked_reason=None, profile_id=None):
    record = {
        "reason": reason,
        "attempted": list(attempted),
        "skipped_cooling": [item["id"] for item in skipped],
        "max_attempts": max_attempts,
    }
    if earliest_until is not None:
        record["earliest_reset_at"] = format_iso(earliest_until)
    if blocked_reason:
        record["blocked_reason"] = blocked_reason
    if profile_id:
        record["profile_id"] = profile_id
    return record


def format_exhaustion(engine_name, *, reason, attempted, skipped, max_attempts,
                      earliest_until=None, blocked_reason=None, profile_id=None):
    """Format a concise, safe exhaustion/block message with no paths or credentials."""
    if blocked_reason == "retained_session_pinned":
        return (f"account failover blocked for {engine_name}: retained session is pinned to "
                f"profile {profile_id} ({reason}); cooldown recorded, start a new worker to use another account")
    if blocked_reason == "execution_started":
        return (f"account failover skipped for {engine_name}: profile {profile_id} hit {reason} "
                "after execution started (no replay); cooldown recorded")
    parts = [f"account profiles exhausted for {engine_name} ({reason})"]
    if attempted:
        parts.append(f"attempted {len(attempted)}/{max_attempts}: {', '.join(attempted)}")
    if skipped:
        parts.append(f"cooling: {', '.join(item['id'] for item in skipped)}")
    if earliest_until is not None:
        parts.append(f"earliest retry at {format_iso(earliest_until)}")
    return "; ".join(parts)
