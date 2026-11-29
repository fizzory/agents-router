"""The stable launcher and session-start entries for sharing.

Reconcile older installations by unloading agt's exact LaunchAgent and
removing agt's save entries. Keep other hooks in place.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any

from agents_router import bundle, fsutil
from agents_router.config import home as agt_home, state_dir
from agents_router.share import providers, settings as share_settings

LABEL = "io.github.watcharagorn.agents-router.share"
LAUNCHER = "agt-run"
SESSION_MATCHER = "startup|resume|compact"
HOOK_TIMEOUT = 10


class TriggerError(RuntimeError):
    """A hooks file agt can't read; it's left as it is."""


def launcher_path() -> Path:
    return agt_home().expanduser().absolute() / "bin" / LAUNCHER


def plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def share_state() -> Path:
    return state_dir() / "share"


def record_path() -> Path:
    return share_state() / "triggers.json"


def _borrowed_home() -> bool:
    """Whether HOME isn't the account's own home folder (a sandbox or a test): then the real launchd is
    never used, even by a worker whose environment lost AGT_LAUNCHCTL."""

    try:
        import pwd

        own = pwd.getpwuid(os.getuid()).pw_dir
    except (ImportError, KeyError, AttributeError, OSError):
        return False
    return os.path.realpath(Path.home()) != os.path.realpath(own)


def _in_temp(path: Path) -> bool:
    real = os.path.realpath(path)
    temps = {os.path.realpath(tempfile.gettempdir()), "/tmp", "/private/tmp", "/private/var/folders", "/var/folders"}
    return any(real == temp or real.startswith(temp.rstrip(os.sep) + os.sep) for temp in temps)


# The launcher ------------------------------------------------------------------------


def install_record() -> dict[str, str]:
    """The Python and package folder running now, and the agt home and settings folder the launcher pins.

    The settings folder is always pinned: with AGT_HOME set and no AGT_CONFIG_DIR, agt would look for your
    settings in the agt home instead of where they are now.
    """

    import agents_router
    from agents_router.config import user_settings_path
    from agents_router.setup import install_source

    record = {"python": fsutil.python_executable(), "package": str(Path(agents_router.__file__).resolve().parent.parent),
            "home": str(agt_home().expanduser().absolute()), "source": install_source(),
            "config_dir": str(user_settings_path().parent.expanduser().absolute())}
    if bundle.detect():
        record.update(launcher=str(bundle.stable_launcher()), app_support=str(bundle.app_support()), bin_dir=str(bundle.bin_dir()))
    return record


def launcher_text(record: dict[str, str]) -> str:
    if record.get("launcher"):
        return _app_launcher_text(record)
    q = shlex.quote
    message = (f"agt share is stopped: its Python at {record['python']} is gone. "
               f"Reinstall with `uv tool install --reinstall --managed-python {record['source']}`.")
    session = json.dumps({"systemMessage": message,
                          "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": message}})
    config = f"AGT_CONFIG_DIR={q(record['config_dir'])}; export AGT_CONFIG_DIR\n" if record.get("config_dir") else ""
    return f"""#!/bin/sh
# Written by agt (Agents Router); agt rewrites it when it moves. It runs agt from the
# install below, so CLI hook entries never depend on PATH.
PY={q(record['python'])}
PKG={q(record['package'])}
AGT_HOME={q(record['home'])}; export AGT_HOME
{config}PYTHONUTF8=1; export PYTHONUTF8
case "$1 $2" in "share saved"|"share watch") exit 0 ;; esac
LOG="$AGT_HOME/state/share/launcher.log"
if [ ! -x "$PY" ] || [ ! -d "$PKG/agents_router" ]; then
  # Claude Code's status line runs the usage tap on every message: it stays silent and writes nothing.
  [ "$1 $2" = "hook statusline" ] && exit 0
  mkdir -p "$AGT_HOME/state/share" 2>/dev/null
  printf '%s %s\\n' "$(date '+%Y-%m-%dT%H:%M:%S')" {q(message)} >> "$LOG" 2>/dev/null
  case "$1 $2" in
    "share session") printf '%s\\n' {q(session)} ;;
    "share hook-run")
      case " $* " in *" --to antigravity "*) printf '%s\\n' '{{"decision": "allow"}}' ;; esac ;;
  esac
  exit 0
fi
case "$1 $2" in
  "share hook-run")
    # A shared hook's copy: the lean runner (standard library only), its stderr is the hook's answer.
    shift 2
    exec "$PY" -I "$PKG/agents_router/share/hook_run.py" "$@" ;;
  "hook statusline")
    # The usage tap behind a wrapped status line: standard library only, never prints.
    shift 2
    exec "$PY" -I "$PKG/agents_router/usage_tap.py" "$@" ;;
  "share session")
    # A hook entry never fails the session that runs it.
    mkdir -p "$AGT_HOME/state/share" 2>/dev/null
    PYTHONPATH="$PKG" "$PY" -s -m agents_router "$@" 2>>"$LOG"
    exit 0 ;;
