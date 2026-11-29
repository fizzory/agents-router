"""Where agt's settings come from: one `settings.toml` per level, like Claude Code's settings.

    user       ~/.agt/settings.toml                  your settings for every workspace
    workspace  <workspace>/.agt/settings.toml        committed: the team's settings for a repo
    local      <workspace>/.agt/settings.local.toml  yours for that repo; never committed

Later levels win, key by key. `$AGT_CONFIG_DIR` moves the user file; with only
`AGT_HOME` set it's `<AGT_HOME>/settings.toml`, so `agt --home` isolates it too.

The workspace is found from a folder without running git:

- inside a checkout: the nearest folder with `.agt/` between it and the
  checkout's root, both included, else the root. It never looks above the
  root, so a worktree, submodule or nested clone never uses an outer repo's;
- outside git: the nearest folder with `.agt/` at or above it, else the folder;
- your home folder is never a workspace (its `.agt/` is the user level), and
  neither is a folder `$AGT_EXCLUDE_HOMES` lists. The app's test build sets it
  to its private HOME and your own, so your `~/.agt/` stays out of its reach.
  A listed folder matches as the same folder on disk, so another spelling of
  it (`/users/me` on a case-insensitive volume) is excluded too. On a
  filesystem that reports inode 0 it matches by its path alone.

A linked worktree without its own `settings.local.toml` reads the main
checkout's, so your account picks follow you, unless the main checkout is a
folder `$AGT_EXCLUDE_HOMES` lists.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import io
import json
import os
from pathlib import Path
import re
import tomllib
from typing import Any, Callable

from agents_router import fsutil

LEVELS = ("user", "workspace", "local")
EXCLUDE_HOMES = "AGT_EXCLUDE_HOMES"  # more folders that, like your home folder, are never a workspace
MISSING = object()  # read_value: the file doesn't set the key
RETIRED_SHARE_KEYS = frozenset({"watcher", "push_on_save", "notify"})
HEADER_RE = re.compile(r"^\s*\[\[?\s*([A-Za-z0-9_.\-\"' ]+?)\s*\]\]?\s*(?:#.*)?$")  # not a nested array's line


class SettingsError(ValueError):
    """A settings file can't be used; the message names the file, and the line when agt can tell."""

    def __init__(self, message: str, *, file: Path | str | None = None, line: int | None = None):
        super().__init__(message)
        self.file = str(file) if file is not None else None
        self.line = line


def revision(raw: bytes | None) -> str:
    """An opaque revision of the exact bytes read; an absent file differs from an empty one."""

    return "missing" if raw is None else hashlib.sha256(raw).hexdigest()


@dataclass
class Workspace:
    root: Path
    checkout: Path | None = None  # the git checkout it's in
    main: Path | None = None  # for a linked worktree: the main checkout
    main_excluded: bool = False  # that main checkout is a folder $AGT_EXCLUDE_HOMES lists

    @property
    def folder(self) -> Path:
        return self.root / ".agt"

    @property
    def family(self) -> str:
        """The same for a repo and its worktrees: this workspace's place in the main checkout."""

        if self.checkout is None:
            return str(self.root)
        return str((self.main or self.checkout) / self.root.relative_to(self.checkout))

    @property
    def settings(self) -> Path:
        return self.folder / "settings.toml"

    @property
    def local(self) -> Path:
        return self.folder / "settings.local.toml"

    def local_fallback(self) -> Path | None:
        """The main checkout's `settings.local.toml`, for a worktree that has none of its own."""

        if self.main is None or self.checkout is None or self.main_excluded:
            return None  # never a settings file from a listed home
        return self.main / self.root.relative_to(self.checkout) / ".agt" / "settings.local.toml"


@dataclass
class Layer:
    level: str
    path: Path
    text: str
    data: dict[str, Any]
    raw: bytes | None = None

    @property
    def revision(self) -> str:
        return revision(self.raw if self.raw is not None else self.text.encode("utf-8"))


def _main_checkout(checkout: Path) -> Path | None:
    """For a linked worktree (a `.git` file whose folder has `commondir`), the main checkout."""

    marker = checkout / ".git"
    if not marker.is_file():
        return None
    try:
        line = next((line for line in marker.read_text(encoding="utf-8").splitlines() if line.startswith("gitdir:")), "")
        gitdir = (checkout / line.partition(":")[2].strip()).resolve()
        common = (gitdir / (gitdir / "commondir").read_text(encoding="utf-8").strip()).resolve()
    except (OSError, ValueError):
        return None  # a submodule has no commondir
    return common.parent if common.name == ".git" else None


