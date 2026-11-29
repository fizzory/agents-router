"""What waits for you: agt share's attention list, and its log of events.

Every writing run updates `state/share/attention.json`. Each entry says what
happened, who acts on it (`who`):

- `choice`: you decide (a conflict, a new item waiting for targets);
- `action`: you do something by hand (fix a file agt can't read);
- `agent`: an agent can run the fix alone.

Each entry also has the command that fixes it (`fix`, one or more), and when
agt first saw it (`since`), which survives later runs. A command that names
one item replaces only that item's entries; a frozen folder belongs to the
whole run. `status` works the list out fresh and never writes it.

Events that pass (a write skipped because a copy changed meanwhile, a write
that failed) go to `state/share/events.jsonl`, at most one line per item,
kind and day, and the file is kept under 256 KB.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import contextlib
import json
import re
import time
from pathlib import Path
from typing import Any

from agents_router import fsutil
from agents_router.share import engine
from agents_router.share import plan as planner
from agents_router.share.state import State, share_dir

FAILING_RUNS = 3
EVENTS_LIMIT = 256 * 1024
FOLDER = "folder"  # the item key of entries about a whole folder


def path() -> Path:
    return share_dir() / "attention.json"


def events_path() -> Path:
    return share_dir() / "events.jsonl"


def _entry(kind: str, item: str, who: str, message: str, fix: list[str], label: str = "", **extra: Any) -> dict[str, Any]:
    return {"id": ":".join(part for part in (kind, item, label) if part), "kind": kind, "item": item, "who": who,
            "message": message, "fix": fix, **extra}


def entries(plan: planner.Plan, current: State) -> list[dict[str, Any]]:
    """The list as this plan sees it, without `since`."""

    found = []
    for item in plan.items:
        name, decision = item.name, item.decision
        if decision is None:
            continue
        # The copies the conflict is about (the edited ones), else every copy.
        folders = list(decision.labels) or sorted({label for copy in item.copies for label in copy.labels})
        where = ", ".join(folders)
        if decision.action == engine.CONFLICT:
            found.append(_entry("conflict", item.key, "choice", f"{name} differs between {where} ({decision.reason})",
                                [f"agt share resolve {name}"], folders=folders))
        elif decision.action == engine.PENDING_DELETE:
            found.append(_entry("delete", item.key, "choice",
                                f"{name}'s original was deleted in {', '.join(decision.labels)}; its other copies wait",
                                [f"agt share rm {name}"], folders=list(decision.labels)))
        elif decision.action == engine.WAIT and decision.reason != "saved less than 3 s ago":
            found.append(_entry("unreadable", item.key, "action", f"agt can't read {name}: {decision.reason}", [],
                                folders=folders, why=decision.reason))
        elif decision.reason == planner.NEW_WAITING and any(
                cell.note.startswith(planner.NEW_WAITING) for cell in item.cells.values()):
            found.append(_entry("new", item.key, "choice", f"{name} is new. Pick where it goes",
                                [f"agt share pick {name} --in <label>"], folders=folders))
        failing = (current.items.get(item.key) or {}).get("failing") or {}
        if failing.get("runs", 0) >= FAILING_RUNS:
            found.append(_entry("failing", item.key, "action",
                                f"agt couldn't write {name} in the last {failing['runs']} runs: {failing.get('message', '')}", [],
                                folders=list(failing.get("labels") or []), runs=failing["runs"]))
    for frozen in plan.frozen:
        label = frozen["label"]
        found.append(_entry("frozen", FOLDER, "choice",
                            f"{frozen['gone']} of {frozen['known']} {frozen['kind']} disappeared from {label} at once, "
                            "so agt deletes nothing there until you say", planner.freeze_commands(label, plan.options.project), label))
    for skipped in plan.unrenamed:
        found.append(_entry("rename", f"{skipped['kind']}/{skipped['old']}", "choice", skipped["message"],
                            [f"agt share mv {skipped['old']} {skipped['new']}"] if skipped.get("new") else []))
    if plan.instructions is not None:
        from agents_router.share import instructions

        found += instructions.attention(plan.instructions)
    if plan.mcp is not None:
        from agents_router.share import mcp

        found += mcp.attention(plan.mcp)
    if plan.hooks is not None:
        from agents_router.share import hooks

        found += hooks.attention(plan.hooks)
    if plan.plugins is not None:
        from agents_router.share import plugins

        found += plugins.attention(plan.plugins)
    if getattr(plan, "plugin_parts", None) is not None:
        from agents_router.share import plugin_parts

        found += plugin_parts.attention(plan.plugin_parts)
    return found


def grouped(found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The entries as things to do: one that differs only in its folder joins the others (a plugin waiting for the
    same answer in two CLIs is one answer). A joined entry names every folder (`labels`), in its message and in
    each fix (`--in a,b`), and keeps every entry's id (`ids`)."""

    groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for entry in found:
        if entry["kind"] == "adopt" and entry.get("label"):
            key: tuple[str, ...] = ("adopt", entry["item"])  # one `agt share adopt a b` adds every missing section
        elif entry.get("label") and "why" in entry:
            key = (entry["kind"], entry["item"], entry["why"])
        else:
            key = (entry["id"],)
        groups.setdefault(key, []).append(entry)
    joined = []
    for entries in groups.values():
        first = entries[0]
        labels = [entry["label"] for entry in entries if entry.get("label")]
        merged = {**first, "ids": [entry["id"] for entry in entries], "labels": labels}
        if len(labels) > 1 and first["kind"] == "adopt":
            merged["message"] = (f"the instruction files in {', '.join(labels[:-1])} and {labels[-1]} have no agt share "
                                 "block, so they don't share instructions")
            merged["fix"] = ["agt share adopt " + " ".join(labels)]
        elif len(labels) > 1:
            label = first["label"]
            names = ", ".join(labels[:-1]) + " and " + labels[-1]
            merged["message"] = re.sub(rf" {re.escape(label)}(?=[:;])", lambda _: " " + names, first["message"], count=1)
            merged["fix"] = [fix[:-len(label)] + ",".join(labels) if fix.endswith(" " + label) else fix
                             for fix in first.get("fix", [])]
        joined.append(merged)
    return joined


