"""Sharing migration, session entries, scoped checks, receipts and pending counts."""

import argparse
import contextlib
import threading
import io
import json
import os
from pathlib import Path

import re
import subprocess
import sys
import time
import unittest
from unittest.mock import Mock, patch

from helpers import set_times
from test_share_items import ItemBase
from test_share_sync import ProjectFixture, age

from agents_router import cli, fsutil, synclog, tools
from agents_router.config import load_config
from agents_router.share import apply, attention, commands, exclude, providers, scope, settings, triggers, pending, watch


def lines(path):
    path = Path(path)
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


class WatchBase(ItemBase):
    def break_launcher(self):
        launcher = self.agt_home / "bin" / "agt-run"
        launcher.write_text(re.sub(r"^PY=.*$", "PY='/gone/python'", launcher.read_text(), flags=re.M))

    def launchctl(self):
        return lines(self.root / "launchctl.jsonl")

    def spawned(self):
        return lines(self.root / "spawned.jsonl")

    def hooks(self, folder, name="settings.json"):
        return fsutil.read_json(folder / name, {}).get("hooks", {})

    def commands(self, folder, name="settings.json"):
        return {event: [handler["command"] for group in groups for handler in group["hooks"]]
                for event, groups in self.hooks(folder, name).items()}

    def hook(self, sub, payload=None, *extra):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), patch("sys.stdin", io.StringIO(json.dumps({"cwd": str(self.user), **(payload or {})}))):
            self.assertEqual(cli.main(["share", sub, *extra]), 0)
        return out.getvalue()

    def config(self, *args):
        cwd = os.getcwd()
        os.chdir(self.user)
        try:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = cli.main(["config", *args])
        finally:
            os.chdir(cwd)
        self.assertEqual(code, 0, out.getvalue())
        return out.getvalue()


