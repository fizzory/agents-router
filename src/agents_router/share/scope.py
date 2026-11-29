"""Where agt share works: your user folders, or one repo's own project folders.

A repo you list (`agt share repo add <path>`) is a scope of its own: its
`.claude/agents`, `.codex/agents`, `.agents/` and `.kiro/` folders share the
repo's agents and skills the way your user folders share yours, with the
same planner and engine. Its worktrees are scopes too, and join by
themselves while the repo is listed. Each distinct listed real path has a
scope, and each additional worktree joins once.

Git lists the worktrees of each family once per sweep.

Each scope keeps its own state, journal, backups and attention list
(`state/share/projects/<key>/` for a repo), so runs never mix. The share code
reads the current scope from a context variable (`use()`), so the same
functions serve every scope. Picks for a repo's items go in its
`.agt/settings.toml`, under `[share.targets]`.

The list is `state/share/projects.json`. agt refuses your home folder, a
folder that holds a CLI's config folder, and anything that isn't a git
checkout. During a merge, rebase or cherry-pick, a repo is left alone.
"""

from __future__ import annotations

import contextlib
import contextvars
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time
import tomllib
from typing import Iterator

from agents_router import fsutil
from agents_router.config import state_dir

# The project folders of each CLI: (its folder, {kind: [(path, writable)]}), relative to the repo root.
PROJECT = {
    "claude": (".claude", {"agents": [(".claude/agents", True)], "skills": [(".claude/skills", True)]}),
    "codex": (".codex", {"agents": [(".codex/agents", True)], "skills": [(".agents/skills", True), (".codex/skills", False)]}),
    "antigravity": (".agents", {"agents": [(".agents/agents", True)], "skills": [(".agents/skills", True)]}),
    "kiro": (".kiro", {"agents": [(".kiro/agents", True)], "skills": [(".kiro/skills", True)]}),
}
BUSY_MARKERS = ("MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "REVERT_HEAD")


@dataclass(frozen=True)
class Scope:
    root: Path | None = None  # None: your user folders
    main: Path | None = None  # a worktree's main checkout (the listed repo)

    @property
    def project(self) -> bool:
        return self.root is not None

    @property
    def key(self) -> str:
        if self.root is None:
            return ""
        return checkout_key(os.path.realpath(self.root))

    @property
    def name(self) -> str:
        return "your user folders" if self.root is None else _short(self.root)

    @property
    def settings_file(self) -> Path | None:
        """Where this repo's picks live: its own `.agt/settings.toml` (a worktree has its copy of the repo's)."""

        return None if self.root is None else self.root / ".agt" / "settings.toml"


def checkout_key(real: str) -> str:
    return f"{re.sub(r'[^A-Za-z0-9._-]', '-', Path(real).name)[:40]}-{hashlib.sha256(real.encode()).hexdigest()[:10]}"


USER = Scope()
_CURRENT: contextvars.ContextVar[Scope] = contextvars.ContextVar("agt_share_scope", default=USER)


def current() -> Scope:
    return _CURRENT.get()


@contextlib.contextmanager
def use(scope: Scope) -> Iterator[Scope]:
    token = _CURRENT.set(scope)
    try:
        yield scope
    finally:
        _CURRENT.reset(token)


def share_root() -> Path:
    return state_dir() / "share"


def folder() -> Path:
    """This scope's state folder: `state/share`, or `state/share/projects/<key>` for a repo."""

    scope = current()
    return share_root() if not scope.project else share_root() / "projects" / scope.key


def _short(path: Path) -> str:
    home = Path.home()
    try:
        return "~/" + path.relative_to(home).as_posix()
    except ValueError:
        return str(path)


# The project folders -----------------------------------------------------------------


def project_folder(cli: str, root: Path) -> Path:
    return root / PROJECT[cli][0]


def project_locations(cli: str, root: Path) -> dict[str, list[tuple[Path, bool]]]:
    return {kind: [(root / path, writable) for path, writable in entries] for kind, entries in PROJECT[cli][1].items()}


def owner(folder: Path) -> Path | None:
    """The project root a CLI folder belongs to in the current scope, or None for a user folder."""

    scope = current()
    if scope.root is None:
        return None
    try:
        Path(os.path.abspath(folder)).relative_to(os.path.abspath(scope.root))
    except ValueError:
        return None
    return scope.root


def has_items(root: Path) -> bool:
    for cli in PROJECT:
        for kind, entries in project_locations(cli, root).items():
            for path, _ in entries:
                try:
                    if any(not entry.name.startswith(".") for entry in path.iterdir()):
                        return True
                except OSError:
                    continue
    return False


# Git ----------------------------------------------------------------------------------


def _git(root: Path, *args: str) -> str | None:
    env = os.environ.copy()
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                 "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE"):
        env.pop(name, None)
    try:
        result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=10, check=False,
                                stdin=subprocess.DEVNULL, env=env, **fsutil.no_window_kwargs())
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def toplevel(path: Path) -> Path | None:
    found = _git(path, "rev-parse", "--show-toplevel")
    return Path(found) if found else None


