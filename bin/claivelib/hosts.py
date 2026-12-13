"""One SSH connection per selected registry. Only explicit CLI operations cross it."""
import asyncio
import contextlib
import json
import math
import os
from pathlib import Path
import re
import select
import sys
import time

from claivelib import inbox, runtime, status_file, watchers


def configured():
    names = [name.strip() for name in os.getenv("CLAIVE_HOSTS", "").split(",") if name.strip()]
    for name in names:
        if name == "local" or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name):
            raise ValueError(f"invalid SSH alias in CLAIVE_HOSTS: {name!r}")
    return list(dict.fromkeys(["local", *names]))


def _emit(data):
    print(json.dumps(data, separators=(",", ":")), flush=True)


def _observe(ids):
    """Snapshot each ID on its owning machine. EOF ends observation, never the worker."""
    from claivelib import cli
    paths = [cli.job_path(ref) for ref in ids]
    previous = None
    finished = {}
    with watchers.watching(worker_ids=[p.name for p in paths]):
        while True:
            rows = []
            for ref, path in zip(ids, paths):
                if ref in finished:
                    rows.append(finished[ref])
                    continue
                state = cli.load(path)
                row = dict(id=path.name, requested_id=ref, status=state["status"], code=None)
                if cli.is_settled_worker(state, path):
                    row["code"] = cli.outcome_code(state)
                    row["digest"] = inbox.build_digest(dict(row, needs_parent=state.get("needs_parent"),
                                                           label=state.get("label")), state=state)
                    finished[ref] = row
                else:
                    row["preview"] = status_file.read_or_build(path, state)
                rows.append(row)
            if rows != previous:
                _emit(rows)
                previous = rows
            if all(row["code"] is not None for row in rows) or select.select([sys.stdin], [], [], 0.25)[0]:
                return 0


def serve():
    """Private endpoint. Negotiate before reading any launch or mutation request."""
    from claivelib import cli
    provenance = runtime.load_provenance() or {}
    revision = provenance.get("source_revision") or runtime.source_revision(runtime.bin_dir().parent)
    _emit(dict(runtime.capabilities(), revision=revision, drift=runtime.check_drift()["status"]))
    line = sys.stdin.buffer.readline()
    if not line:
        return 0
    request = json.loads(line)
    if request["operation"] == "observe":
        return _observe(request["ids"])
    args = cli.parser().parse_args(request["argv"])
    if args.action == "status":
        args.action = "show"
    if args.action != request["operation"] or args.action not in runtime.HOST_COMMANDS or args.action == "wait":
        raise ValueError("unsupported remote operation")
    if args.action in ("start", "open", "followup"):
        if args.action == "open" and not args.detach:
            raise ValueError("remote open requires --detach")
        if args.prompt_file:
            args.prompt_file = None
            args.prompt = request["prompt"]
        if args.action != "followup" and not args.parent_session:
            args.parent_session = request.get("session")
    if args.action == "list":
        args.json = True
    if isinstance(getattr(args, "id", None), str):
        args.id = cli.job_path(args.id).name
        _emit({"worker": args.id})
    return cli.dispatch(args)


@contextlib.asynccontextmanager
async def _peer(host, request):
    from claivelib import cli
    if host == "local":
        cmd = [sys.executable, cli.launcher_path(), "_host"]
    else:
        cmd = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
               "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=2",
               host, "exec claive _host"]
    proc = await asyncio.create_subprocess_exec(*cmd, stdin=asyncio.subprocess.PIPE,
                                                stdout=asyncio.subprocess.PIPE, limit=8 << 20)
    try:
        try:
            hello = json.loads(await asyncio.wait_for(proc.stdout.readline(), 30))
        except (ValueError, asyncio.TimeoutError) as exc:
            raise ValueError("no compatible Claive handshake, check SSH and the installed runtime") from exc
        operation = request["operation"]
        action = "wait" if operation == "observe" else operation
        if not isinstance(hello, dict) or not isinstance(hello.get("commands", []), list):
            raise ValueError("invalid Claive handshake")
        if (hello.get("host_protocol") != runtime.HOST_PROTOCOL or action not in hello.get("commands", [])
                or request.get("needs_changes") and not hello.get("require_changes")):
            raise ValueError(f"incompatible Claive capabilities at {hello.get('revision', 'unknown')}")
        print(f"[{host}] Claive {hello.get('revision', 'unknown')} (protocol {runtime.HOST_PROTOCOL}, "
              f"drift: {hello.get('drift', 'unknown')})", file=sys.stderr)
        proc.stdin.write((json.dumps(request) + "\n").encode())
        await proc.stdin.drain()
        yield proc
    finally:
        proc.stdin.close()
        if proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), 0.5)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()