def _identity(folder: Path) -> tuple[int, int] | None:
    """The folder on disk as (device, inode), or None when it can't be read."""

    try:
        found = os.stat(folder)
    except (OSError, ValueError):
        return None
    return found.st_dev, found.st_ino


def _trusted(found: tuple[int, int] | None) -> bool:
    """Whether (device, inode) names one folder. Some filesystems (FAT, some network
    and FUSE mounts) report 0 for many folders, so a pair with a 0 in it is unknown."""

    return found is not None and 0 not in found


class Homes:
    """Your home folder and those `$AGT_EXCLUDE_HOMES` lists: none of them is ever a workspace.

    Your home folder matches by its resolved path, as it always has. A listed
    folder also matches as the same folder on disk: `Path.resolve()` keeps the
    spelling it's given, so on a case-insensitive volume `/users/me` names
    `/Users/me`. A folder that can't be read, or whose filesystem has no
    trustworthy inodes, matches by its path alone.
    """

    def __init__(self) -> None:
        self.home = Path.home().resolve()
        self.listed: set[Path] = set()
        for entry in os.environ.get(EXCLUDE_HOMES, "").split(os.pathsep):
            if entry and os.path.isabs(entry):  # an empty or relative entry would name the current folder
                self.listed.add(Path(entry).resolve())
        # Only trusted pairs: a folder whose own pair is unknown then can't match one either.
        self.disk = {found for found in map(_identity, self.listed) if _trusted(found)}

    def lists(self, folder: Path) -> bool:
        """Whether `folder` is one `$AGT_EXCLUDE_HOMES` lists, under any spelling."""

        if not self.listed:
            return False
        return folder in self.listed or (bool(self.disk) and _identity(folder) in self.disk)

    def __contains__(self, folder: Path) -> bool:
        return folder == self.home or self.lists(folder)


def find_workspace(cwd: Path | str | None = None) -> Workspace | None:
    """The workspace `cwd` is in, or None in your home folder."""

    start = Path(cwd or os.getcwd()).resolve()
    excluded = Homes()
    checkout = next((folder for folder in (start, *start.parents) if os.path.lexists(folder / ".git")), None)
    chain = []  # the folders that may hold the workspace's .agt/
    for folder in (start, *start.parents):
        if checkout is None and folder in excluded:
            break
        chain.append(folder)
        if folder == checkout:
            break
    root = next((folder for folder in chain if folder not in excluded and (folder / ".agt").is_dir()), checkout or start)
    if root in excluded:
        return None
    main = _main_checkout(checkout) if checkout is not None else None
    return Workspace(root, checkout, main, main is not None and excluded.lists(main))


def parse(level: str, path: Path, text: str, raw: bytes | None = None) -> Layer:
    try:
        return Layer(level, path, text, tomllib.loads(text), raw)
    except tomllib.TOMLDecodeError as exc:
        raise SettingsError(f"{path}: {exc}", file=path, line=getattr(exc, "lineno", None)) from None


def read(level: str, path: Path) -> Layer | None:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SettingsError(f"{path} can't be read ({exc})", file=path) from None
    try:
        return parse(level, path, raw.decode("utf-8"), raw)
    except UnicodeDecodeError as exc:
        raise SettingsError(f"{path}: {exc}", file=path) from None


def layers(user: Path, workspace: Workspace | None, override: dict[Path, str] | None = None) -> list[Layer]:
    """The settings files that exist, lowest level first; `override` gives a file's text before it's written."""

    override = override or {}
    paths = [("user", user)]
    if workspace is not None:
        local = workspace.local
        if not local.exists() and local not in override:
            local = workspace.local_fallback() or local
        paths += [("workspace", workspace.settings), ("local", local)]
    found, seen = [], set()
    for level, path in paths:
        if path in seen:  # $AGT_CONFIG_DIR may point inside a workspace
            continue
        seen.add(path)
        layer = parse(level, path, override[path]) if path in override else read(level, path)
        if layer is not None:
            found.append(layer)
    return found