class SetUpTests(WatchBase):
    def legacy(self):
        self.enable()
        # Seed the historical record and files even on hosts that install no hooks today.
        foreign = {"type": "command", "command": "mine.sh"}
        records = []
        for folder in settings.load().folders:
            path = triggers._hooks_file(folder.cli, folder.path)
            if path is None:
                continue
            launcher = "'/legacy agt/bin/agt-run'"
            session = f"[ -x {launcher} ] && exec {launcher} share session --label {folder.label} || exit 0"
            hooks = {"SessionStart": [triggers._entry(triggers.SESSION_MATCHER, session)]}
            if folder.cli == "claude":
                saved = f"[ -x {launcher} ] && exec {launcher} share saved || exit 0"
                hooks["PostToolUse"] = [{"matcher": "Write", "hooks": [foreign, {"type": "command", "command": saved}]}]
            fsutil.write_json(path, {"hooks": hooks})
            records.append({"cli": folder.cli, "label": folder.label, "path": str(path)})
        fsutil.write_json(triggers.record_path(), {"files": records})
        path = triggers.plist_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("old plist")
        fsutil.write_json(Path(os.environ["FAKE_LAUNCHCTL_STATE"]), [triggers.LABEL, "another.service"])
        return foreign

    def test_unaccepted_setup_only_refreshes_launcher(self):
        for answer, flags, code in (("quit", [], 0), ("stale plan", ["--yes", "--if-plan", "stale"], 1)):
            with self.subTest(answer=answer):
                self.legacy()
                paths = [self.claude / "settings.json", self.lab / "settings.json", self.user / ".codex/hooks.json"]
                before = {p: p.read_bytes() for p in paths}
                Path(os.environ["FAKE_LAUNCHCTL_RECORD"]).unlink(missing_ok=True)
                launcher = triggers.launcher_path()
                original = launcher.read_bytes()
                self.break_launcher()
                with (patch.object(commands, "_interactive", return_value=True), patch("builtins.input", return_value="q"),
                      contextlib.redirect_stdout(io.StringIO()) as out):
                    self.assertEqual(cli.main(["setup", "--host", "claude", "--share", "off", "--roles", "off", *flags]), code)
                self.assertIn("Nothing was written", out.getvalue())
                self.assertEqual(launcher.read_bytes(), original)
                self.assertEqual(self.launchctl(), [])
                self.assertEqual({p: p.read_bytes() if p.exists() else None for p in paths}, before)
                self.assertEqual(triggers.plist_path().read_text(), "old plist")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["setup", "--yes", "--host", "claude", "--share", "off", "--roles", "off"]), 0)
        self.assertFalse(triggers.plist_path().exists())
        self.assertEqual(self.commands(self.claude)["PostToolUse"], ["mine.sh"])

    def test_noninteractive_setup_without_yes_preserves_legacy_hooks(self):
        self.legacy()
        paths = [self.claude / "settings.json", self.lab / "settings.json", self.user / ".codex/hooks.json",
                 triggers.record_path(), triggers.plist_path()]
        before = {p: p.read_bytes() for p in paths}
        Path(os.environ["FAKE_LAUNCHCTL_RECORD"]).unlink(missing_ok=True)
        with patch("sys.stdin", io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["setup", "--host", "codex"]), 0)
        self.assertEqual({p: p.read_bytes() if p.exists() else None for p in paths}, before)
        self.assertEqual(self.launchctl(), [])

    def test_migration_preserves_wrappers_and_commands_on_other_events(self):
        self.legacy()
        path = self.claude / "settings.json"
        data = fsutil.read_json(path)
        saved = data["hooks"]["PostToolUse"][0]["hooks"][-1]["command"]
        wrapper = {"type": "command", "command": f"echo before; {saved}"}
        group = data["hooks"]["PostToolUse"][0]
        group["hooks"].append(wrapper)
        data["hooks"]["Stop"] = [triggers._entry("", saved)]
        fsutil.write_json(path, data)
        cli._refresh_share_launcher(False)
        hooks = self.commands(self.claude)
        self.assertEqual(hooks.get("PostToolUse"), ["mine.sh", wrapper["command"]])
        self.assertEqual(hooks.get("Stop"), [saved])

    def test_worker_update_doctor_and_mcp_do_not_read_or_lock_sharing(self):
        from agents_router import mcp_server, settings_write

        self.legacy()
        saved = settings.load()
        with patch.dict(os.environ, AGT_DEPTH="1"), patch.object(settings_write, "locked", wraps=settings_write.locked) as lock, \
                patch.object(settings, "load", wraps=settings.load) as load, patch.object(watch.state, "load", wraps=watch.state.load) as state_load:
            cli._refresh_share_launcher(False)
            cli._share_doctor(True)
            watch.fix(saved)
            instructions = mcp_server.Server(lambda message: None)._dispatch("initialize", {})["instructions"]
            self.assertEqual(instructions, mcp_server.INSTRUCTIONS)
            lock.assert_not_called()
            load.assert_not_called()
            state_load.assert_not_called()
        self.assertTrue(triggers.plist_path().exists())

    def test_failed_unload_retries_while_sharing_is_off(self):
        foreign = self.legacy()
        saved = settings.load()
        saved.enabled = False
        settings.save(saved)
        with patch.dict(os.environ, FAKE_LAUNCHCTL_FAIL="bootout"):
            self.assertIsNone(watch.session(None, "{}"))
        self.assertTrue(triggers.plist_path().exists())
        self.assertNotIn("version", fsutil.read_json(triggers.record_path()))
        cli._refresh_share_launcher(True)
        self.assertTrue(triggers.plist_path().exists())
        cli._refresh_share_launcher(False)
        self.assertFalse(triggers.plist_path().exists())
        self.assertEqual(fsutil.read_json(Path(os.environ["FAKE_LAUNCHCTL_STATE"])), ["another.service"])
        self.assertIn(["bootout", f"{triggers._domain()}/{triggers.LABEL}"], self.launchctl())
        self.assertEqual(self.hooks(self.claude), {"PostToolUse": [{"matcher": "Write", "hooks": [foreign]}]})
        self.assertEqual(fsutil.read_json(triggers.record_path())["version"], triggers.RECORD_VERSION)

    def test_startup_only_retires_plist_and_explicit_refresh_reconciles_hooks(self):
        self.legacy()
        path = self.lab / "settings.json"
        path.write_text("{")
        watch.on_mcp_start()
        self.assertNotIn("version", fsutil.read_json(triggers.record_path()))
        self.assertFalse(triggers.plist_path().exists())
        path.write_text("{}")
        watch.session(None, "{}")
        self.assertNotIn("version", fsutil.read_json(triggers.record_path()))
        self.assertEqual(path.read_text(), "{}")
        cli._refresh_share_launcher(False)
        self.assertEqual(fsutil.read_json(triggers.record_path())["version"], triggers.RECORD_VERSION)
        self.assertEqual(set(self.hooks(self.lab)), set() if os.name == "nt" else {"SessionStart"})
        self.assertEqual(self.commands(self.claude)["PostToolUse"], ["mine.sh"])

    def test_retired_settings_are_ignored_and_removed_on_save(self):
        self.enable()
        path = settings.path()
        text = path.read_text().replace("[share]", '[share]\nwatcher = false\npush_on_save = 7\nnotify = true')
        path.write_text(text)
        self.assertTrue(settings.load().enabled)
        for key in settings.RETIRED:
            for action in ("set", "unset"):
                args = ["config", action, f"share.{key}", *(["true"] if action == "set" else []), "--json"]
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertNotEqual(cli.main(args), 0)
                self.assertEqual(json.loads(out.getvalue())["error"]["message"],
                                 f"share.{key} is retired. Run `agt share sync` to sync your folders.")
                self.assertEqual(path.read_text(), text)
        self.config("set", "share.codex_session", "true")
        self.assertEqual(set(self.hooks(self.user / ".codex", "hooks.json")), set() if os.name == "nt" else {"SessionStart"})
        self.assertFalse(any(key in path.read_text() for key in settings.RETIRED))
        path.write_text(text)
        settings.save(settings.load())
        self.assertFalse(any(key in path.read_text() for key in settings.RETIRED))

    def test_windows_migration_cleans_legacy_hooks_without_installing_session_entries(self):
        self.legacy()
        windows = Mock(wraps=os, name="windows")
        windows.name = "nt"
        with patch.object(triggers, "os", windows):
            cli._refresh_share_launcher(False)
        self.assertEqual(self.hooks(self.user / ".codex", "hooks.json"), {})
        self.assertEqual(self.commands(self.claude), {"PostToolUse": ["mine.sh"]})

    def test_retired_key_cleanup_preserves_whole_toml_statements(self):
        import tomllib
        from agents_router import levels

        description = 'description = """Role\n[share]\nwatcher = false\n"""\n'
        nested = 'values = [\n ["share"],\n ["notify = true"],\n]\n'
        for source in (
            description + '[share]\nwatcher = true\ncodex_session = true\n',
            description + nested + '[share]\nwatcher = [\n 1, 2,\n]\nnotify = true\nkinds = ["agents", "skills"]\n',
            'share = { notify = true, codex_session = true }\n' + description,
            'share.push_on_save = [\n 1,\n]\nshare.codex_session = true\n' + nested,
        ):
            with self.subTest(source=source):
                wanted = tomllib.loads(source)
                for field in levels.RETIRED_SHARE_KEYS:
                    wanted["share"].pop(field, None)
                cleaned = levels.for_save(settings.path(), source)
                self.assertEqual(tomllib.loads(cleaned), wanted)

    def test_config_save_changes_only_real_share_statements(self):
        import tomllib

        self.enable()
        path = settings.path()
        description = 'description = """Role\n[share]\ncodex_session = false\nwatcher = true\n"""\n'
        before = description + path.read_text().replace("[share]", "[share]\nwatcher = false")
        path.write_text(before)
        self.config("set", "share.codex_session", "true")
        wanted = tomllib.loads(before)
        wanted["share"].pop("watcher")
        wanted["share"]["codex_session"] = True
        self.assertEqual(tomllib.loads(path.read_text()), wanted)

    def test_an_account_save_drops_retired_switches_in_existing_toml_forms(self):
        from agents_router import config

        path = settings.path()
        for source in ('[share]\nwatcher = false\ncodex_session = true\n',
                       'share = { notify = true, codex_session = true }\n',
                       'share.push_on_save = false\nshare.codex_session = true\n'):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('# keep me\n' + source)
            config.save_accounts(load_config())
            self.assertTrue(settings.load().codex_session)
            self.assertIn("# keep me", path.read_text())
            self.assertFalse(any(key in path.read_text() for key in settings.RETIRED))

    def test_legacy_commands_leave_old_install_untouched(self):
        self.legacy()
        before = self.launchctl()
        for args in (["watch", "--once", "--quiet"], ["saved"], *[
                ["sync", "--trigger", trigger, "--quiet", "--if-stale"] for trigger in ("session", "save", "watcher", "mcp-start")]):
            self.assertEqual(self.hook(args[0], {}, *args[1:]), "")
        self.assertEqual(self.launchctl(), before)
        self.assertTrue(triggers.plist_path().exists())
        self.assertFalse((scope.share_root() / "heartbeat.json").exists())

    def test_your_entries_stay_and_disable_removes_only_agts(self):
        mine = {"theme": "dark", "env": {"KEEP": "1"}, "hooks": {
            "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "guard.sh"}]}],
            "SessionStart": [{"matcher": "startup", "hooks": [{"type": "command", "command": "hello.sh"}]}]}}
        (self.claude / "settings.json").write_text(json.dumps(mine, indent=4) + "\n", encoding="utf-8")
        self.enable()
        data = json.loads((self.claude / "settings.json").read_text())
        self.assertEqual((data["theme"], data["env"]), ("dark", {"KEEP": "1"}))
        installed = [] if os.name == "nt" else [triggers.hook_command("session", "claude")]
        self.assertEqual(self.commands(self.claude)["SessionStart"], ["hello.sh", *installed])
        self.assertEqual(self.commands(self.claude)["PreToolUse"], ["guard.sh"])
        self.assertTrue((self.claude / "settings.json").read_text().startswith('{\n    "theme"'))  # your indent
        backups = list((self.agt_home / "state" / "share" / "backups" / "hooks").rglob("claude-settings.json"))
        self.assertEqual([json.loads(path.read_text()) for path in backups], [mine] if installed else [])
        out = self.share("disable")
        self.assertEqual("  Removed agt's entries in " in out, bool(installed))
        self.assertEqual(json.loads((self.claude / "settings.json").read_text()), mine)
        self.assertFalse((self.lab / "settings.json").exists())  # agt made it, and it held only agt's entries
        self.assertFalse((self.user / "Library" / "LaunchAgents" / f"{triggers.LABEL}.plist").exists())
        self.assertNotIn("bootstrap", [call[0] for call in self.launchctl()])

    def test_removing_a_claude_folder_takes_its_entries_out(self):
        self.enable()
        self.share("cli", "remove", "claude-lab", "--keep-copies")
        self.assertFalse((self.lab / "settings.json").exists())  # it held only agt's entries
        self.assertEqual("SessionStart" in self.commands(self.claude), os.name != "nt")

    def test_a_hooks_file_agt_cant_read_is_left_alone(self):
        (self.lab / "settings.json").write_text("{ not json", encoding="utf-8")
        out = self.enable()
        self.assertIn("isn't valid JSON", out)
        self.assertEqual((self.lab / "settings.json").read_text(), "{ not json")
        self.assertEqual("SessionStart" in self.commands(self.claude), os.name != "nt")