async def _invoke(host, request):
    async with _peer(host, request) as proc:
        output = await proc.stdout.read()
        code = await proc.wait()
        if code == 255 or code < 0:
            raise ValueError("SSH connection lost")
        return code, output.decode("utf-8", errors="replace")


async def _listing(hosts, args, request):
    results = await asyncio.gather(*(_invoke(host, request) for host in hosts), return_exceptions=True)
    records, errors = [], {}
    for host, result in zip(hosts, results):
        try:
            if isinstance(result, Exception):
                raise result
            code, output = result
            if code:
                raise ValueError(f"list exited {code}")
            workers = json.loads(output)
            if not isinstance(workers, list) or not all(
                    isinstance(row, dict) and row.get("id") and row.get("status") for row in workers):
                raise ValueError("invalid worker list")
            records.extend(dict(row, host=host, qualified_id=f"{host}:{row['id']}") for row in workers)
        except (ValueError, OSError, asyncio.TimeoutError) as exc:
            errors[host] = str(exc)
            print(f"[{host}] {exc}", file=sys.stderr)
    records.sort(key=lambda r: r.get("started_at", 0), reverse=True)
    records = records[:args.limit]
    if args.json:
        _emit(dict(workers=records, errors=errors))
    else:
        from claivelib import cli
        for row in records:
            print(row["qualified_id"], row["status"], cli.clean(row.get("label", "")))
    return 1 if errors else 0


async def _observe_peer(host, ids, queue):
    try:
        async with _peer(host, {"operation": "observe", "ids": ids}) as proc:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    raise ValueError("connection ended before settlement")
                rows = json.loads(line)
                if not isinstance(rows, list) or not rows or [r["requested_id"] for r in rows] != ids:
                    raise ValueError("invalid observation response")
                for row in rows:
                    payload = "preview" if row["code"] is None else "digest"
                    if not row.get("id") or not isinstance(row.get(payload), dict):
                        raise ValueError("invalid worker observation")
                await queue.put((host, rows))
                if all(row["code"] is not None for row in rows):
                    return
    except (OSError, ValueError, KeyError, TypeError, asyncio.TimeoutError) as exc:
        await queue.put((host, str(exc)))


