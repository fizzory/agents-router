"""Session checks and cached MCP notices. Only explicit share commands write shared items."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

from agents_router import fsutil, settings_write, synclog
from agents_router.config import Config, load_config
from agents_router.share import apply, attention, pending, providers, scope, settings, state, triggers

SESSION_BUDGET = 3.0
ARRIVED = ("copy", "link", "update", "relink", "rename", "rename-folder", "rename-link")


def included_folders(saved: settings.Settings, config: Config | None = None) -> list[providers.Provider]:
    """The included folders without item counts. Reuse the run's config across scopes."""

    from agents_router.share import commands

    return commands._folders(load_config() if config is None else config, None, False, saved, counts=False)[1]


def entry_problems(saved: settings.Settings) -> list[str]:
    lines = []
    problem = triggers.launcher_problem()
    if problem:
        lines.append(f"Launcher: {problem}. Run `agt doctor --fix`.")
    for folder in saved.folders:
        path = triggers._hooks_file(folder.cli, folder.path)
        if os.name == "nt" or path is None or (folder.cli == "codex" and not saved.codex_session):
            continue
        try:
            data, _ = triggers._read_json(path)
            actual = data.get("hooks", {})
            if triggers._with_ours(actual, triggers.session_entries(folder.label)) == actual:
                continue
        except triggers.TriggerError:
            pass
        lines.append(f"Session entry in {folder.label} needs repair. Run `agt doctor --fix`.")
    return lines


def fix(saved: settings.Settings) -> list[str]:
    """`agt doctor --fix` for sharing: restore damaged state and reconcile the launcher and session entries."""

    if apply.in_worker():
        return []
    lines = []
    try:
        state.load()
    except state.StateError:
        previous = state.path().with_name(state.path().name + ".prev")
        if previous.exists():
            state.save(state.load(previous))
            lines.append(f"Put back agt share's state from {previous.name}.")
        else:
            lines.append("agt share's state is damaged and there's no earlier copy; `agt share enable` starts it again.")
    try:
        with settings_write.locked():
            lines += triggers.refresh(saved, included_folders(saved) if saved.enabled else [])
    except (OSError, triggers.TriggerError) as exc:
        lines.append(f"Sharing needs repair: {exc}.")
    return lines


def _newest_run() -> str | None:
    return next((entry.get("run") for entry in synclog.entries() if entry.get("type") == "sync"), None)


def _arrived(label: str, mark: dict[str, Any]) -> list[str]:
    """What sync runs since `mark` (the newest run at your last session here) wrote into this folder."""

    names: list[str] = []
    for entry in synclog.entries():
        if entry.get("type") != "sync":
            continue
        if entry.get("run") == mark.get("run") or (synclog.stamp(entry) or 0) < (mark.get("time") or 0) - 1:
            break
        for change in entry.get("changes") or []:
            if change.get("ok") and label in (change.get("labels") or []) and change.get("action") in ARRIVED:
                name = str(change.get("item", "")).partition("/")[2]
                if name and name not in names:
                    names.append(name)
    return names


SHOWN_AGAIN = 86400  # a waiting item shows in the first session after it appears, then at most once a day


def _session_line(entry: dict) -> str:
    """One thing that waits, as plain text with the command status shows first. A failure's error is long, so it
    points to `status` instead: a failed install has several fixes there, a failed write has none to run."""

    if entry["kind"] == "new":
        return f"agt share: {entry['message']}: `{entry['fix'][0]}`."
    if entry["kind"] == "failing" and entry.get("why"):
        return f"agt share: {entry['message'].removesuffix(': ' + entry['why'])}; `agt share status` shows what to run."
    if entry["kind"] == "failing":
        name = entry["item"].partition("/")[2] or entry["item"]
        folders = entry.get("folders") or []
        where = f" in {', '.join(folders[:-1])} and {folders[-1]}" if len(folders) > 1 else f" in {folders[0]}" if folders else ""
        runs = entry.get("runs") or (re.findall(r"in the last (\d+) runs", entry["message"]) or ["3"])[0]
        return f"agt share: agt couldn't write {name}{where} ({runs} runs in a row); `agt share status` shows why."
    fixes = attention.commands(entry)
    return f"agt share: {entry['message']}" + (f"; `{fixes[0]}`" if fixes else "") + "."


