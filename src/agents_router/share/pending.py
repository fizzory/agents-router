"""The last completed read-only check per scope, outside the app's watched state folder."""

from __future__ import annotations

import contextlib
import json
import os
import time
from pathlib import Path
from typing import Any

from agents_router import fsutil
from agents_router.config import cache_dir
from agents_router.share import scope

LOCK_TIMEOUT = 10


def path() -> Path:
    return cache_dir() / "share" / "pending.json"


def key(target: scope.Scope) -> str:
    return target.key or "user"


def _unknown_path() -> Path:
    # The cache folder and its lock can both be unwritable while state is healthy.
    return scope.share_root() / "cache-invalidated"


def _mark_unknown() -> None:
    with contextlib.suppress(OSError):
        fsutil.write_json(_unknown_path(), time.time_ns())


def _strings(value) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _count(value) -> bool:
    return type(value) is int and 0 <= value < 2**64


def _timestamp(value) -> bool:
    return type(value) in (float, int) and 0 <= value < 2**64


def _attention(entry) -> bool:
    return (isinstance(entry, dict) and all(isinstance(entry.get(k), str) for k in ("kind", "item", "who", "message"))
            and _strings(entry.get("ids")) and bool(entry["ids"]) and _strings(entry.get("fix"))
            and (entry["kind"] != "new" or bool(entry["fix"]))
            and _strings(entry.get("folders", [])) and isinstance(entry.get("why", ""), str))


def _scope_record(record) -> bool:
    return (isinstance(record, dict) and all(_count(record.get(k)) for k in ("started", "to_sync", "waits"))
            and _timestamp(record.get("checked_at")) and isinstance(record.get("digest"), str)
            and all(record.get(k) is None or isinstance(record[k], str) for k in ("root", "owner"))
            and isinstance(record.get("attention"), list) and all(_attention(e) for e in record["attention"]))


def load(*, strict: bool = False) -> dict:
    try:
        data = fsutil.read_json(path(), {})
        if not isinstance(data, dict):
            data = {}
        try:
            cutoff = int(fsutil.read_text(_unknown_path()))
        except FileNotFoundError:
            cutoff = 0
    except (OSError, RecursionError, ValueError):
        if strict:
            raise
        return {}

    def valid(name, check):
        rows = data.get(name)
        return {k: v for k, v in rows.items() if check(v)} if isinstance(rows, dict) else {}

    result = {"scopes": valid("scopes", _scope_record), "invalidated": valid("invalidated", _count),
            "families": valid("families", lambda v: isinstance(v, dict) and _count(v.get("started"))
                              and _strings(v.get("members"))),
            "shown": valid("shown", lambda v: isinstance(v, dict) and isinstance(v.get("digest"), str)
                           and _timestamp(v.get("time")))}

    for name in ("sessions", "wait_markers"):
        if isinstance(data.get(name), dict):
            result[name] = data[name]
    if _strings(data.get("hinted")):
        result["hinted"] = data["hinted"]
    if cutoff:
        invalidated = result["invalidated"]
        invalidated["*"] = max(cutoff, invalidated.get("*", 0))
        result["scopes"] = {k: row for k, row in result["scopes"].items() if row["started"] >= cutoff}
    return result


def _save(data, budget=None):
    # The popover reads only this first line. The whole document is valid JSON.
    user = data["scopes"].get("user")
    counts = {k: user[k] for k in ("started", "to_sync", "waits")} if user else None
    header = '{"user":' + json.dumps(counts) + ',\n'
    content = (header + json.dumps(data, ensure_ascii=False)[1:] + "\n").encode("utf-8")
    fsutil.write_private(path(), content, before_replace=budget.check if budget else None)


def invalidate(target: scope.Scope | None = None, *, family: bool = False) -> None:
    """A scope changed. None covers settings changes affecting every checkout, including unchecked ones."""

    try:
        _invalidate(target, family)
    except (OSError, RecursionError, ValueError):
        _mark_unknown()