UNVERIFIED = "git couldn't verify this checkout. Run `agt share sync` once git can read it"


def busy(root: Path) -> str | None:
    """The in-progress Git operation, UNVERIFIED on an unreadable checkout, or None if clean."""

    found = _git(root, "rev-parse", "--absolute-git-dir")
    if not found or not os.path.lexists(root / ".git"):
        return UNVERIFIED
    for marker in BUSY_MARKERS:  # all of them live in the worktree's own git folder
        try:
            (Path(found) / marker).stat()
        except FileNotFoundError:
            continue
        except OSError:
            return UNVERIFIED
        return marker.lower().replace("_head", "").replace("_", " ").replace("-", " ")
    return None


def _worktree_paths(root: Path) -> list[str] | None:
    """Git's worktree paths, or None on failure. The first entry can be a separate git dir."""

    listed = _git(root, "worktree", "list", "--porcelain")
    if listed is None:
        return None
    return [line[len("worktree "):] for line in listed.splitlines() if line.startswith("worktree ")]


def worktrees(root: Path) -> list[Path]:
    """The other worktrees of a checkout (not the checkout itself), as git lists them."""

    found = [Path(path) for path in _worktree_paths(root) or []]
    real = os.path.realpath(root)
    return [path for path in found if os.path.realpath(path) != real and os.path.lexists(path / ".git")]


DirectoryId = tuple[int, int] | str


def _directory_id(path: str | Path, *, strict: bool = False) -> DirectoryId | None:
    """A directory's identity through links and case aliases. With strict=True, propagate stat errors."""

    try:
        info = os.stat(path)
    except (OSError, ValueError):
        if strict:
            raise
        return None
    if not stat.S_ISDIR(info.st_mode):
        return None
    if not info.st_dev or not info.st_ino:
        return os.path.normcase(os.path.realpath(path))
    return info.st_dev, info.st_ino


def _matches_checkout(paths: list[str], identity: DirectoryId, git_entry: str) -> bool:
    if any(_directory_id(path) == identity for path in paths):
        return True
    # Git can name the target of a symlinked .git directory as its first worktree.
    git_id = _directory_id(git_entry)
    return git_id is not None and _directory_id(paths[0]) == git_id


def _family(root: Path, identity: DirectoryId) -> list[str]:
    git_entry = root / ".git"
    if not (git_entry.is_file() or git_entry.is_dir()):
        return []
    paths = _worktree_paths(root)
    return paths if paths and (git_entry.is_file() or _matches_checkout(paths, identity, str(git_entry))) else []


def committed(root: Path, path: Path) -> bool:
    """Whether git has ever had this file (so it can come back with a checkout)."""

    try:
        relative = Path(os.path.abspath(path)).relative_to(os.path.abspath(root)).as_posix()
    except ValueError:
        return False
    return bool(_git(root, "log", "-1", "--format=%H", "--all", "--", relative))


def refuse(root: Path, user_folders: list[Path]) -> str | None:
    """Why a folder can't be a shared repo, or None. `user_folders` are your CLIs' own folders (`~/.claude` and the like)."""

    home = Path.home().resolve()
    real = Path(os.path.realpath(root))
    if real == home:
        return "your home folder holds your user folders; it can't be a repo too"
    if not real.is_dir():
        return f"no such folder: {root}"
    for folder in user_folders:
        mine = Path(os.path.realpath(folder))
        if real == mine or mine.is_relative_to(real):
            return f"{_short(real)} holds your CLI folder {_short(mine)}, which shares as a user folder"
    top = toplevel(real)
    if top is None:
        return f"{_short(real)} isn't in a git checkout"
    if Path(os.path.realpath(top)) != real:
        return f"{_short(real)} is inside the checkout {_short(top)}; add that instead"
    return None


# The list -----------------------------------------------------------------------------


def list_path() -> Path:
    return share_root() / "projects.json"


def listed() -> list[dict]:
    data = fsutil.read_json(list_path(), {}) or {}
    return [entry for entry in (data.get("repos") or []) if isinstance(entry, dict) and entry.get("root")]


def _save(repos: list[dict]) -> None:
    fsutil.make_private_dir(share_root())
    fsutil.write_json(list_path(), {"repos": repos})