def attention_lines(limit: int = 3, *, found: list[dict] | None = None, shown: dict | None = None) -> list[str]:
    if found is None:
        if not settings.load().enabled:
            return []
        found = _cached_waits(scope.current())
    now = time.time()
    waiting = [entry for entry in found if entry.get("who") in ("choice", "action")
               and (shown is None or now - min(shown.get(k, 0) for k in entry["ids"]) >= SHOWN_AGAIN)]
    lines = [_session_line(entry) for entry in waiting[:limit]]
    if len(waiting) > limit:
        lines.append(f"agt share: {len(waiting) - limit} more; `agt share status` lists them.")
    if shown is not None:
        kept = {k: shown[k] for entry in found for k in entry["ids"] if k in shown}
        shown.clear()
        shown.update(kept)
        shown.update({k: now for entry in waiting for k in entry["ids"]})
    return lines


def _cached_waits(target: scope.Scope) -> list[dict]:
    record = pending.load().get("scopes", {}).get(pending.key(target))
    if record is not None:
        return record["attention"]
    with scope.use(target):
        return attention.grouped(attention.load())


class _Expired(BaseException):
    """A startup cancellation must escape helpers that recover from I/O errors."""


class _Budget:
    def __init__(self, end):
        self.end = end
        self.alarm = False

    def check(self):
        if time.monotonic() >= self.end:
            raise _Expired

    @contextlib.contextmanager
    def child_timeout(self):
        # wait() owns the same deadline while a subprocess exists. An asynchronous
        # alarm in Popen or its kill/wait cleanup could otherwise abandon that subprocess.
        if self.alarm:
            signal.setitimer(signal.ITIMER_REAL, 0)
        try:
            self.check()
            yield
        finally:
            if self.alarm:
                self.check()
                signal.setitimer(signal.ITIMER_REAL, max(0.000001, self.end - time.monotonic()))


def _check(saved, config, folders, budget):
    from agents_router.share import commands

    current = state.load()
    budget.check()
    plan = commands._plan(argparse.Namespace(), current, saved, config=config, folders=folders)
    budget.check()
    return attention.summary(plan, current).cached()


def _checkout(cwd, saved):
    top = scope.toplevel(cwd) if cwd else None
    target = scope.current_checkout(top, worktrees_join=saved.worktrees == "auto") if top else None
    return target, top if top and not target and scope.has_items(top) else None


def _scan(cwd, budget):
    from agents_router.share import commands

    saved = settings.load()
    if not saved.enabled:
        return None
    config = load_config(cached_only=True)
    target, unlisted = _checkout(cwd, saved)
    records = []
    for current in [scope.USER, *([target] if target else [])]:
        budget.check()
        if current.project and scope.busy(current.root):
            return None
        with scope.use(current):
            inner = settings.load(user=saved) if current.project else saved
            folders = commands._folders(config, None, False, inner, counts=False)
            with apply.lock([p.folder for p in folders[1]], timeout=0):
                records.append([current.root, current.main, _check(inner, config, folders, budget)])
    if target and scope.busy(target.root):
        return None
    return {"records": records, "unlisted": unlisted}


def _child(mode, budget, args):
    """Isolate blocking reads. Reap the planner (and Git) before releasing the startup caller."""
    program = ("import sys; sys.path.insert(0, sys.argv[1]); "
               "from agents_router.share.watch import _child_main; _child_main()")
    cmd = [sys.executable, "-I", "-c", program, str(Path(__file__).parents[2]), mode,
           str(budget.end), json.dumps(args, default=str)]
    env = {**os.environ, "TMPDIR": tempfile.gettempdir(), "TMP": tempfile.gettempdir()}
    # Avoid blocking the planner on a full stdout pipe while waiting.
    with tempfile.TemporaryFile() as reply:
        options = dict(stdin=subprocess.DEVNULL, stdout=reply, stderr=subprocess.DEVNULL, env=env)
        with budget.child_timeout():
            managed = (fsutil.worker_process(cmd, **options) if os.name == "nt"
                       else subprocess.Popen(cmd, start_new_session=True, **options))
            with managed as process:
                try:
                    process.wait(timeout=max(0, budget.end - time.monotonic()))
                except subprocess.TimeoutExpired:
                    pass
                finally:
                    if os.name == "posix" and process.returncode is None:
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(process.pid, signal.SIGKILL)
                    # Popen reaps the leader. On Windows worker_process closes the job
                    # object and waits for every descendant, even if Git outlived it.
        reply.seek(0)
        out = reply.read()
    return json.loads(out) if process.returncode == 0 and out else None