def _invalidate(target, family):
    with fsutil.file_lock(path().with_suffix(".lock"), timeout=0):
        data = load(strict=True)
        scopes = data.setdefault("scopes", {})
        if target is None:
            scopes.clear()
            data["invalidated"] = {"*": time.time_ns()}
        else:
            invalidated = data.setdefault("invalidated", {})
            now = time.time_ns()
            invalidated[key(target)] = now
            scopes.pop(key(target), None)
            if family:
                owner = os.path.realpath(target.root)
                data.get("families", {}).pop(owner, None)
                invalidated["family/" + owner] = now
                for k in [k for k, record in scopes.items() if record.get("owner") == owner]:
                    scopes.pop(k)
                    invalidated[k] = now
        _save(data)


def _merge_families(data: dict, started: int, families: dict) -> None:
    """Reconcile only owners whose Git enumeration succeeded and is still current."""
    membership = data.setdefault("families", {})
    invalidated = data.get("invalidated", {})
    accepted = {}
    for owner, members in families.items():
        cutoff = max(invalidated.get("*", 0), invalidated.get("family/" + owner, 0),
                     membership.get(owner, {}).get("started", 0))
        if started >= cutoff:
            accepted[owner] = set(members)
    scopes = data.get("scopes", {})
    for k, previous in list(scopes.items()):
        owner = previous.get("owner")
        members = accepted.get(owner)
        if members is None or previous.get("root") == owner or k in members:
            continue
        if previous["started"] > started:
            members.add(k)  # a later session already found this worktree
        else:
            del scopes[k]
            data.get("shown", {}).pop(k, None)
    for owner, members in accepted.items():
        membership[owner] = {"started": started, "members": sorted(members)}


def record(started: int, results: dict[scope.Scope, dict[str, Any] | None], *, notify: bool = False,
           timeout: float = LOCK_TIMEOUT, budget=None, finish=None, families=None) -> list[scope.Scope] | str | None:
    """Merge completed scopes under the cache lock and use the newest valid counts for notices.

    A startup budget bounds the reads used to prepare the update. Its finish callback may add
    session receipts and daily notice markers to the same publication.
    """

    def prepare():
        data = load(strict=True)
        scopes = data.setdefault("scopes", {})
        invalidated = data.get("invalidated", {})
        now = time.time()
        due = []
        effective = {}
        fresh_user = False
        shown = data.setdefault("shown", {})
        if families:
            _merge_families(data, started, families)
        membership = data.get("families", {})
        for target, result in results.items():
            k = key(target)
            owner = os.path.realpath(target.main or target.root) if target.project else None
            cutoff = max(invalidated.get("*", 0), invalidated.get("family/" + (owner or ""), 0), invalidated.get(k, 0))
            family = membership.get(owner, {}) if target.main else {}
            if family and k not in family["members"]:
                cutoff = max(cutoff, family["started"])
            if started < cutoff:
                continue
            if result is None:
                # A fresh edit postpones this count. A completed user check can
                # still deliver its independent arrival receipt.
                fresh_user |= target == scope.USER
                continue
            previous = scopes.get(k, {})
            if previous.get("started", 0) > started:
                result = previous
            else:
                scopes[k] = {**result, "started": started, "checked_at": now,
                             "root": os.path.realpath(target.root) if target.root else None, "owner": owner}
            if family and k not in family["members"]:
                family["members"].append(k)
            effective[target] = result
            last = shown.get(k, {})
            if not result["to_sync"]:
                shown.pop(k, None)
            elif notify and (last.get("digest") != result["digest"] or now - last["time"] >= 86400):
                due.append(target)
                shown[k] = {"digest": result["digest"], "time": now}
        if not (effective or families or (finish and fresh_user)):
            return None
        reply = finish(effective, due, data) if finish else None
        _save(data, budget)
        return reply if finish else due

    if budget:
        budget.check()
    try:
        with fsutil.file_lock(path().with_suffix(".lock"), timeout=timeout):
            return prepare()
    except (OSError, RecursionError, ValueError):
        if budget:
            raise  # A busy or timed-out startup leaves the previous check intact.
        _mark_unknown()
        return None
