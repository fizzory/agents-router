"""Regressions from the manual sharing release, using only disposable CLI folders."""
import argparse
import contextlib
import errno
import io
import json
import os
import select
import shlex
import subprocess
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import helpers  # isolates the test process before any agt imports
from test_share_items import ItemBase
from test_share_sync import ProjectFixture, age
from agents_router import cli, config_cli, fsutil, mcp_server, settings_write, synclog, tools
from agents_router.share import apply, attention, commands, scope, settings, state, triggers, watch


class ReviewTests(ProjectFixture, ItemBase):
    def inventory(self):
        # The fixture puts agt's state/cache outside the fake user home.
        paths = [self.user, self.agt_home, self.repo]
        return {p: os.readlink(p) if p.is_symlink() else p.read_bytes() if p.is_file() else None
                for root in paths for p in root.rglob("*") if ".git" not in p.parts}

    def test_session_lookup_never_touches_unrelated_listed_roots(self):
        self.enable()
        other = self.repo.with_name("other")
        self.git("init", "-q", str(other))
        scope.add(other)
        # Model a case-sensitive volume with another registered directory that
        # differs only in case, even if this host's temporary volume folds case.
        other_case = self.repo.with_name(self.repo.name.swapcase())
        scope._save([*scope.listed(), {"root": str(other_case), "directory_id": [1, 2]}])

        def guard(operation):
            def check(path, *args, **kwargs):
                if isinstance(path, (str, Path)):
                    self.assertFalse(any(Path(path).is_relative_to(root) for root in (other, other_case)),
                                     f"lookup touched {path}")
                return operation(path, *args, **kwargs)
            return check

        with patch.object(os, "stat", guard(os.stat)), patch.object(os, "lstat", guard(os.lstat)):
            self.assertIsNone(scope.current_checkout(self.repo, worktrees_join=True))

    def test_sync_reports_an_edit_between_apply_and_check(self):
        self.enable()
        apply_plan = apply.apply

        def edit_after_apply(*args, **kwargs):
            result = apply_plan(*args, **kwargs)
            self.agent(self.claude, "fresh-after-sync")
            return result

        with patch.object(apply, "apply", edit_after_apply):
            report = json.loads(self.share("sync", "--user-only", "--json"))
        self.assertIs(report.get("check_complete"), False)
        self.assertIsNone(report["to_sync"])
        self.assertIsNone(report["waits"])

    def test_quiet_sync_continues_with_the_other_scope_when_one_is_busy(self):
        self.enable()
        self.share("repo", "add", str(self.repo))
        for busy in (scope.USER, scope.Scope(self.repo)):
            with self.subTest(busy=busy):
                name = "busy-repo" if busy.project else "busy-user"
                age(self.agent(self.claude, name), self.agent(self.repo / ".claude", name))
                with scope.use(busy):
                    folders = [p.folder for p in watch.included_folders(settings.load())]
                with apply.lock(folders):
                    result = subprocess.run([sys.executable, "-m", "agents_router", "share", "sync", "--quiet"],
                                            env={**os.environ, "TMPDIR": str(self.root / "tmp")},
                                            capture_output=True, text=True, timeout=5)
                    self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
                    self.assertEqual((self.lab / "agents" / (name + ".md")).exists(), busy.project)
                    self.assertEqual((self.repo / ".codex" / "agents" / (name + ".toml")).exists(), not busy.project)

    def test_disabled_startup_invalidates_positive_projection(self):
        self.enable()
        age(self.agent(self.claude, "waiting"))
        path = settings.path()
        enabled = path.read_text()
        for start in (watch.on_mcp_start, lambda: watch.session(None, "{}")):
            with self.subTest(start=start):
                path.write_text(enabled)
                self.share("status", "--user-only", "--record-check")
                self.assertEqual(watch.badge(), "share:1")
                path.write_text(enabled.replace("enabled = true", "enabled = false"))
                self.assertFalse(settings.load().enabled)
                start()
                self.assertNotIn("user", watch.pending.load()["scopes"])

    def test_nonblocking_sync_skips_busy_cache_for_every_scope(self):
        self.enable()
        self.share("repo", "add", str(self.repo))
        cache_lock = watch.pending.path().with_suffix(".lock")
        lock = fsutil.file_lock
        for flag in ("--quiet", "--if-stale"):
            with self.subTest(flag=flag):
                self.share("status", "--record-check")
                self.assertIn("user", watch.pending.load()["scopes"])
                attempts = []

                def bounded_lock(path, timeout=10):
                    if path == cache_lock:
                        attempts.append(timeout)
                        return lock(path, timeout=0)
                    return lock(path, timeout=timeout)

                with lock(cache_lock), patch.object(fsutil, "file_lock", bounded_lock):
                    self.share("sync", flag)
                self.assertGreaterEqual(len(attempts), 3)  # user, worktree membership and repo
                self.assertEqual(set(attempts), {0})
                self.assertNotIn("user", watch.pending.load()["scopes"])
                self.share("status", "--record-check")
                self.assertIn("user", watch.pending.load()["scopes"])

    def test_disabled_startup_rechecks_settings_under_lock(self):
        self.enable()
        age(self.agent(self.claude, "waiting"))
        self.share("status", "--user-only", "--record-check")
        path = settings.path()
        enabled = path.read_text()
        path.write_text(enabled.replace("enabled = true", "enabled = false"))
        lock = settings_write.locked

        @contextlib.contextmanager
        def reenable(**kwargs):
            with lock(**kwargs):
                path.write_text(enabled)
                yield

        with patch.object(settings_write, "locked", reenable):
            self.assertIn("1 change to sync", " ".join(watch.on_mcp_start()))
        self.assertEqual(watch.badge(), "share:1")

    def test_first_session_seeds_legacy_cursors(self):
        self.enable()
        self.agent(self.claude, "dana", body="Edited here.")
        self.write_kiro("dana", prompt="And edited there.")
        age(self.claude / "agents/dana.md")
        self.share("status", "--user-only", "--record-check", code=1)
        waits = watch.pending.load()["scopes"]["user"]["attention"]
        shown = {k: time.time() for entry in waits for k in entry["ids"]}
        self.assertTrue(shown)
        root = scope.share_root()
        old = {"sessions": {"other": {"time": 1}}, "hinted": [str(self.repo)], "shown": shown}
        for name, value in old.items():
            fsutil.write_json(root / (name + ".json"), value)
        reply = watch.session("claude", json.dumps({"cwd": str(self.repo)}))
        self.assertIsNone(reply)
        saved = watch.pending.load()
        self.assertIn("other", saved["sessions"])
        self.assertIn("claude", saved["sessions"])
        self.assertEqual(saved["wait_markers"]["user"], shown)
        self.assertEqual(saved["hinted"], [str(self.repo)])
        for name, value in old.items():
            self.assertEqual(fsutil.read_json(root / (name + ".json")), value)

    def test_share_guide_names_only_installed_session_entries(self):
        guide = (Path(__file__).resolve().parents[1] / "docs/share.md").read_text()
        line = next(line for line in guide.splitlines() if line.startswith("- **Never in the way."))
        self.assertIn("session entries", line)
        self.assertNotIn("save entries", line)

    def test_repo_remove_copies_during_merge(self):
        self.enable()
        self.share("repo", "add", str(self.repo))
        (self.repo / ".git/MERGE_HEAD").write_text("0" * 40)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.share("repo", "remove", str(self.repo), "--remove-copies", code=2)
        self.assertIn("middle of a merge", err.getvalue())
        self.assertTrue((self.repo / ".kiro/agents/builder.json").exists())
        self.assertEqual([entry["root"] for entry in scope.listed()], [str(self.repo)])

    def test_turn_off_rechecks_git_under_the_project_lock(self):
        self.enable()
        self.share("repo", "add", str(self.repo))
        lock = apply.lock
        in_project_lock = False

        @contextlib.contextmanager
        def locked(*args, **kwargs):
            nonlocal in_project_lock
            with lock(*args, **kwargs):
                in_project_lock = scope.current().root == self.repo
                try:
                    yield
                finally:
                    in_project_lock = False

        for command in (("repo", "remove", str(self.repo)), ("cli", "remove", "kiro"), ("kinds", "remove", "agents")):
            for phase, why in (("replay", scope.UNVERIFIED), ("apply", "merge")):
                def busy(root):
                    if in_project_lock and (phase == "replay" or replay.called):
                        return why
                    return None

                with (
                    self.subTest(command=command, phase=phase),
                    patch.object(apply, "lock", locked),
                    patch.object(apply, "replay", wraps=apply.replay) as replay,
                    patch.object(apply, "apply", wraps=apply.apply) as write,
                    patch.object(scope, "busy", busy),
                    contextlib.redirect_stderr(io.StringIO()) as err,
                ):
                    self.share(*command, "--remove-copies", code=2)
                    self.assertIn(why, err.getvalue())
                    self.assertEqual(replay.called, phase == "apply")
                    write.assert_not_called()
                    self.assertTrue((self.repo / ".kiro/agents/builder.json").exists())
                    self.assertEqual([entry["root"] for entry in scope.listed()], [str(self.repo)])

    def test_cache_failure_preserves_written_ownership(self):
        self.enable()
        for failure in ("lock", "cache"):
            with self.subTest(failure=failure):
                name = f"cache-failure-{failure}"
                age(self.agent(self.claude, name))
                self.share("status", "--record-check")
                self.assertEqual(watch.badge(), "share:1")
                lock, write = fsutil.file_lock, fsutil.write_private

                def cache_lock(path, *args, **kwargs):
                    if failure == "lock" and path.name == "pending.lock":
                        raise TimeoutError("pending cache unavailable")
                    return lock(path, *args, **kwargs)

                def cache_write(path, *args, **kwargs):
                    if failure == "cache" and path == watch.pending.path():
                        raise PermissionError("read-only cache")
                    return write(path, *args, **kwargs)

                with patch.object(fsutil, "file_lock", cache_lock), patch.object(fsutil, "write_private", cache_write):
                    code, _ = self.run_share("sync")
                self.assertEqual(code, 0)
                self.assertIn("kiro", state.load().items.get(f"agents/{name}", {}).get("made", []))
                self.assertTrue((self.user / ".kiro/agents" / (name + ".json")).is_file())
                self.assertFalse(watch.badge())
                self.assertNotIn("user", watch.pending.load().get("scopes", {}))

    def test_zero_identity_matches_only_the_same_checkout(self):
        scope.add(self.repo)
        unrelated = self.root / "unrelated"
        unrelated.mkdir()
        real_stat = os.stat
        for device, inode in ((1, 0), (0, 1)):
            def fake_stat(path, *args, **kwargs):
                info = real_stat(path, *args, **kwargs)
                if path in (self.repo, unrelated, str(self.repo), str(unrelated)):
                    return SimpleNamespace(st_mode=info.st_mode, st_ino=inode, st_dev=device)
                return info
            with self.subTest(device=device, inode=inode), patch.object(os, "stat", fake_stat):
                self.assertIsNone(scope.scope_of(unrelated))
                self.assertEqual(scope.scope_of(self.repo), scope.Scope(self.repo))

    def test_worker_config_refuses_share_writes_before_backup(self):
        self.enable()
        key = "share.codex_session"
        with contextlib.chdir(self.user), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["config", "set", key, "false", "--user"]), 0)
            entry = next(e["id"] for e in synclog.entries() if e.get("key") == key)
            before = self.inventory()
            with patch.dict(os.environ, AGT_JOB_ID="test"), patch.object(config_cli, "_backup", wraps=config_cli._backup) as backup:
                for args in (["revert", entry], ["set", key, "true", "--user"], ["unset", key, "--user"]):
                    with self.subTest(action=args[0]):
                        self.assertEqual(cli.main(["config", *args, "--json"]), 2)
                backup.assert_not_called()
            self.assertEqual(self.inventory(), before)

    def test_migration_preserves_both_hard_links(self):
        self.enable()
        path = self.claude / "settings.json"
        fsutil.write_json(path, {"theme": "dark", "hooks": {"PostToolUse": [triggers._entry("Write", triggers.hook_command("saved"))]}})
        other = self.root / "managed-settings.json"
        os.link(path, other)
        fsutil.write_json(triggers.record_path(), {"files": []})
        original = path.read_bytes()
        message = f"agt skips {path} because it has multiple hard links. Edit agt's hook entries by hand."
        self.assertIn(f"  {message}", cli._share_doctor(False))
        self.assertIn(f"  claude: {message}", cli._share_doctor(True))
        self.assertTrue(path.samefile(other))
        self.assertEqual(other.read_bytes(), original)
        self.assertNotIn("version", fsutil.read_json(triggers.record_path()))

    def test_unpublished_session_repeats_its_notice(self):
        self.enable()
        age(self.agent(self.claude, "new-notice"))
        before = watch.pending.path().read_bytes()
        replace = os.replace

        def fail(source, destination):
            if destination == watch.pending.path():
                raise OSError("failed to publish")
            replace(source, destination)

        with patch.object(os, "replace", fail):
            self.assertIsNone(watch.session("claude", "{}"))
        self.assertEqual(watch.pending.path().read_bytes(), before)
        self.assertIn("1 change to sync", watch.session("claude", "{}") or "")
        self.assertIn("claude", watch.pending.load()["sessions"])

    def test_expired_jobs_are_removed_independently_of_sharing(self):
        from agents_router.config import jobs_dir
        self.enable()
        with patch.object(watch, "on_mcp_start", side_effect=OSError):
            for job in ("old-1", "old-2"):
                path = jobs_dir() / job
                fsutil.write_json(path / "status.json", {"state": "done", "updated_at": 1})
                tools.startup()
                self.assertFalse(path.exists())

    def test_manual_sync_is_named_for_edits_and_plugin_updates(self):
        readme = (Path(__file__).resolve().parents[1] / "README.md").read_text()
        passages = (next(line for line in readme.splitlines() if line.startswith("| Plugin parts |")),
                    readme.split("How do I share skills and agents", 1)[1].split("</details>", 1)[0],
                    commands.PARTS_ON)
        for passage in passages:
            with self.subTest(passage=passage):
                self.assertIn("agt share sync", passage)

    def test_worker_repo_add(self):
        self.enable()
        before = self.inventory()
        with patch.dict(os.environ, AGT_DEPTH="1"):
            code, _ = self.run_share("repo", "add", str(self.repo))
        self.assertEqual((code, self.inventory() == before), (2, True))

    def test_kind_removal_preview(self):
        self.enable("--instructions", "block")
        saved = settings.load()
        saved.hooks = saved.mcp = True
        settings.save(saved)
        hook_spec = scope.share_root() / "hooks" / "mine.json"
        fsutil.write_json(hook_spec, {})
        hooked = self.claude / "settings.json"
        installed = fsutil.read_json(hooked, {})
        installed.setdefault("hooks", {})["Stop"] = [triggers._entry("", f"{triggers.launcher_path()} share hook-run mine")]
        fsutil.write_json(hooked, installed)
        for kind in ("hooks", "instructions", "mcp"):
            with self.subTest(kind=kind):
                before = self.inventory()
                preview = json.loads(self.share("kinds", "remove", kind, "--dry-run", "--json"))
                if kind == "hooks":
                    self.assertIn("mine in claude", preview["copies"])
                self.assertTrue(before == self.inventory(), f"{kind} preview changed files")

    def test_explicit_refresh_preserves_reconciled_edits_and_symlinks(self):
        self.enable()
        path = self.claude / "settings.json"
        symlink = self.lab / "settings.json"
        target = self.root / "managed-settings.json"
        retired = {"hooks": {"PostToolUse": [triggers._entry("Write", triggers.hook_command("saved"))]}}
        fsutil.write_json(path, retired)
        fsutil.write_json(target, retired)
        symlink.unlink(missing_ok=True)
        symlink.symlink_to(target)
        saved = settings.load()
        saved.enabled = False
        settings.save(saved)
        fsutil.write_json(triggers.record_path(), {"files": []})
        backup = triggers._backup
        edited = False

        def edit_after_backup(location, text, label):
            nonlocal edited
            result = backup(location, text, label)
            if location == path and not edited:
                edited = True
                fsutil.write_json(path, {**retired, "theme": "dark"})
            return result

        with patch.object(triggers, "_backup", edit_after_backup):
            cli._refresh_share_launcher(False)
        self.assertTrue(symlink.is_symlink())
        self.assertTrue(path.exists())
        self.assertTrue(edited)
        self.assertEqual(fsutil.read_json(path), {"theme": "dark"})
        self.assertEqual(fsutil.read_json(target), {})

    def test_git_failure_skips_replay_and_apply(self):
        self.enable()
        self.share("repo", "add", str(self.repo))
        target = scope.Scope(self.repo)
        for phase in ("replay", "apply"):
            with self.subTest(phase=phase):
                verify = True
                git, lock, plan = scope._git, apply.lock, commands._plan

                def checked(root, *args):
                    if args == ("rev-parse", "--absolute-git-dir") and not verify:
                        return None
                    return git(root, *args)

                @contextlib.contextmanager
                def locked(*args, **kwargs):
                    nonlocal verify
                    with lock(*args, **kwargs):
                        verify = phase != "replay"
                        yield

                def planned(*args, **kwargs):
                    nonlocal verify
                    result = plan(*args, **kwargs)
                    verify = False
                    return result

                with patch.object(scope, "_git", checked), patch.object(apply, "lock", locked), \
                        patch.object(commands, "_plan", planned), patch.object(apply, "apply", wraps=apply.apply) as write, \
                        patch.object(apply, "replay", wraps=apply.replay) as replay:
                    entry = commands._sync_scope(argparse.Namespace(json=False, dry_run=False), target, "sync")
                self.assertIn("couldn't verify", entry.get("skipped", ""))
                self.assertFalse(write.called)
                self.assertEqual(replay.called, phase == "apply")

    def test_repo_refill_leaves_user_frozen(self):
        for folder in (self.lab, self.repo / ".claude"):
            for index in range(5):
                self.skill(folder, f"extra-{index}")
            age(*folder.rglob("*"))
        self.enable()
        self.share("repo", "add", str(self.repo))
        for root in (self.repo, self.user):
            for index in range(4):
                (root / ".kiro/skills" / f"extra-{index}").unlink()
        report = self.share("sync")
        fix = f"cd {shlex.quote(str(self.repo))} && agt share sync --refill kiro"
        self.assertIn(fix, report)
        status = json.loads(self.share("status", "--json", code=1))
        frozen = next(entry for entry in status["repos"][0]["attention"] if entry["kind"] == "frozen")
        self.assertIn(fix, frozen["fix"])
        self.assertIn(fix, self.share("status", code=1))
        with contextlib.chdir(self.repo / ".claude"):
            self.share("sync", "--refill", "kiro")
        self.assertEqual([(root / ".kiro/skills/extra-0").exists() for root in (self.repo, self.user)], [True, False])
        for index in range(4):
            (self.repo / ".kiro/skills" / f"extra-{index}").unlink()
        with contextlib.chdir(self.root):
            self.share("sync", "--allow-deletes", "kiro")
        self.assertNotIn("frozen", [entry["kind"] for entry in attention.load()])
        self.assertIn("kiro", self.record("skills/extra-0")["stopped"])
        with scope.use(scope.Scope(self.repo)):
            self.assertIn("frozen", [entry["kind"] for entry in attention.load()])
        agent = self.repo / ".kiro/agents/builder.json"
        agent.unlink()  # only skills froze
        with contextlib.chdir(self.repo):
            self.share("sync", "--allow-deletes", "kiro")
        with scope.use(scope.Scope(self.repo)):
            self.assertIn("kiro", state.load().items["skills/extra-0"].get("stopped", []))
        self.assertFalse((self.repo / ".kiro/skills/extra-0").exists())
        self.assertTrue(agent.exists())

    def test_item_pick_in_unlisted_worktree(self):
        self.enable()
        self.share("repo", "add", str(self.repo))
        saved = settings.load()
        saved.worktrees = "command"
        settings.save(saved)
        tree = self.repo / "other"
        self.git("worktree", "add", "-q", str(tree))
        for extra in (("--repo", str(tree)), ()):
            with self.subTest(extra=extra), contextlib.chdir(tree / ".claude"), contextlib.redirect_stderr(io.StringIO()):
                self.share("pick", "builder", "--not-in", "kiro", *extra, code=2)
                self.assertFalse((tree / ".agt/settings.toml").exists())
                self.assertFalse((self.repo / ".agt/settings.toml").exists())

    def test_invalid_cache_recovers_through_sync(self):
        self.enable()
        cache = self.agt_home / "cache/share/pending.json"
        for i, damaged in enumerate(({"scopes": []}, {"scopes": {"user": {"to_sync": []}}},
                                     {"invalidated": {"*": "yesterday"}}, {"shown": []}, {"families": []})):
            with self.subTest(damaged=damaged):
                name = f"recovery-{i}"
                age(self.agent(self.claude, name))
                fsutil.write_json(cache, damaged)
                try:
                    code, output = self.run_share("sync")
                except (TypeError, AttributeError, KeyError) as exc:
                    self.fail(f"damaged cache interrupted sync: {exc}")
                self.assertEqual(code, 0, output)
                self.assertIn(f"agents/{name}", state.load().items)
                self.assertTrue((self.user / ".kiro/agents" / (name + ".json")).is_file())

    def test_busy_mcp_uses_cached_count(self):
        self.enable()
        age(self.agent(self.claude, "last-checked"))
        self.share("status", "--user-only", "--record-check")
        folders = [p.folder for p in watch.included_folders(settings.load())]
        with apply.lock(folders):
            summary = watch.on_mcp_start()
        self.assertIn("1 change to sync in your folders", " ".join(summary))

    def test_popover_can_read_large_inventory(self):
        from agents_router.share import attention
        self.enable()
        pending = watch.pending
        user = {"to_sync": 1, "waits": 0, "digest": "user", "attention": []}
        waits = attention.grouped([attention._entry("new", f"skills/{i}", "choice", "a"*1024, ["agt share pick x"])
                                   for i in range(512)])
        records = {scope.Scope(self.root / f"repo-{i}"): {**user, "waits": len(waits), "attention": waits} for i in range(10)}
        pending.record(time.time_ns(), {scope.USER: user, **records})
        self.assertGreater(pending.path().stat().st_size, 4 * 1024**2)
        with pending.path().open("rb") as stream:
            header = stream.readline(256)
        self.assertTrue(header.endswith(b",\n"))
        counts = json.loads(header[:-2] + b"}")["user"]
        self.assertEqual((counts["to_sync"], counts["waits"]), (1, 0))
        self.assertEqual(watch.badge(), "share:1")

    def test_initialize_consumes_startup_summary(self):
        self.enable()
        age(self.agent(self.claude, "new"))
        from agents_router import tools
        self.share("status", "--user-only", "--record-check")
        summary = tools.startup()
        with patch.object(settings, "load", wraps=settings.load) as load:
            server = mcp_server.Server(lambda _: None, share_summary=summary)
            reply = server._dispatch("initialize", {})
        self.assertFalse(load.called, "initialize reopened share settings after startup")
        self.assertIn("1 change to sync", reply["instructions"])

@contextlib.contextmanager
def blocked_plan(case):
    """Keep the caller alive after startup and observe the scan closing a FIFO it already opened."""
    path = state.path()
    path.unlink()
    os.mkfifo(path)
    script = ("from agents_router.share import watch; watch.SESSION_BUDGET = 1.5; "
              "watch.session('test', '{}'); print('returned', flush=True); input()")
    with subprocess.Popen([sys.executable, "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          env={**os.environ, "TMPDIR": str(case.root / "tmp")}) as p:
        until = time.monotonic() + 10
        writer = None
        try:
            while not select.select([p.stdout], [], [], 0)[0] and time.monotonic() < until:
                try:
                    writer = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
                    break
                except OSError as exc:
                    if exc.errno != errno.ENXIO:
                        raise
                    time.sleep(.01)
            case.assertIsNotNone(writer, "planner did not reach the state file")
            case.assertTrue(select.select([p.stdout], [], [], 8)[0], "startup remained blocked")
            case.assertEqual(p.stdout.readline(), b"returned\n")
            with case.assertRaises(BrokenPipeError):
                os.write(writer, b"reader still alive")
            yield
        finally:
            if writer is not None:
                os.close(writer)
            p.kill()