class HookTests(WatchBase):
    def test_fresh_agent_and_instruction_edits_preserve_completed_check(self):
        path = self.claude / "CLAUDE.md"
        path.write_text("First instruction.")
        age(path)
        self.enable("--instructions", "whole")
        for kind in ("agent", "instruction"):
            with self.subTest(kind=kind):
                if kind == "agent":
                    edited = self.agent(self.claude, "one", body="Changed.")
                else:
                    path.write_text("New instruction.")
                    edited = path
                age(edited)
                self.assertIn("1 change to sync", self.hook("session"))
                before = pending.path().read_bytes()
                set_times(edited, time.time() + 3600)
                self.assertEqual(self.hook("session"), "")
                self.assertEqual(pending.path().read_bytes(), before)
                report = json.loads(self.share("status", "--user-only", "--record-check", "--json"))
                self.assertEqual(report["to_sync"], 1)
                self.assertIs(report.get("check_complete"), False)
                self.assertEqual(report["last_checked_at"], pending.load()["scopes"]["user"]["checked_at"])
                text = self.share("status", "--user-only")
                self.assertIn("check incomplete", text.lower())
                self.assertIn("1 change to sync", text)
                self.assertNotIn("all in sync", text)
                self.assertEqual(pending.path().read_bytes(), before)
                age(edited)
                self.share("sync", "--user-only")

    def test_a_session_says_what_arrived_and_what_waits(self):
        self.enable()
        self.share("sync")
        self.assertEqual(self.hook("session", {"source": "startup"}, "--label", "claude"), "")  # the first one marks the time
        self.agent(self.lab, "rover", body="Roams.")
        age(self.lab / "agents" / "rover.md")
        self.share("sync")
        out = json.loads(self.hook("session", {"source": "startup"}, "--label", "claude"))
        self.assertIn("brought 1 item from your other CLIs since your last session here: rover", out["systemMessage"])
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertEqual(self.hook("session", {}, "--label", "claude"), "")
        self.agent(self.claude, "dana", body="Edited here.")
        self.write_kiro("dana", prompt="And edited there.")
        age(self.claude / "agents" / "dana.md")
        self.share("sync")
        out = json.loads(self.hook("session", {}, "--label", "claude"))
        self.assertIn("dana differs between", out["hookSpecificOutput"]["additionalContext"])
        self.assertIn("`agt share resolve dana`", out["systemMessage"])
        self.assertEqual(self.hook("session", {}, "--label", "claude-lab"), "")  # shown once, then once a day
        from agents_router import mcp_server

        said = mcp_server.Server(lambda message: None, share_summary=watch.on_mcp_start())._dispatch("initialize", {})["instructions"]
        self.assertIn("dana differs between", said)  # Codex hears it through agt's MCP server