esac
PYTHONPATH="$PKG" exec "$PY" -s -m agents_router "$@"
"""


def _app_launcher_text(record: dict[str, str]) -> str:
    q = shlex.quote
    message = "agt share is stopped: the app's command line tool is missing. Repair it in Agents Router Settings."
    session = json.dumps({"systemMessage": message,
                          "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": message}})
    return f"""#!/bin/sh
# Written by agt; reusable hooks follow the app's stable launcher through current.
AGT={q(record['launcher'])}
AGT_HOME={q(record['home'])}; export AGT_HOME
AGT_CONFIG_DIR={q(record['config_dir'])}; export AGT_CONFIG_DIR
AGT_APP_SUPPORT={q(record['app_support'])}; export AGT_APP_SUPPORT
AGT_BIN_DIR={q(record['bin_dir'])}; export AGT_BIN_DIR
case "$1 $2" in "share saved"|"share watch") exit 0 ;; esac
LOG="$AGT_HOME/state/share/launcher.log"
if [ ! -x "$AGT" ]; then
  [ "$1 $2" = "hook statusline" ] && exit 0  # the usage tap stays silent
  case "$1 $2" in
    "share session") printf '%s\\n' {q(session)} ;;
    "share hook-run")
      case " $* " in *" --to antigravity "*) printf '%s\\n' '{{"decision":"allow"}}' ;; esac ;;
  esac
  exit 0
fi
case "$1 $2" in
  "share session")
    mkdir -p "$AGT_HOME/state/share" 2>/dev/null
    "$AGT" "$@" 2>>"$LOG"
    exit 0 ;;
esac
exec "$AGT" "$@"
"""


def write_launcher() -> tuple[Path, bool]:
    """(Re)write the launcher for the running install. Returns its path and whether it changed."""

    path = launcher_path()
    text = launcher_text(install_record())
    try:
        if path.read_text(encoding="utf-8") == text:
            return path, False
    except OSError:
        pass
    fsutil.make_private_dir(path.parent)
    staged = fsutil.temp_sibling(path)
    try:
        fsutil.write_text(staged, text)
        staged.chmod(0o755)
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)
    return path, True


def launcher_problem() -> str | None:
    """Why the launcher can't run agt, or None when it can."""

    path = launcher_path()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return f"{path} is missing"
    app = re.search(r"^AGT=(.*)$", text, re.M)
    if app:
        launcher = shlex.split(app[1])[0]
        return None if os.access(launcher, os.X_OK) else f"its app launcher ({launcher}) is gone"
    found = {key: shlex.split(value)[0] for key, value in re.findall(r"^(PY|PKG)=(.*)$", text, re.M) if value}
    python, package = found.get("PY"), found.get("PKG")
    if not python or not os.access(python, os.X_OK):
        return f"its Python ({python}) is gone"
    if not package or not (Path(package) / "agents_router").is_dir():
        return f"its package folder ({package}) is gone"
    return None


def refresh_launcher() -> bool:
    """Rewrite the launcher when the install it records isn't the running one (only when it exists). Returns whether it changed."""

    if not launcher_path().exists():
        return False
    return write_launcher()[1]


# The LaunchAgent -----------------------------------------------------------------------


def _launchctl_command() -> list[str] | None:
    fake = os.environ.get("AGT_LAUNCHCTL")
    if fake:
        return list(json.loads(fake))
    if sys.platform != "darwin" or _in_temp(agt_home()) or _borrowed_home():
        return None  # never the real launchd for a throwaway agt home, or with another HOME (the live-check sandbox)
    return ["/bin/launchctl"]