def add(root: Path, how: str = "command") -> bool:
    """List a repo. Returns False when it already was."""

    real = os.path.realpath(root)
    repos = listed()
    if any(os.path.realpath(entry["root"]) == real for entry in repos):
        return False
    entry = {"root": real, "added": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "how": how}
    _remember_checkout(entry, _directory_id(real))
    repos.append(entry)
    _save(repos)
    from agents_router.share import pending

    pending.invalidate(Scope(root), family=True)
    return True


def remove(root: Path) -> bool:
    real = os.path.realpath(root)
    repos = listed()
    kept = [entry for entry in repos if os.path.realpath(entry["root"]) != real]
    if len(kept) == len(repos):
        return False
    _save(kept)
    from agents_router.share import pending

    pending.invalidate(Scope(root), family=True)
    return True


def _git_dir(checkout: Path) -> Path | None:
    entry = checkout / ".git"
    if entry.is_dir():
        return entry
    if not entry.is_file():
        return None
    try:
        line = os.fsdecode(entry.read_bytes()).rstrip("\r\n")
        if line.startswith("gitdir: "):
            return Path(os.path.realpath(os.path.join(checkout, line[len("gitdir: "):]), strict=True))
    except (OSError, ValueError):
        pass
    return None


def _remember_checkout(entry: dict, identity: DirectoryId | None) -> None:
    # A case alias can be matched against the current directory's identity without
    # opening another listed path. Refresh the identity during explicit sweeps.
    if isinstance(identity, tuple):
        entry["directory_id"] = list(identity)
    else:
        entry.pop("directory_id", None)
    # Git lists a separate admin directory instead of its checkout. Remember the
    # association during registration or a manual sweep, when that root is in scope.
    root = Path(entry["root"])
    git_dir = _git_dir(root)
    if git_dir and (resolved := os.path.realpath(git_dir)) != str(root / ".git") and not (git_dir / "commondir").is_file():
        entry["git_dir"] = resolved
    else:
        entry.pop("git_dir", None)


def _linked_to(checkout: Path, registries: set[DirectoryId]) -> bool:
    """The .git file must point directly into the registry that listed this worktree."""

    git_dir = _git_dir(checkout)
    return git_dir is not None and not (checkout / ".git").is_dir() and _directory_id(git_dir.parent) in registries


def scopes(*, worktrees_join: bool = True, prune: bool = False, families: dict | None = None) -> list[Scope]:
    """Return accessible listed repos and their worktrees. A locked mutation may prune roots that no longer name directories.

    Listed roots with the same real path share a scope. Each additional worktree joins once.
    It follows the listed main checkout when available, or the first listed worktree of its family.
    """

    repos = listed()
    alive = []
    roots: dict[str, Path] = {}
    checkouts: dict[DirectoryId, Path] = {}
    for entry in repos:
        root = Path(entry["root"])
        try:
            identity = _directory_id(root, strict=True)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except (OSError, ValueError):
            alive.append(entry)  # keep an inaccessible checkout for the next call
            continue
        if identity is None:
            continue
        if prune:
            entry = entry.copy()
            _remember_checkout(entry, identity)
        alive.append(entry)
        roots.setdefault(os.path.realpath(root), root)
        checkouts.setdefault(identity, root)
    if prune and alive != repos:
        _save(alive)
        from agents_router.share import pending

        retained = {e["root"] for e in alive}
        for entry in repos:
            if entry["root"] not in retained:
                pending.invalidate(Scope(Path(entry["root"])), family=True)
    if not worktrees_join:
        return [Scope(root) for root in roots.values()]
    seen = set(checkouts)  # every listed directory, then each worktree as it joins
    covered: dict[DirectoryId, set[DirectoryId]] = {}  # listed checkouts and the registries that claim them
    joined: dict[str, list[Path]] = {}
    # Main checkouts first: one git call from there covers the worktrees listed beside it.
    mains = {identity for identity, root in checkouts.items() if os.path.isdir(root / ".git")}
    for checkout in sorted(checkouts, key=lambda identity: identity not in mains):
        root = checkouts[checkout]
        if checkout in covered and _linked_to(root, covered[checkout]):
            if families is not None:
                families[os.path.realpath(root)] = []
            continue
        mine = joined[str(root)] = []
        family = _family(root, checkout)
        if not family:
            continue
        main = root if checkout in mains else Path(family[0])
        git_dir = main / ".git"
        if checkout not in mains and not git_dir.is_dir():
            git_dir = main  # git lists a separate git dir itself as its first entry
        registry = _directory_id(git_dir / "worktrees")
        for path in family:
            identity = _directory_id(path)
            if identity is None:
                continue
            if identity in checkouts and identity != checkout and registry is not None:
                covered.setdefault(identity, set()).add(registry)
            if identity in seen:
                continue
            candidate = Path(path)
            if (candidate == main and (candidate / ".git").is_dir()) or (
                    registry is not None and _linked_to(candidate, {registry})):
                seen.add(identity)
                mine.append(candidate)
        if families is not None:
            families[os.path.realpath(root)] = [Scope(member).key for member in mine]
    found: list[Scope] = []
    for root in roots.values():
        found.append(Scope(root))
        found += [Scope(path, root) for path in joined.get(str(root), [])]
    return found