def read_value(text: str, table: str | None, key: str) -> Any:
    """The value a file's text sets for `key` in `table`, or MISSING."""

    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return MISSING
    holder = data.get(table, {}) if table else data
    return holder.get(key, MISSING) if isinstance(holder, dict) else MISSING


def _header(line: str) -> str | None:
    match = HEADER_RE.match(line)
    return re.sub(r"\s*\.\s*", ".", match.group(1)).replace('"', "").replace("'", "") if match else None


def line_of(text: str, table: str | None, key: str) -> int | None:
    """The line that sets `key` in `table` (None: before any table), or the `[[table.key]]` header."""

    current = None
    pattern = re.compile(rf"^\s*[\"']?{re.escape(key)}[\"']?\s*=")
    for number, line in enumerate(text.splitlines(), 1):
        header = _header(line)
        if header is not None:
            current = header
            if header == (f"{table}.{key}" if table else key):
                return number
        elif current == table and pattern.match(line):
            return number
    return None


def where(layer: Layer, table: str | None, key: str | None) -> str:
    """`<file>:<line>` for a key, or just the file when the line can't be found."""

    line = line_of(layer.text, table, key) if key else None
    return f"{layer.path}:{line}" if line else str(layer.path)


def error(layer: Layer, table: str | None, key: str | None, message: str) -> SettingsError:
    """Keep the display location and its structured fields together."""

    return SettingsError(f"{where(layer, table, key)}: {message}", file=layer.path,
                         line=line_of(layer.text, table, key) if key else None)


def _comment_at(line: str) -> int | None:
    """Where a `# comment` starts, outside of strings."""

    quote, index = None, 0
    while index < len(line):
        char = line[index]
        if quote:
            if char == "\\" and quote == '"':
                index += 1
            elif char == quote:
                quote = None
        elif char in "\"'":
            quote = char
        elif char == "#":
            return index
        index += 1
    return None


def _statements(text: str):
    """Yield each complete TOML statement with its starting line and parsed keys."""
    parts = []
    for index, line in enumerate(io.StringIO(text)):
        parts.append(line)
        try:
            value = tomllib.loads("".join(parts))
        except tomllib.TOMLDecodeError:
            continue
        yield index + 1 - len(parts), "".join(parts), value
        parts.clear()
    if parts:
        raise tomllib.TOMLDecodeError("Incomplete statement", "".join(parts), 0)


def _region(lines: list[str], table: str | None) -> tuple[int, int] | None:
    """The lines of `[table]` (None: the top level) after its header, as a range, or None without one."""

    start = 0
    if table is not None:
        start = next((index + 1 for index, line in enumerate(lines)
                      if _header(line) == table and not line.lstrip().startswith("[[")), -1)
        if start == -1:
            return None
    end = next((index for index in range(start, len(lines)) if _header(lines[index]) is not None), len(lines))
    return start, end


def _key_line(lines: list[str], region: tuple[int, int] | None, table: str | None, key: str, text: str,
              path: Path) -> int | None:
    pattern = re.compile(rf"^\s*[\"']?{re.escape(key)}[\"']?\s*=")
    index = next((index for index in range(*region) if pattern.match(lines[index])), None) if region else None
    name = f"{table}.{key}" if table else key
    if index is None:
        if read_value(text, table, key) is not MISSING:
            raise SettingsError(f"{path}: {name} is set as a dotted key or an inline table; change it there by hand", file=path)
        return None
    if "\n" in lines[index]:
        number = 1 + sum(line.count("\n") + 1 for line in lines[:index])
        raise SettingsError(f"{path}: {name} spans more than one line; change it there by hand", file=path, line=number)
    return index


def set_line(text: str, table: str | None, key: str, rendered: str, path: Path) -> str:
    """`text` with `key = <rendered>` in `table`: the value replaced in place (its comment kept), or a line added."""

    lines = [statement.rstrip("\r\n") for _, statement, _ in _statements(text)]
    region = _region(lines, table)
    index = _key_line(lines, region, table, key, text, path)
    if index is not None:
        line = lines[index]
        start = line.index("=") + 1
        start += len(line[start:]) - len(line[start:].lstrip())
        end = _comment_at(line[start:])
        end = len(line) if end is None else start + end
        while end > start and line[end - 1] in " \t":
            end -= 1
        lines[index] = line[:start] + rendered + line[end:]
    elif region is None:
        while lines and not lines[-1].strip():
            lines.pop()
        lines += ([""] if lines else []) + [f"[{table}]", f"{key} = {rendered}"]
    else:
        keys = [at for at in range(*region) if lines[at].strip() and not lines[at].lstrip().startswith("#")]
        if keys:
            at = keys[-1] + 1
        elif table is not None:
            at = region[0]
        else:
            at = next((at for at in range(*region) if not lines[at].lstrip().startswith("#")), region[1])
        lines.insert(at, f"{key} = {rendered}")
        if table is None and at + 1 < len(lines) and _header(lines[at + 1]) is not None:
            lines.insert(at + 1, "")
    return "\n".join(lines) + "\n"