class _SleepInstead:
    """A module's `time` with `sleep` replaced. The shared time module keeps its real sleep, which locks and
    subprocesses wait with."""

    def __init__(self, sleep):
        self.sleep = sleep

    def __getattr__(self, name):
        return getattr(time, name)


def shape(found):
    """What a list of folders is, apart from the objects: each CLI, folder, label and locations."""

    return [(provider.cli, provider.folder, provider.label, provider.installed,
             {kind: [(location.path, location.writable) for location in locations]
              for kind, locations in provider.locations.items()}) for provider in found]


class CheckCostTests(WatchBase):
    """What an unchanged tick reads: the folders it shares, without counting their items."""

    def setUp(self):
        super().setUp()
        self.enable()
        # A plugin's skill, linked into Kiro from agt's mirror: counted as no item, and still an entry of the folder.
        mirror = self.agt_home / "state" / "share" / "plugin-parts" / "tools" / "deck" / "skills" / "fmt"
        mirror.mkdir(parents=True)
        (mirror / "SKILL.md").write_text("---\nname: fmt\ndescription: Formats.\n---\n\nFormat.\n", encoding="utf-8")
        os.symlink(mirror, self.user / ".kiro" / "skills" / "fmt", target_is_directory=True)
        self.assertEqual(exclude.plugin_part(self.user / ".kiro" / "skills" / "fmt"), "deck@tools")
        self.assertTrue(exclude.codex_disabled_skills(self.user / ".codex"))  # and a skill Codex turns off

    def test_the_watchers_check_counts_no_items(self):
        saved = settings.load()
        counted = commands._folders(load_config(), None, False, saved)[1]
        with patch.object(providers, "holds", wraps=providers.holds) as holds, \
                patch.object(exclude, "codex_disabled_skills", wraps=exclude.codex_disabled_skills) as disabled:
            found = watch.included_folders(saved)
        self.assertEqual(shape(found), shape(counted))
        self.assertEqual([provider.label for provider in found], ["claude-lab", "claude", "codex", "kiro"])
        holds.assert_not_called()
        disabled.assert_not_called()

    def test_folders_without_counts_are_the_same_folders(self):
        config = load_config()
        for saved in (settings.load(), None):  # your saved folders, and the suggested ones before any are saved
            rows, counted = commands._folders(config, None, False, saved)
            with patch.object(providers, "holds", wraps=providers.holds) as holds:
                bare_rows, bare = commands._folders(config, None, False, saved, counts=False)
            holds.assert_not_called()
            self.assertEqual(shape(bare), shape(counted))
            self.assertEqual(len(bare), 4)
            facts = lambda found: [(row.suggested, row.reason, row.in_use, row.missing_binary) for row in found]
            self.assertEqual(facts(bare_rows), facts(rows))
            self.assertEqual(shape(row.provider for row in bare_rows), shape(row.provider for row in rows))
            self.assertEqual([row.holds for row in bare_rows], [{}] * len(rows))
            self.assertTrue(all(row.holds for row in rows))  # status and setup still count
        kiro = next(row for row in rows if row.provider.cli == "kiro")
        self.assertEqual(kiro.holds["skills"], 2)  # the plugin's part isn't one of them