async def _wait(groups, args):
    if not args.id or (len(args.id) > 1 and not (args.any or args.all_workers)):
        raise ValueError("provide worker IDs and use --any or --all for multiple workers")
    if any(v is not None for v in (args.inbox, args.parent_session, args.since_seq)):
        raise ValueError("host waits use worker IDs, not inbox selectors")
    for value in (args.timeout, args.heartbeat):
        if value is not None and (not math.isfinite(value) or value <= 0):
            raise ValueError("wait intervals must be finite and positive")
    if args.persistent and not args.heartbeat:
        raise ValueError("--persistent requires --heartbeat SECONDS")
    start = time.monotonic()
    deadline = start + (args.timeout or math.inf)
    heartbeat = start + (args.heartbeat or math.inf)
    queue = asyncio.Queue()
    pending = {(host, ref): f"{host}:{ref}" for host, ids in groups.items() for ref in ids}
    tasks = [asyncio.create_task(_observe_peer(host, ids, queue)) for host, ids in groups.items()]
    settled, previews = {}, {}

    def finish(event, code, worker=None, error=None):
        from claivelib import cli
        if args.json:
            _emit(dict(event=event, worker=worker, code=code, workers=list(settled.values()),
                       pending_workers=list(pending.values()), elapsed_s=round(time.monotonic() - start, 3),
                       still_running=list(pending.values()), previews=list(previews.values()),
                       error=error, inbox_events=[]))
        else:
            print(error or f"{event}: {worker or ', '.join(pending.values())} (exit {code})")
            for wid, record in settled.items():
                digest = record["digest"]
                detail = digest.get("ask_question") or digest.get("report_headline") or record["status"]
                print(f"{wid} (exit {record['code']}) {cli.clean(detail)}")
            if event in ("timeout", "heartbeat"):
                for preview in previews.values():
                    print(status_file.format_preview(preview))
        return code

    try:
        while pending:
            now = time.monotonic()
            if now >= deadline:
                return finish("timeout", 124)
            if now >= heartbeat:
                if not args.persistent:
                    return finish("heartbeat", 125)
                print("Still waiting: " + ", ".join(pending.values()), file=sys.stderr, flush=True)
                for preview in previews.values():
                    print(status_file.format_preview(preview), file=sys.stderr, flush=True)
                heartbeat = now + args.heartbeat
            try:
                host, rows = await asyncio.wait_for(queue.get(), min(deadline, heartbeat) - now)
            except asyncio.TimeoutError:
                continue
            if isinstance(rows, str):
                return finish("error", 1, error=f"[{host}] {rows}")
            for row in rows:
                key = (host, row["requested_id"])
                if key not in pending:
                    continue
                wid = f"{host}:{row['id']}"
                code = row["code"]
                if code is None:
                    pending[key] = wid
                    previews[key] = dict(row["preview"], id=wid, host=host)
                else:
                    pending.pop(key)
                    previews.pop(key, None)
                    settled[wid] = dict(row, id=wid, host=host)
            trigger = next((r for r in settled.values() if r["code"] == 3), None)
            if not trigger and (not args.no_fail_fast or not pending):
                trigger = next((r for r in settled.values() if r["code"]), None)
            if not trigger and settled and (args.any or not pending):
                trigger = next(reversed(settled.values())) if args.all_workers else next(iter(settled.values()))
            if trigger:
                return finish("workers" if args.all_workers else "worker", trigger["code"], trigger["id"])
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def route(args, argv):
    from claivelib import cli
    cli.check_nested("host routing requires a parent Claive process")
    names = configured()
    host = getattr(args, "host", None)
    if host is not None and host not in names:
        raise ValueError(f"unknown host {host!r}, configure SSH aliases in CLAIVE_HOSTS")
    if args.action == "wait":
        groups = {}
        for ref in args.id:
            selected, sep, worker = ref.partition(":")
            if host and not sep:
                selected, worker = host, ref
            if selected not in names or (host and host != selected) or not worker:
                raise ValueError(f"expected configured host:worker, got {ref!r}")
            ids = groups.setdefault(selected, [])
            if worker not in ids:
                ids.append(worker)
        return await _wait(groups, args)
    request = dict(operation=args.action, argv=argv)
    if args.action == "list":
        return await _listing([host] if host else names, args, request)
    if not host:
        raise ValueError("select one host")
    if args.action in ("start", "open", "followup"):
        if any(getattr(args, name, None) for name in ("context_file", "checks_file", "project_file", "output_schema")):
            raise ValueError("only --prompt-file can be transferred, use inline --check for remote launches")
        if args.prompt_file:
            request["prompt"] = sys.stdin.read() if args.prompt_file == "-" else Path(args.prompt_file).read_text()
        request.update(session=inbox.resolve_parent_session(), needs_changes=getattr(args, "require_changes", False))
    if getattr(args, "message_file", None) or getattr(args, "source_dir", None):
        raise ValueError("remote file options are unsupported")
    try:
        code, output = await _invoke(host, request)
    except (OSError, ValueError, asyncio.TimeoutError) as exc:
        raise ValueError(f"[{host}] {exc}. Check claive list --host {host} before retrying any mutation.") from exc
    if isinstance(getattr(args, "id", None), str) and output:
        first, _, output = output.partition("\n")
        worker = json.loads(first)["worker"]
        print(f"[{host}:{worker}]", file=sys.stderr)
    else:
        worker = None
    if output and (getattr(args, "json", False) or args.action in ("verify", "accept")):
        result = json.loads(output)
        result["host"] = host
        if worker:
            result["qualified_id"] = f"{host}:{worker}"
        _emit(result)
    else:
        if args.action in ("start", "open"):
            output = re.sub(r"(?m)^(Wait|Inspect|Cancel|Follow-up|Answer|Close):( +)claive (\w+) ",
                            rf"\1:\2claive \3 --host {host} ", output)
            match = re.match(r"Worker ([0-9a-f]{12}) ", output)
            if code == 0 and not match:
                raise ValueError(f"[{host}] launch acknowledgement lost. Inspect claive list --host {host} before retrying.")
            if match:
                print(f"Worker reference: {host}:{match[1]}", file=sys.stderr)
        if output:
            print(f"[{host}] " + output, end="")
    return code
