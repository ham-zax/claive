"""Plan managed worktree delivery and compare the candidate with verified inputs."""
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile

from claivelib import acceptance
from claivelib.engine import entry_for_path


def _git(workspace, *args):
    result = subprocess.run(
        ["git", "-C", str(workspace), *args], capture_output=True, timeout=60,
    )
    if result.returncode:
        detail = os.fsdecode(result.stderr).strip()
        raise ValueError(f"git {args[0]} failed in {workspace}: {detail}")
    return result.stdout


def _paths(output):
    return {os.fsdecode(path) for path in output.split(b"\0") if path}


def _entry_at_commit(target, commit, rel):
    result = _git(target, "--literal-pathspecs", "ls-tree", "-z", commit, "--", rel)
    if not result:
        return None
    metadata, _, _ = result.partition(b"\t")
    mode, kind, oid = metadata.split()
    if kind != b"blob":
        raise ValueError(f"unsupported worktree baseline entry: {rel}")
    blob = _git(target, "cat-file", "blob", os.fsdecode(oid))
    if mode == b"120000":
        return ["symlink", os.fsdecode(blob)]
    return ["file", hashlib.sha256(blob).hexdigest(), int(mode, 8) & 0o777]


def normalized_entry(entry):
    if entry is None:
        return None
    if entry[0] == "file":
        return ("file", entry[1], bool(entry[2] & 0o100))
    return tuple(entry)


def safe_path(root, rel):
    """Resolve a file path without following symlinked parent directories."""
    relative = Path(rel)
    parts = relative.parts
    if not parts or relative.is_absolute() or ".." in parts or ".git" in parts:
        raise ValueError(f"unsafe relative path: {rel}")
    parent = root
    for part in parts[:-1]:
        parent = parent / part
        if parent.is_symlink():
            raise ValueError(f"unsafe symlinked parent directory in destination: {parent}")
        if parent.exists() and not parent.is_dir():
            raise ValueError(f"non-directory parent in destination: {parent}")
    return root / relative


def _entry(path):
    entry = entry_for_path(path)
    if entry is None and os.path.lexists(path):
        raise ValueError(f"unsupported worktree apply path type: {path}")
    return entry


@dataclass
class Plan:
    changes: dict = field(default_factory=dict)
    parent_entries: dict = field(default_factory=dict)
    conflicts: list = field(default_factory=list)

    @property
    def applied(self):
        return [path for path, entry in self.changes.items() if entry is not None]

    @property
    def deleted(self):
        return [path for path, entry in self.changes.items() if entry is None]


def plan(job_dir, source, target, base, owned=None, *, source_snapshot=None, target_snapshot=None):
    """Derive cumulative transfers from the first turn and the carried dirty baseline."""
    source, target = Path(source), Path(target)
    before_path = job_dir / "evidence" / "turn-0001" / "before.json"
    before = json.loads(before_path.read_text())["files"] if before_path.is_file() else None
    carried_path = job_dir / "carried-baseline.json"
    carried = json.loads(carried_path.read_text())["dirty_files"] if carried_path.is_file() else {}
    candidates = _paths(_git(target, "ls-files", "--others", "--exclude-standard", "-z"))
    if base:
        candidates.update(_paths(_git(target, "diff", "--name-only", "--no-renames", "-z", base, "--")))
    # A carried untracked file can have been deleted, or can now match an ignore rule.
    ignored = acceptance.gitignored_paths(target)
    candidates.update(path for path in carried if not acceptance._is_ignored_path(path, ignored))
    candidates = sorted(acceptance.filter_noise_paths(candidates, workspace=target, job_dir=job_dir))
    if owned is not None:
        excluded = set(acceptance.violations(candidates, owned))
        candidates = [rel for rel in candidates if rel not in excluded]

    result = Plan()
    for rel in candidates:
        target_path = safe_path(target, rel)
        if rel in carried:
            initial = carried[rel]
        elif before is not None:
            initial = before.get(rel)
        else:
            initial = _entry_at_commit(target, base, rel) if base else None
        worker = _entry(target_path)
        if normalized_entry(worker) == normalized_entry(initial):
            continue
        source_path = safe_path(source, rel)
        parent = _entry(source_path)
        if target_snapshot is not None and worker != target_snapshot["files"].get(rel):
            raise ValueError(f"worker workspace changed while planning delivery: {rel}")
        if source_snapshot is not None and parent != source_snapshot["files"].get(rel):
            raise ValueError(f"source workspace changed while planning delivery: {rel}")
        if normalized_entry(parent) == normalized_entry(worker):
            continue
        if normalized_entry(parent) != normalized_entry(initial):
            result.conflicts.append(rel)
        # Application keeps existing permission bits when the executable bit agrees.
        if (parent and worker and parent[0] == worker[0] == "file"
                and (parent[2] & 0o100) == (worker[2] & 0o100)):
            worker = ["file", worker[1], parent[2]]
        result.parent_entries[rel] = parent
        result.changes[rel] = worker
    return result


def delivery_paths(paths, workspace, owned):
    """Keep the per-turn changes which could satisfy a delivery requirement."""
    paths = acceptance.filter_gitignored_paths(paths, workspace=workspace)
    if owned is None:
        return paths
    excluded = set(acceptance.violations(paths, owned))
    return [rel for rel in paths if rel not in excluded]


def _input_files(files):
    return {rel: entry for rel, entry in files.items() if not acceptance._is_verifier_byproduct(rel)}