class RepoChecks(ProjectFixture, WatchBase):
    def setUp(self):
        super().setUp()
        self.enable()
        self.share("repo", "add", str(self.repo))
        self.copy = self.repo / ".kiro/agents/builder.json"

    def test_session_counts_two_scopes_and_repeats_only_changed_or_due_findings(self):
        for folder, name in ((self.claude, "one"), (self.claude, "two"), (self.repo / ".claude", "three")):
            age(self.agent(folder, name, body="New."))
        payload = {"cwd": str(self.repo)}
        self.assertEqual(json.loads(self.hook("session", payload))["systemMessage"],
                         "agt share: 2 changes to sync in your folders, 1 in this repo. Run `agt share sync`.")
        self.assertEqual(self.hook("session", payload), "")
        age(self.agent(self.claude, "one", body="Different edit."))
        self.assertEqual(json.loads(self.hook("session", payload))["systemMessage"],
                         "agt share: 2 changes to sync in your folders. Run `agt share sync`.")
        data = pending.load()
        for entry in data["shown"].values():
            entry["time"] -= 86401
        pending._save(data)
        self.assertIn("1 in this repo", self.hook("session", payload))
        self.assertEqual(self.spawned(), [])
        self.share("sync", "--user-only")
        data = pending.load()
        data["shown"].clear()
        pending._save(data)
        self.assertIn("1 change to sync in this repo", self.hook("session", payload))

    def test_mcp_reports_repo_only_conflict_in_the_current_checkout(self):
        original = self.agent(self.repo / ".claude", "builder", body="One.", tools="Bash, Read")
        self.copy.write_text(json.dumps({**json.loads(self.copy.read_text()), "prompt": "Two."}))
        age(original, self.copy)
        self.share("status", "--record-check", code=1)
        with patch.object(Path, "cwd", return_value=self.repo / ".claude"):
            said = "\n".join(watch.mcp_lines())
        self.assertIn(f"agt share ({scope.Scope(self.repo).name}): builder differs", said)
        self.assertEqual(said.count("builder differs"), 1)
        with patch.object(Path, "cwd", return_value=self.user):
            self.assertFalse(any("builder differs" in line for line in watch.mcp_lines()))

    def test_mcp_uses_cached_counts_and_badge_prefers_waits(self):
        from agents_router import mcp_server

        age(self.agent(self.claude, "new-agent", body="New."))
        with patch.object(watch, "_scan", side_effect=AssertionError), patch.object(watch, "_child", side_effect=AssertionError):
            self.assertFalse(watch.on_mcp_start())
            self.share("status", "--user-only", "--record-check")
            summary = watch.on_mcp_start()
        self.assertIn("the last check found 1 change to sync in your folders. Offer the user `agt share sync`.", mcp_server._share_summary(summary))
        self.assertEqual(watch.badge(), "share:1")
        self.write_kiro("dana", prompt="a")
        age(self.agent(self.claude, "dana", body="b"))
        self.share("status", "--record-check", "--user-only", code=1)
        self.assertEqual(watch.badge(), "share:1!")

    def test_all_repo_check_retires_removed_worktree_counts_and_attention(self):
        tree = self.repo.with_name("feature")
        self.git("worktree", "add", "-q", str(tree))
        self.share("sync")
        original = self.agent(tree / ".claude", "builder", body="One edit.", tools="Bash, Read")
        other = tree / ".kiro/agents/builder.json"
        other.write_text(json.dumps({**json.loads(other.read_text()), "prompt": "Another edit."}))
        age(original, other)
        self.share("sync")
        self.assertEqual(watch.badge(), "share:1!")
        target = scope.Scope(tree, self.repo)
        with scope.use(target):
            self.assertTrue(attention.load())
        self.git("worktree", "remove", "--force", str(tree))
        self.share("status", "--record-check")
        self.assertNotIn(pending.key(target), pending.load()["scopes"])
        self.assertEqual(watch.badge(), "")

    def test_previews_preserve_missing_repo_registration_and_cached_count(self):
        self.share("status", "--record-check")
        paths = [scope.list_path(), pending.path()]
        before = [path.read_bytes() for path in paths]
        self.repo.rename(self.repo.with_name("unmounted"))
        for args in (("sync", "--dry-run"), ("repo", "list"), ("status",), ("list",), ("badge",)):
            with self.subTest(args=args):
                self.share(*args)
                self.assertEqual([path.read_bytes() for path in paths], before)
        self.share("sync")
        self.assertEqual(scope.listed(), [])

    def test_status_is_read_only_and_record_check_preserves_other_scopes(self):
        path = pending.path()
        before = path.read_bytes()
        age(self.agent(self.claude, "one", body="New."))
        self.assertIn("Run `agt share sync` to write the changes.", self.share("status"))
        self.assertEqual(path.read_bytes(), before)
        data = json.loads(self.share("status", "--record-check", "--json"))
        self.assertEqual((data["to_sync"], data["waits"], data["repos"][0]["to_sync"]), (1, 0, 0))
        self.assertNotIn("watcher", data)
        repo = pending.key(scope.Scope(self.repo))
        before_repo = pending.load()["scopes"][repo]
        self.share("sync", "--user-only")
        self.assertEqual(pending.load()["scopes"][repo], before_repo)
        self.assertEqual(watch.badge(), "")
        self.assertEqual(path, self.agt_home / "cache/share/pending.json")

    def test_later_recorded_check_preserves_session_repo_notice_and_receipt(self):
        age(self.agent(self.claude, "one", body="New."))
        age(self.agent(self.repo / ".claude", "two", body="New."))
        record = pending.record

        def publish_newer_check_first(started, results, **kwargs):
            latest = {**results[scope.USER], "digest": "newer", "to_sync": 3}
            record(started + 1, {scope.USER: latest})
            return record(started, results, **kwargs)

        with patch.object(pending, "record", publish_newer_check_first):
            notice = self.hook("session", {"cwd": str(self.repo)}, "--label", "claude")
        self.assertIn("3 changes to sync in your folders, 1 in this repo", notice)
        self.assertIn("claude", pending.load()["sessions"])
        cached = pending.load()["scopes"]
        self.assertEqual(cached["user"]["digest"], "newer")
        self.assertEqual(cached[pending.key(scope.Scope(self.repo))]["to_sync"], 1)

    def test_a_late_check_cannot_overwrite_an_invalidation(self):
        self.share("status", "--record-check")
        old = pending.load()["scopes"]["user"]
        started = time.time_ns()
        pending.invalidate(scope.USER)
        self.assertIsNone(pending.record(started, {scope.USER: old}))
        self.assertNotIn("user", pending.load()["scopes"])
        self.assertIn(pending.key(scope.Scope(self.repo)), pending.load()["scopes"])
        pending.record(time.time_ns(), {scope.USER: old})
        before = pending.path().read_bytes()
        self.assertIsNone(pending.record(started, {scope.USER: old}, notify=True))
        self.assertEqual(pending.path().read_bytes(), before)

    def test_workers_timeouts_and_busy_scopes_publish_nothing(self):
        self.share("status", "--record-check")
        before = pending.path().read_bytes()
        with patch.dict(os.environ, AGT_DEPTH="1"), patch.object(watch, "_child", side_effect=AssertionError):
            self.assertIsNone(watch.session(None, "{}"))
            watch.on_mcp_start()
        with patch.object(watch, "_child", side_effect=AssertionError), patch.object(watch, "SESSION_BUDGET", 0):
            self.assertIsNone(watch.session(None, "{}"))
        with apply.lock([p.folder for p in watch.included_folders(settings.load())]):
            self.assertIsNone(watch.session(None, "{}"))
        (self.repo / ".git/MERGE_HEAD").write_text("merge")
        self.assertIsNone(watch.session(None, json.dumps({"cwd": str(self.repo)})))
        self.assertEqual(pending.path().read_bytes(), before)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "uses a blocked state read")
    def test_timeout_releases_plan_lock_before_slow_read_finishes(self):
        from test_share_review import blocked_plan

        self.share("status", "--record-check")
        before = pending.path().read_bytes()
        folders = [p.folder for p in watch.included_folders(settings.load())]
        with blocked_plan(self):
            with apply.lock(folders, timeout=0):
                pass
        self.assertEqual(pending.path().read_bytes(), before)
        self.assertFalse((scope.share_root() / "sessions.json").exists())

    def test_deadline_during_receipt_or_staging_publishes_nothing(self):
        age(self.agent(self.claude, "one", body="New."))
        before = pending.path().read_bytes()
        receipt = scope.share_root() / "sessions.json"
        fsutil.write_json(receipt, {"other": {"run": "previous"}})
        previous = receipt.read_bytes()
        scanned = watch._scan(None, watch._Budget(float("inf")))
        for owner, name in [(watch, "_newest_run"), (fsutil, "temp_sibling")]:
            with self.subTest(phase=name):
                clock = Mock(wraps=time)
                clock.monotonic.return_value = 0
                original = getattr(owner, name)

                def expire(*args):
                    value = original(*args)
                    if not args or args[0] == pending.path():
                        clock.monotonic.return_value = 1000
                    return value

                with patch.object(watch, "_child", return_value=scanned), patch.object(watch, "time", clock), \
                        patch.object(owner, name, expire):
                    self.assertIsNone(watch.session("claude", "{}"))
                self.assertEqual(clock.monotonic(), 1000)
                self.assertEqual(receipt.read_bytes(), previous)
                self.assertEqual(pending.path().read_bytes(), before)
        self.assertIn("1 change to sync", watch.session("claude", "{}") or "")
        self.assertIn("other", pending.load()["sessions"])

    def test_merge_during_lock_wait_or_planning_stops_writes(self):
        target = scope.Scope(self.repo)
        args = argparse.Namespace(json=False, dry_run=False)
        marker = self.repo / ".git/MERGE_HEAD"
        real_lock, real_plan = apply.lock, commands._plan
        for phase in ("lock", "plan"):
            with self.subTest(phase=phase):
                marker.unlink(missing_ok=True)
                barrier = threading.Event()
                proceed = threading.Event()
                result = []

                @contextlib.contextmanager
                def locked(folders, **kwargs):
                    if phase == "lock":
                        barrier.set()
                    with real_lock(folders, **kwargs):
                        yield

                def plan(*args, **kwargs):
                    value = real_plan(*args, **kwargs)
                    if phase == "plan":
                        barrier.set()
                        proceed.wait(10)
                    return value

                with scope.use(target):
                    folders = [p.folder for p in watch.included_folders(settings.load())]
                with patch.object(apply, "lock", locked), patch.object(commands, "_plan", plan), \
                        patch.object(apply, "replay", wraps=apply.replay) as replay, patch.object(apply, "apply", wraps=apply.apply) as write:
                    with real_lock(folders) if phase == "lock" else contextlib.nullcontext():
                        worker = threading.Thread(target=lambda: result.append(commands._sync_scope(args, target, "sync")))
                        worker.start()
                        try:
                            self.assertTrue(barrier.wait(10))
                            marker.write_text("merge")
                        finally:
                            proceed.set()
                    worker.join(10)
                    self.assertFalse(worker.is_alive())
                    self.assertIn("skipped", result[0])
                    if phase == "lock":
                        replay.assert_not_called()
                    write.assert_not_called()
                marker.unlink()

    def fresh_edit(self):
        """An edit agt waits out ("saved less than 3 s ago"), and the wait itself: when agt sleeps, the edit
        settles and a merge begins in the repo. Returns the waits agt made."""

        edited = self.agent(self.repo / ".claude", "builder", body="Edited.", tools="Bash, Read")
        set_times(edited, time.time() + 3600)  # fresh however slow this machine is
        waits = []

        def wait(seconds):
            waits.append(seconds)
            age(edited)
            (self.repo / ".git" / "MERGE_HEAD").write_text("0" * 40 + "\n", encoding="utf-8")

        return waits, wait

    @contextlib.contextmanager
    def interrupted_rm(self):
        with scope.use(scope.Scope(self.repo)):
            path = self.repo / ".kiro/agents/removed.json"
            fsutil.append_synced(apply.journal_path(), json.dumps(
                {"run": "r1", "step": "write", "action": "remove", "op": "rm", "key": "agents/removed",
                 "kind": "agents", "path": str(path), "new": None, "labels": ["kiro"]}))
        yield
        with scope.use(scope.Scope(self.repo)):
            self.assertFalse(apply.journal_path().exists())
            notices = [entry["message"] for entry in lines(attention.events_path())
                       if (entry["kind"], entry["item"]) == ("replayed", "journal")]
            self.assertIn(f"an interrupted `agt share rm` moved {path} to the backups; "
                          "`agt share rm removed` finishes it", notices)

    def test_a_merge_that_begins_during_the_fresh_file_wait_stops_a_repos_sync(self):
        waits, wait = self.fresh_edit()
        target = scope.Scope(self.repo)
        with self.interrupted_rm(), patch.object(commands, "time", _SleepInstead(wait)):
            entry = commands._sync_scope(argparse.Namespace(json=False, dry_run=False), target, "agt share sync")
        self.assertEqual(len(waits), 1)
        self.assertEqual(entry, {"scope": target,
                                 "skipped": "git is in the middle of a merge there, so run `agt share sync` after git finishes"})
        self.assertEqual(json.loads(self.copy.read_text())["prompt"], "Builds the app.")