@dataclass
class Summary:
    changes: dict[str, list[str]]
    entries: list[dict[str, Any]]
    waits: list[dict[str, Any]]
    complete: bool

    def counts(self) -> dict[str, int]:
        return {"to_sync": len(self.changes), "waits": len(self.waits)}

    def cached(self) -> dict[str, Any] | None:
        if not self.complete:
            return None
        content = json.dumps({k: sorted(v) for k, v in self.changes.items()}, sort_keys=True)
        return {**self.counts(), "digest": hashlib.sha256(content.encode()).hexdigest(), "attention": self.waits}


def summary(plan: planner.Plan, current: State) -> Summary:
    """Count a distinct item once, however many eligible folders need a write."""

    from agents_router.share import hooks, names, plugin_parts

    changes: dict[str, list[str]] = {}
    branch_removals = {item.key for item in plan.items if item.decision and
                       item.decision.reason.startswith("its original isn't checked out here")}
    for change in plan.changes:
        key = f"{change.kind}/{names.identity(change.name)}"
        if change.action != "remove" or key in branch_removals:
            changes.setdefault(key, []).append(str([change.action, change.version, sorted(change.labels)]))
    if plan.instructions and plan.instructions.writes:
        changes["instructions"] = [str(plan.instructions.decision.version), *(c.label for c in plan.instructions.writes)]
    if plan.claude_import and plan.claude_import.action in ("make", "remove"):
        changes["repo-import"] = [plan.claude_import.action]
    for kind in (plan.mcp, plan.plugins):
        if kind:
            for item, label in kind.writes:
                changes.setdefault(item.key, []).append(str([label, item.decision.version]))
    if plan.hooks:
        for name, label in hooks.changes(plan.hooks):
            changes.setdefault("hooks/" + name, []).append(label)
    if plan.plugin_parts:
        for name, detail in plugin_parts.changes(plan.plugin_parts, plan.included):
            changes.setdefault("plugin-parts/" + name, []).append(detail)
    found = entries(plan, current)
    return Summary(changes, found, grouped(found), not plan.fresh_edits)


def commands(entry: dict[str, Any]) -> list[str]:
    """An entry's fixes as a person types them. Resolving and picking with no answer ask for it (an agent gets
    the choices), so those go bare; any other placeholder reads <cli>."""

    return [fix.replace(" --prefer <label>", "").replace(" --in <label>", "").replace("<label>", "<cli>")
            for fix in entry.get("fix") or []]


def load() -> list[dict[str, Any]]:
    data = fsutil.read_json(path(), {})
    return list(data.get("entries") or []) if isinstance(data, dict) else []


def save(plan: planner.Plan, current: State, keys: set[str] | None = None) -> list[dict[str, Any]]:
    """Update the list from a run's plan. With `keys`, only those items' entries are replaced."""

    now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    before = load()
    since = {entry.get("id"): entry.get("since") for entry in before}
    kept = [] if keys is None else [entry for entry in before if entry.get("item") not in keys]
    fresh = [{**entry, "since": since.get(entry["id"]) or now} for entry in entries(plan, current)
             if keys is None or entry["item"] in keys]
    result = kept + fresh
    from agents_router.share import scope

    target = scope.current()
    metadata = {"root": str(target.root.resolve()), "owner": str((target.main or target.root).resolve())} if target.project else {}
    record = {"entries": result, **metadata}
    if (result or before or path().exists()) and record != fsutil.read_json(path(), {}):
        fsutil.make_private_dir(path().parent)
        fsutil.write_json(path(), record)
    return result


def event(kind: str, item: str, message: str) -> None:
    """Log something that happened, once per item, kind and day."""

    day = time.strftime("%Y-%m-%d")
    location = events_path()
    try:
        lines = location.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        lines = []
    for line in lines:
        with contextlib.suppress(ValueError):
            seen = json.loads(line)
            if (seen.get("day"), seen.get("item"), seen.get("kind")) == (day, item, kind):
                return
    line = json.dumps({"day": day, "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "kind": kind, "item": item,
                       "message": message}, ensure_ascii=False)
    if sum(len(entry) + 1 for entry in lines) + len(line) > EVENTS_LIMIT:
        lines = lines[len(lines) // 2:]  # the older half goes
        fsutil.make_private_dir(location.parent)
        fsutil.write_text(location, "\n".join(lines) + ("\n" if lines else ""))
    fsutil.make_private_dir(location.parent)
    with location.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