def _child_main():
    mode, end, arguments = sys.argv[2:]
    if mode == "retention":
        from agents_router.tools import clean_old_jobs

        clean_old_jobs()
    elif mode == "scan":
        cwd = json.loads(arguments)["cwd"]
        print(json.dumps(_scan(Path(cwd), _Budget(float(end))), default=str))


def _startup_enabled():
    if triggers.plist_path().exists():
        with contextlib.suppress(OSError, triggers.TriggerError):
            triggers._retire_watcher()
    if settings.load().enabled:
        return True
    cached = pending.load().get("scopes", {})
    if any(row["to_sync"] or row["waits"] for row in cached.values()):
        with settings_write.locked(timeout=0):
            if settings.load().enabled:
                return True
            pending.invalidate()
    return False


def _session_check(cwd, label, event, budget):
    budget.check()
    started = time.time_ns()
    if not _startup_enabled():
        return None
    scanned = _child("scan", budget, {"cwd": cwd})
    if not scanned:
        return None
    records = {scope.Scope(Path(root) if root else None, Path(main) if main else None): record
               for root, main, record in scanned["records"]}
    unlisted = Path(scanned["unlisted"]) if scanned["unlisted"] else None

    def finish(effective, due, data):
        return _session_output(effective, unlisted, due, label, event, data)

    return pending.record(started, records, notify=True, timeout=0, budget=budget, finish=finish)


def _bounded_check(cwd, label, event):
    budget = _Budget(time.monotonic() + SESSION_BUDGET)
    try:
        # Interrupt the hook's own reads on platforms with a free main-thread timer.
        # Else the child wait enforces the scan deadline, and record checks before publication.
        if (SESSION_BUDGET > 0 and hasattr(signal, "setitimer") and threading.current_thread() is threading.main_thread()
                and signal.getitimer(signal.ITIMER_REAL) == (0, 0)):
            def expired(signum, frame):
                raise _Expired
            previous = signal.signal(signal.SIGALRM, expired)
            budget.alarm = True
            try:
                signal.setitimer(signal.ITIMER_REAL, SESSION_BUDGET)
                return _session_check(cwd, label, event, budget)
            finally:
                signal.setitimer(signal.ITIMER_REAL, 0)
                signal.signal(signal.SIGALRM, previous)
        return _session_check(cwd, label, event, budget)
    except (_Expired, OSError, ValueError, RuntimeError):
        return None


def _unlisted_repo(top: Path, data: dict) -> list[str]:
    """A hint for a checkout that the current-checkout lookup found to be unlisted."""

    if "hinted" not in data:
        data["hinted"] = fsutil.read_json(scope.share_root() / "hinted.json", []) or []
    hinted = data["hinted"]
    real = os.path.realpath(top)
    if real in hinted:
        return []
    hinted.append(real)
    return [f"agt share: {scope._short(top)} has its own agents or skills, and this repo isn't shared: `agt share repo add .` "
            "shares them between your CLIs."]


def session(label: str | None, stdin_text: str, event: str = "SessionStart") -> str | None:
    if apply.in_worker():
        return None
    try:
        cwd = json.loads(stdin_text or "{}").get("cwd")
    except (ValueError, AttributeError):
        cwd = None
    return _bounded_check(Path(cwd) if isinstance(cwd, str) and cwd else Path("."), label, event)