@unittest.skipIf(os.name == "nt", "the launcher is a /bin/sh script")
class LauncherTests(WatchBase):
    def run_launcher(self, *args, stdin=""):
        return subprocess.run(["/bin/sh", str(self.agt_home / "bin" / "agt-run"), *args], input=stdin, capture_output=True,
                              text=True, timeout=60, env={**os.environ, "PATH": "/usr/bin:/bin"})

    def test_it_runs_agt_from_the_recorded_install_with_a_bare_path(self):
        self.enable()
        result = self.run_launcher("share", "badge")
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        result = self.run_launcher("share", "session", "--label", "claude", stdin="{}")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_watchers_bare_environment_sees_the_same_folders(self):
        with patch.dict(os.environ):  # like a Mac with neither set: settings in ~/.agt, agt's home in ~/.agents-router
            os.environ.pop("AGT_HOME")
            os.environ.pop("AGT_CONFIG_DIR")
            self.enable()
            mine = json.loads(self.share("status", "--json"))["folders"]
        bare = {"HOME": str(self.user), "PATH": "/usr/bin:/bin", "TMPDIR": str(self.root / "tmp")}  # what launchd gives
        result = subprocess.run(["/bin/sh", str(self.user / ".agents-router" / "bin" / "agt-run"), "share", "status", "--json"],
                                capture_output=True, text=True, timeout=60, env=bare)
        self.assertEqual(json.loads(result.stdout).get("folders"), mine, result.stdout + result.stderr)

    def test_a_missing_python_says_how_to_reinstall(self):
        self.enable()
        self.break_launcher()
        result = self.run_launcher("share", "session", "--label", "claude", stdin="{}")
        self.assertEqual(result.returncode, 0)
        said = json.loads(result.stdout)
        self.assertIn(f"agt share is stopped: its Python at {sys.executable} is gone", said["systemMessage"])
        self.assertIn("uv tool install --reinstall --managed-python", said["systemMessage"])
        for _ in range(2):
            self.assertEqual(self.run_launcher("share", "watch", "--once").returncode, 0)
        self.assertEqual(len(lines(self.root / "osascript.jsonl")), 0)
        result = self.run_launcher("share", "saved", stdin="{}")
        self.assertEqual((result.returncode, result.stdout), (0, ""))
        self.assertIn("its Python (/gone/python) is gone", triggers.launcher_problem())

    def test_a_hook_runs_before_agt_made_its_state_folder(self):
        self.enable()
        import shutil

        shutil.rmtree(self.agt_home / "state")
        result = self.run_launcher("share", "session", "--label", "claude", stdin="{}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("Traceback", result.stderr)

        state_dir = self.agt_home / "state"
        if state_dir.exists():
            shutil.rmtree(state_dir)
        with patch.object(watch, "SESSION_BUDGET", 60):
            watch.session("claude", "{}")
        self.assertIn("claude", pending.load()["sessions"])

    def test_a_hook_entry_does_nothing_once_the_launcher_is_gone(self):
        self.enable()
        (self.agt_home / "bin" / "agt-run").unlink()
        result = subprocess.run(["/bin/sh", "-c", triggers.hook_command("session", "claude")], capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stdout), (0, ""))


if __name__ == "__main__":
    unittest.main()