def _launchctl(*args: str) -> subprocess.CompletedProcess | None:
    command = _launchctl_command()
    if command is None:
        return None
    try:
        return subprocess.run([*command, *args], capture_output=True, text=True, timeout=0.6, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(args, 1, "", str(exc))


def _domain() -> str:
    return f"gui/{os.getuid()}" if hasattr(os, "getuid") else "gui/0"


RECORD_VERSION = 2


def migration_due() -> bool:
    data = fsutil.read_json(record_path(), {})
    return not isinstance(data, dict) or data.get("version") != RECORD_VERSION or plist_path().exists()


def _retire_watcher() -> bool:
    path = plist_path()
    had = path.exists()
    target = f"{_domain()}/{LABEL}"
    _launchctl("bootout", target)
    result = _launchctl("print", target)
    # launchctl print returns 113 (service not found) for a missing service.
    if (result is None and had) or (result is not None and result.returncode != 113):
        raise TriggerError(f"couldn't confirm {target} was unloaded; run `agt doctor --fix` to retry")
    path.unlink(missing_ok=True)
    return had


# Hook entries ------------------------------------------------------------------------


def hook_command(sub: str, label: str | None = None) -> str:
    """The shell command of an agt entry: it runs the launcher, and does nothing once the launcher is gone."""

    launcher = shlex.quote(str(launcher_path()))
    return _launcher_command(launcher, sub, label)


def _launcher_command(launcher: str, sub: str, label: str | None) -> str:
    extra = f" --label {shlex.quote(label)}" if label else ""
    return f"[ -x {launcher} ] && exec {launcher} share {sub}{extra} || exit 0"


def _ours(handler: Any, pattern: re.Pattern | None = None, event: str = "") -> bool:
    if not isinstance(handler, dict) or not isinstance(command := handler.get("command"), str):
        return False
    if pattern is not None:
        return bool(pattern.search(command))
    if handler.get("type") != "command" or event not in ("SessionStart", "PostToolUse"):
        return False
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    if len(words) < 9 or not words[2].startswith("/") or not words[2].endswith("/bin/agt-run"):
        return False
    sub = "session" if event == "SessionStart" else "saved"
    if sub == "session" and (len(words) != 14 or words[9] != "--label"):
        return False
    label = words[10] if sub == "session" else None
    return command == _launcher_command(shlex.quote(words[2]), sub, label)


def _entry(matcher: str, command: str, timeout: int = HOOK_TIMEOUT) -> dict[str, Any]:
    return {"matcher": matcher, "hooks": [{"type": "command", "command": command, "timeout": timeout}]}


def _with_ours(hooks: dict[str, Any], wanted: dict[str, list[tuple]], pattern: re.Pattern | None = None) -> dict[str, Any]:
    """Your entries as they are; agt's entries (those `pattern` picks) that are still wanted stay where they are,
    the others go, and new ones go at the end of their event. Codex keys trust by position, so nothing moves
    that doesn't have to; two kinds of agt entries (triggers, hook copies) never push each other around."""

    wanted_entries = {event: [_entry(*entry) for entry in entries] for event, entries in wanted.items()}
    result: dict[str, Any] = {}
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            result[event] = groups
            continue
        left = list(wanted_entries.get(event, []))
        kept = []
        for group in groups:
            if isinstance(group, dict) and isinstance(group.get("hooks"), list) and any(_ours(h, pattern, event) for h in group["hooks"]):
                if group in left:
                    left.remove(group)  # still wanted: it keeps its place
                    kept.append(group)
                    continue
                handlers = [handler for handler in group["hooks"] if not _ours(handler, pattern, event)]
                if not handlers:
                    continue  # a group that held only agt's entry goes with it
                group = {**group, "hooks": handlers}
            kept.append(group)
        kept += left
        wanted_entries[event] = []
        if kept or not groups:
            result[event] = kept
    for event, entries in wanted_entries.items():
        if entries:
            result.setdefault(event, []).extend(entries)
    return result


def _read_json(path: Path) -> tuple[dict[str, Any], str]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, ""
    except OSError as exc:
        raise TriggerError(f"can't read {path} ({exc}); it was left as it is") from None
    try:
        data = json.loads(text) if text.strip() else {}
    except ValueError as exc:
        raise TriggerError(f"{path} isn't valid JSON ({exc}); it was left as it is") from None
    if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict):
        raise TriggerError(f"{path} doesn't have the expected shape; it was left as it is")
    return data, text


def _indent(text: str) -> int:
    match = re.search(r"^( +)\S", text, re.M)
    return len(match.group(1)) if match else 2


def _backup(path: Path, text: str, label: str) -> Path:
    folder = share_state() / "backups" / "hooks" / time.strftime("%Y%m%d-%H%M%S")
    fsutil.make_private_dir(folder)
    target = folder / f"{label}-{path.name}"
    fsutil.write_private(target, text.encode("utf-8"))
    return target


def _hard_link_message(path: Path) -> str:
    return f"agt skips {path} because it has multiple hard links. Edit agt's hook entries by hand."