def _session_output(records, unlisted, due, label, event, data):
    lines = []
    parts = []
    for target in due:
        count = records[target]["to_sync"]
        noun = (" change" if count == 1 else " changes") + " to sync" if not parts else ""
        where = "in this repo" if target.project else "in your folders"
        parts.append(f"{count}{noun} {where}")
    if parts:
        lines.append(f"agt share: {', '.join(parts)}. Run `agt share sync`.")
    if label:
        if "sessions" not in data:
            data["sessions"] = fsutil.read_json(scope.share_root() / "sessions.json", {}) or {}
        marks = data["sessions"]
        last = marks.get(label)
        names = _arrived(label, last) if isinstance(last, dict) else []
        if names:
            shown = ", ".join(names[:8]) + (f" and {len(names) - 8} more" if len(names) > 8 else "")
            lines.append(f"agt share brought {len(names)} item{'s' if len(names) != 1 else ''} from your other CLIs "
                         f"since your last session here: {shown}. Anything that arrived after this session started "
                         "loads in the next one.")
        marks[label] = {"run": _newest_run(), "time": time.time()}
    if unlisted:
        lines += _unlisted_repo(unlisted, data)
    for target, record in records.items():
        with scope.use(target):
            markers = data.setdefault("wait_markers", {})
            key = pending.key(target)
            if key not in markers:
                markers[key] = fsutil.read_json(scope.folder() / "shown.json", {}) or {}
            waits = attention_lines(found=record["attention"], shown=markers[key])
            lines += [line.replace("agt share:", f"agt share ({target.name}):", 1) for line in waits] if target.project else waits
    if not lines:
        return None
    text = "\n".join(lines)
    return json.dumps({"systemMessage": text, "hookSpecificOutput": {"hookEventName": event, "additionalContext": text}},
                      ensure_ascii=False)


def maintain_jobs() -> None:
    """Bound the MCP retention pass independently of sharing, including its settings reads."""
    _child("retention", _Budget(time.monotonic() + 2.0), {"cwd": None})


def on_mcp_start() -> list[str]:
    if apply.in_worker():
        return []
    try:
        return mcp_lines() if _startup_enabled() else []
    except (OSError, ValueError, RuntimeError):
        return []


def mcp_lines() -> list[str]:
    scopes = pending.load().get("scopes", {})
    lines = []
    # A nested checkout has its own scope. Use its nearest .git entry without expanding worktree families.
    cwd = Path.cwd()
    top = next((p for p in (cwd, *cwd.parents) if (p / ".git").exists()), None)
    if top:
        repo = scopes.get(pending.key(scope.Scope(top)))
    else:
        repo = None
    for record in [r for r in (scopes.get("user"), repo) if r]:
        root = record.get("root")
        count = record["to_sync"]
        if count:
            where = scope._short(Path(root)) if root else "your folders"
            lines.append(f"agt share: the last check found {count} change{'s' if count != 1 else ''} to sync in {where}. "
                         "Offer the user `agt share sync`.")
    user = scopes.get("user")
    waits = user["attention"] if user else attention.grouped(attention.load())
    lines += attention_lines(found=waits)
    if repo:
        target = scope.Scope(top)
        with scope.use(target):
            waits = attention_lines(found=repo["attention"])
        lines += [line.replace("agt share:", f"agt share ({target.name}):", 1) for line in waits]
    return lines


def _counts(saved: settings.Settings) -> tuple[int, int]:
    cache = pending.load()
    records = cache.get("scopes", {})
    listed = {entry["root"] for entry in scope.listed()}  # stored canonical paths
    keys = {"user", *(scope.checkout_key(root) for root in listed)}
    if saved.worktrees == "auto":
        families = cache.get("families", {})

        def member(k, record):
            owner = record.get("owner") if isinstance(record, dict) else None
            return owner in listed and (owner not in families or k in families[owner]["members"])

        keys.update(k for k, record in records.items() if member(k, record))
        for location in (scope.share_root() / "projects").glob("*/attention.json"):
            k = location.parent.name
            if k not in keys and k not in records and member(k, fsutil.read_json(location, {}) or {}):
                keys.add(k)
    if scope.current().project:
        keys = {pending.key(scope.current())}
    changes = waits = 0
    for k in keys:
        if k in records:
            changes += records[k]["to_sync"]
            waits += records[k]["waits"]
        else:
            folder = scope.share_root() if k == "user" else scope.share_root() / "projects" / k
            found = fsutil.read_json(folder / "attention.json", {}) or {}
            if isinstance(found, dict):
                waits += len(attention.grouped(found.get("entries") or []))
    return changes, waits


def wait_count(saved: settings.Settings) -> int:
    return _counts(saved)[1]


def badge() -> str:
    try:
        saved = settings.load()
    except settings.SettingsError:
        return "share:!"
    if not saved.enabled:
        return ""
    changes, waits = _counts(saved)
    return f"share:{waits}!" if waits else f"share:{changes}" if changes else ""