def _linked_directories(workspace, source):
    workspace, source = Path(workspace), Path(source)
    links = {}
    for rel in acceptance._linked_dep_prefixes(workspace=workspace):
        worker_path = safe_path(workspace, rel)
        parent_path = safe_path(source, rel)
        if (not worker_path.is_symlink() or worker_path.resolve() != parent_path.resolve()
                or not parent_path.is_dir() or parent_path.is_symlink()):
            raise ValueError(f"linked dependency no longer matches the parent directory: {rel}")
        links[rel] = parent_path
    return links


def _with_linked_files(files, links, source_files):
    if not links:
        return files
    prefixes = set(links)
    for link in links:
        files.pop(link, None)
    files.update({rel: entry for rel, entry in source_files.items()
                  if acceptance._is_ignored_path(rel, prefixes)})
    return files


def _fingerprint(files):
    serialized = json.dumps(files, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(serialized.encode("ascii")).hexdigest()


def _git_inputs(workspace):
    head = _git(workspace, "rev-parse", "HEAD").strip().decode("ascii")
    branch = os.fsdecode(_git(workspace, "rev-parse", "--symbolic-full-name", "HEAD").strip())
    index = hashlib.sha256(_git(workspace, "ls-files", "--stage", "-z")).hexdigest()
    return {"head": head, "branch": branch, "index": index}


def check_inputs(snapshot):
    return {"files": _fingerprint(_input_files(snapshot["files"]))}


@contextmanager
def verification_copy(workspace, snapshot, source, *, with_git=False):
    """Make an isolated copy of the exact file inputs, with parent Git state when requested."""
    def ignored(_directory, names):
        return {name for name in names if name == ".git" or acceptance._is_verifier_byproduct(name)}

    with tempfile.TemporaryDirectory(prefix="claive-delivery-") as scratch:
        candidate = Path(scratch) / "workspace"
        shutil.copytree(workspace, candidate, symlinks=True, ignore=ignored)
        links = _linked_directories(workspace, source)
        files = _input_files(snapshot["files"])
        if links:
            source_files = _input_files(acceptance.snapshot(source)["files"])
            _with_linked_files(files, links, source_files)
            for rel, parent in links.items():
                (candidate / rel).unlink()
                shutil.copytree(parent, candidate / rel, symlinks=True, ignore=ignored)
        for link in candidate.rglob("*"):
            if link.is_symlink() and not link.resolve().is_relative_to(candidate):
                raise ValueError(f"unsafe delivery verification symlink: {link.relative_to(candidate)}")
        for rel, entry in files.items():
            if entry[0] != "file":
                continue
            copied = safe_path(candidate, rel)
            if entry_for_path(copied) != entry:
                raise ValueError(f"file changed while preparing delivery verification: {rel}")
            parent_path = safe_path(Path(source), rel)
            try:
                mode = parent_path.lstat().st_mode
            except FileNotFoundError:
                continue
            if stat.S_ISREG(mode) and (mode & 0o100) == (entry[2] & 0o100):
                mode &= 0o777
                copied.chmod(mode)
                files[rel] = ["file", entry[1], mode]
        inputs = {"files": _fingerprint(files)}
        if with_git:
            git_inputs = _git_inputs(source)
            if _git(source, "rev-parse", "--shared-index-path").strip():
                raise ValueError("delivery verification cannot reproduce a split Git index")
            metadata = Path(scratch) / "metadata"
            _git(source, "clone", "--quiet", "--shared", "--no-checkout", ".", str(metadata))
            shutil.move(metadata / ".git", candidate / ".git")
            _git(candidate, "remote", "remove", "origin")
            branch = git_inputs["branch"]
            if branch == "HEAD":
                _git(candidate, "update-ref", "--no-deref", "HEAD", git_inputs["head"])
            else:
                _git(candidate, "update-ref", branch, git_inputs["head"])
                _git(candidate, "symbolic-ref", "HEAD", branch)
            index = Path(os.fsdecode(_git(source, "rev-parse", "--path-format=absolute", "--git-path", "index").rstrip(b"\n")))
            if index.is_file():
                shutil.copyfile(index, candidate / ".git" / "index")
            if _git_inputs(candidate) != git_inputs or _git_inputs(source) != git_inputs:
                raise ValueError("parent Git state changed while preparing delivery verification")
            inputs["git"] = git_inputs
        yield candidate, inputs


def candidate_blockers(source, target, transfer, source_snapshot, target_snapshot, required_checks):
    """Require the cumulative candidate to match the inputs seen by required checks."""
    if not required_checks:
        return []
    candidate = _input_files(source_snapshot["files"])
    worker = _with_linked_files(_input_files(target_snapshot["files"]),
                                _linked_directories(target, source), candidate)
    for rel, entry in transfer.changes.items():
        if entry is None:
            candidate.pop(rel, None)
        else:
            candidate[rel] = entry
    differs = sorted(rel for rel in candidate.keys() | worker.keys()
                     if normalized_entry(candidate.get(rel)) != normalized_entry(worker.get(rel)))
    if differs:
        return ["proposed delivery differs from the verified worktree: " + ", ".join(differs[:8])]
    if any(entry[0] == "directory" for entry in worker.values()):
        return ["delivery verification cannot establish inputs in nested repositories or submodules"]
    fingerprint = _fingerprint(candidate)
    blockers = []
    for check in required_checks:
        verified = check.get("delivery_inputs") or {}
        if check.get("delivery_error"):
            blockers.append(f"delivery verification check {check['name']!r} could not pass in the parent Git context: "
                            + check["delivery_error"])
        elif verified.get("files") != fingerprint:
            blockers.append(f"delivery inputs for verification check {check['name']!r} are missing or stale; rerun claive verify")
        elif "git" in verified and verified["git"] != _git_inputs(source):
            blockers.append(f"parent HEAD, branch, or index changed since delivery verification for {check['name']!r}")
    return blockers