def set_entries(path: Path, wanted: dict[str, list[tuple]], label: str, pattern: re.Pattern | None = None) -> bool:
    """Make agt's entries that `pattern` picks in a hooks file exactly `wanted` (none to remove them): event ->
    (matcher, command[, timeout]). Returns whether the file changed.

    Every other key and entry stays as it is; the file is backed up first and written through a link to it.
    """

    for _ in range(3):
        target = path.resolve()
        data, text = _read_json(target)
        before = data.get("hooks") or {}
        after = _with_ours(before, wanted, pattern)
        if (pattern is None or before != after) and target.exists() and target.stat().st_nlink > 1:
            raise TriggerError(_hard_link_message(path))
        if before == after:
            return False
        if after:
            data["hooks"] = after
        else:
            data.pop("hooks", None)
        if text:
            _backup(path, text, label)

        # A user-owned link stays in place, even when its target becomes an empty object.
        remove = not data and not wanted and not path.is_symlink()
        staged = fsutil.temp_sibling(target)
        try:
            if not remove:
                rendered = json.dumps(data, indent=_indent(text), ensure_ascii=False)
                fsutil.write_text(staged, rendered + ("\n" if not text or text.endswith("\n") else ""))
                if target.exists():
                    staged.chmod(stat.S_IMODE(target.stat().st_mode))
            if path.resolve() != target or _read_json(target)[1] != text:
                continue
            if target.exists() and target.stat().st_nlink > 1:
                continue
            if remove:
                target.unlink()
            else:
                os.replace(staged, target)
            return True
        finally:
            staged.unlink(missing_ok=True)
    raise TriggerError(f"{path} changed while agt was updating its entries; retry the command")


def session_entries(label: str) -> dict[str, list[tuple[str, str]]]:
    return {"SessionStart": [(SESSION_MATCHER, hook_command("session", label))]}


def _hooks_file(cli: str, folder: Path) -> Path | None:
    return folder / "settings.json" if cli == "claude" else folder / "hooks.json" if cli == "codex" else None


def hard_link_problems(saved: share_settings.Settings) -> list[str]:
    paths = {Path(row["path"]) for row in _recorded() if row.get("path")}
    paths.update(path for folder in saved.folders if (path := _hooks_file(folder.cli, folder.path)))
    problems = []
    for path in sorted(paths):
        try:
            if path.stat().st_nlink > 1:
                problems.append(_hard_link_message(path))
        except FileNotFoundError:
            pass
        except OSError as exc:
            problems.append(f"Couldn't check {path}: {exc}")
    return problems


def _recorded() -> list[dict[str, str]]:
    data = fsutil.read_json(record_path(), {})
    return [entry for entry in (data.get("files") or []) if isinstance(entry, dict)] if isinstance(data, dict) else []


@dataclass
class Refreshed:
    lines: list[str] = field(default_factory=list)
    news: bool = False
    enabled: bool = True
    problems: list[str] = field(default_factory=list)


def refresh(saved: share_settings.Settings, included: list[providers.Provider]) -> list[str]:
    return refreshed(saved, included).lines


def refreshed(saved: share_settings.Settings, included: list[providers.Provider]) -> Refreshed:
    """Reconcile registered entries and the saved folders, including when sharing is off."""

    found = Refreshed(enabled=saved.enabled)
    if migration_due() and _retire_watcher():
        found.lines.append("Removed the background watcher.")
        found.news = True
    if saved.enabled:
        write_launcher()
    files = []
    locations = {entry["path"]: entry for entry in _recorded() if "path" in entry}
    for folder in saved.folders:
        path = _hooks_file(folder.cli, folder.path)
        if path is not None:
            locations[str(path)] = {"cli": folder.cli, "label": folder.label, "path": str(path)}
    desired = {}
    for provider in included if saved.enabled and os.name != "nt" else []:
        path = _hooks_file(provider.cli, provider.folder)
        if path is not None and (provider.cli == "claude" or saved.codex_session):
            entry = {"cli": provider.cli, "label": provider.label, "path": str(path)}
            desired[str(path)] = entry
            locations[str(path)] = entry
    for name, entry in locations.items():
        path = Path(name)
        label = entry.get("label") or "hooks"
        wanted = session_entries(label) if name in desired else {}
        try:
            changed = set_entries(path, wanted, label)
        except (OSError, ValueError, TriggerError) as exc:
            found.problems.append(f"{label}: {str(exc).removesuffix('.')}.")
            files.append(entry)
            continue
        found.news |= changed
        if wanted:
            files.append(entry)
            found.lines.append(f"{label}: agt checks for changes at session start ({providers._short(path)}).")
        elif changed:
            found.lines.append(f"Removed agt's entries from {providers._short(path)}.")
    record = {"files": files}
    if not found.problems:
        record["version"] = RECORD_VERSION
    if fsutil.read_json(record_path(), {}) != record:
        fsutil.make_private_dir(share_state())
        fsutil.write_json(record_path(), record)
    found.news |= bool(found.problems)
    found.lines += found.problems
    return found


def remove_all() -> list[str]:
    saved = share_settings.load()
    saved.enabled = False
    return refresh(saved, [])