def drop_line(text: str, table: str | None, key: str, path: Path) -> str:
    """`text` without the line that sets `key` in `table`."""

    lines = [statement.rstrip("\r\n") for _, statement, _ in _statements(text)]
    index = _key_line(lines, _region(lines, table), table, key, text, path)
    if index is not None:
        del lines[index]
    return "\n".join(lines) + ("\n" if lines else "")


def split(text: str, ours: Callable[[str], bool]) -> tuple[list[str], list[str]]:
    """The lines outside the tables whose header `ours` picks, and the lines inside them."""

    kept: list[str] = []
    picked: list[str] = []
    inside = False
    for _, statement, _ in _statements(text):
        header = _header(statement)
        if header is not None:
            inside = ours(header)
        (picked if inside else kept).extend(statement.rstrip("\r\n").split("\n"))
    return kept, picked


def for_save(location: Path, text: str) -> str:
    """Drop retired switches from older [share] tables whenever this settings file is saved."""

    data = tomllib.loads(text)  # never write a file agt can't read back
    share = data.get("share")
    if not isinstance(share, dict) or RETIRED_SHARE_KEYS.isdisjoint(share):
        return text
    statements = list(_statements(text))
    # A root assignment (inline or dotted) must become a regular [share] table
    # so the settings writer can later replace it together with its subtables.
    root_assignment = False
    for _, statement, value in statements:
        if statement.lstrip().startswith("["):
            break
        root_assignment |= "share" in value
    kept = []
    table = None
    skip_table = False
    for _, statement, value in statements:
        if statement.lstrip().startswith("["):
            header = value.get("share")
            table = "share" if header == {} else "other"
            skip_table = "share" in value and (root_assignment or
                         isinstance(header, dict) and not RETIRED_SHARE_KEYS.isdisjoint(header))
        elif table is None and "share" in value:
            continue
        elif table == "share" and not RETIRED_SHARE_KEYS.isdisjoint(value):
            continue
        if not skip_table:
            kept.append(statement)
    remaining = "".join(kept)
    if root_assignment:
        if remaining and not remaining.endswith("\n"):
            remaining += "\n"
        remaining += "[share]\n" + "".join(
            f"{_inline_value(key)} = {_inline_value(value)}\n"
            for key, value in share.items() if key not in RETIRED_SHARE_KEYS)
    elif not kept or "share" not in tomllib.loads(remaining):
        remaining += ("\n" if remaining and not remaining.endswith("\n") else "") + "[share]\n"
    return remaining


def _inline_value(value: Any) -> str:
    """Render values from tomllib, including nested inline tables and TOML dates."""
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{_inline_value(k)} = {_inline_value(v)}" for k, v in value.items()) + " }"
    if isinstance(value, list):
        return "[" + ", ".join(_inline_value(v) for v in value) + "]"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (int, float)):
        return repr(value)
    return value.isoformat()


def write(location: Path, text: str) -> Path:
    text = for_save(location, text)
    fsutil.make_private_dir(location.parent)
    fsutil.write_text(location, text)
    return location


def replace_tables(location: Path, ours: Callable[[str], bool], rendered: str) -> Path:
    """Rewrite the tables whose header `ours` picks with `rendered`, keeping every other line."""

    try:
        text = location.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    return write(location, replacing_tables(text, ours, rendered))


def replacing_tables(text: str, ours: Callable[[str], bool], rendered: str) -> str:
    """Render a table replacement from the bytes a locked writer already read."""
    kept = split(text, ours)[0]
    while kept and not kept[-1].strip():
        kept.pop()
    if not kept:
        kept = ["# agt settings. See docs/configuration.md."]
    return "\n".join(kept) + "\n" + ("\n" + rendered if rendered else "")