def current_checkout(top: Path, *, worktrees_join: bool) -> Scope | None:
    """Match the session's git toplevel without expanding or pruning the listed repos."""

    entries = listed()
    roots = {entry["root"]: Path(entry["root"]) for entry in entries}
    real = os.path.realpath(top)

    def registered(path: str) -> Path | None:
        if path in roots:
            return roots[path]
        # The other spelling can be a separate checkout on a case-sensitive volume.
        # Consult its registered identity, without opening that path.
        aliases = [e for e in entries if e["root"].casefold() == path.casefold()]
        if aliases:
            identity = _directory_id(path)
            if isinstance(identity, tuple):
                return next((roots[e["root"]] for e in aliases if e.get("directory_id") == list(identity)), None)
        return None

    if root := registered(real):
        return Scope(root)
    if not roots or not worktrees_join:
        return None
    mine = _git_dir(top)
    family = _worktree_paths(top) if mine else None
    if not family:
        return None
    main = Path(family[0])
    common = main / ".git" if (main / ".git").is_dir() else main
    registry = _directory_id(common / "worktrees")
    if registry is None:
        return None
    if _directory_id(mine) != _directory_id(common):
        if not _linked_to(top, {registry}) or not any(
                path.casefold() == real.casefold() and _directory_id(path) == _directory_id(top) for path in family[1:]):
            return None

    owner = registered(str(main)) if common != main else next(
        (roots[e["root"]] for e in entries if e.get("git_dir") == str(common)
         and (entry := _git_dir(roots[e["root"]])) and _directory_id(entry) == _directory_id(common)), None)
    if owner is None:
        members = {str(root) for path in family[1:] if (root := registered(path)) and _linked_to(root, {registry})}
        owner = next((root for name, root in roots.items() if name in members), None)
    return Scope(top, owner) if owner else None


def scope_of(cwd: Path, targets: list[Scope] | None = None, *, root_only: bool = False) -> Scope | None:
    """The listed repo or worktree containing cwd. With root_only, cwd must name the checkout itself."""

    if targets is None:
        from agents_router.share import settings

        targets = scopes(worktrees_join=settings.load().worktrees == "auto")
    if not targets:
        return None
    by_path = {}
    by_id = {}
    for scope in targets:
        by_path.setdefault(os.path.realpath(scope.root), scope)
        identity = _directory_id(scope.root)
        if identity is not None:
            by_id.setdefault(identity, scope)
    path = Path(os.path.realpath(cwd))
    for parent in (path,) if root_only else (path, *path.parents):
        match = by_path.get(str(parent)) or by_id.get(_directory_id(parent))
        if match is not None:
            return match
        if os.path.lexists(parent / ".git"):
            break  # an unlisted checkout nested inside a listed repo has its own items
    return None


# Repos your CLIs know ------------------------------------------------------------------


def known_projects(claude_folders: list[Path], codex_home: Path | None, user_folders: list[Path]) -> list[Path]:
    """Folders your CLIs keep project lists for: Claude's `.claude.json`, Codex's `[projects]`, Antigravity's list."""

    found: list[str] = []
    files = [Path.home() / ".claude.json", *(folder / ".claude.json" for folder in claude_folders)]
    for path in files:
        data = fsutil.read_json(path, {}) or {}
        projects = data.get("projects") if isinstance(data, dict) else None
        if isinstance(projects, dict):
            found += [key for key in projects if isinstance(key, str)]
    if codex_home is not None:
        try:
            data = tomllib.loads((codex_home / "config.toml").read_text(encoding="utf-8"))
            found += [key for key in (data.get("projects") or {}) if isinstance(key, str)]
        except (OSError, tomllib.TOMLDecodeError):
            pass
    gemini = fsutil.read_json(Path.home() / ".gemini" / "projects.json", {})
    if isinstance(gemini, dict):
        found += [key for key in (gemini.get("projects") or gemini) if isinstance(key, str) and key.startswith("/")]
    roots = []
    for key in dict.fromkeys(found):
        path = Path(key)
        if path.is_dir() and refuse(path, user_folders) is None and path not in roots:
            roots.append(path)
    return roots
