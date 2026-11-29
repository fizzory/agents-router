"""Project scope: a listed repo's own agents and skills, shared between its CLI folders and its worktrees."""

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import time
import unittest
from unittest.mock import patch

import helpers  # isolates the test process from user settings
from test_share_items import ItemBase
from test_share_sync import ProjectFixture, age

from agents_router import cli, fsutil
from agents_router.share import apply, commands, pending, scope, settings, watch


class ProjectTests(ProjectFixture, ItemBase):
    def in_repo(self, *args, code=0, cwd=None):
        before = os.getcwd()
        os.chdir(cwd or self.repo)
        try:
            return self.share(*args, code=code)
        finally:
            os.chdir(before)

    def test_a_listed_repo_shares_its_own_items_between_its_cli_folders(self):
        self.enable()
        user_before = self.folders()
        out = self.share("repo", "add", str(self.repo))
        self.assertIn("app", out)
        kiro = self.repo / ".kiro" / "agents" / "builder.json"
        self.assertEqual(json.loads(kiro.read_text())["prompt"], "Builds the app.")
        self.assertIn('name = "builder"', (self.repo / ".codex" / "agents" / "builder.toml").read_text())
        link = self.repo / ".agents" / "skills" / "release-notes"
        self.assertTrue(link.is_symlink())
        self.assertFalse(os.path.isabs(os.readlink(link)))  # relative, so a worktree's links stay inside it
        self.assertEqual(link.resolve(), (self.repo / ".claude" / "skills" / "release-notes").resolve())
        exclude = (self.repo / ".git" / "info" / "exclude").read_text()
        self.assertIn("/.kiro/agents/builder.json", exclude)
        self.assertEqual(self.git("status", "--porcelain"), "")  # nothing to commit by accident
        self.assertEqual({k: v for k, v in self.folders().items() if not k.startswith(str(self.root / "work"))}, user_before)
        self.assertTrue(list((self.agt_home / "state" / "share" / "projects").glob("app-*/state.json")))
        listed = json.loads(self.share("repo", "list", "--json"))
        self.assertEqual([entry["root"] for entry in listed["repos"]], [os.path.realpath(self.repo)])

    def test_a_repos_wait_in_status_names_the_repo_in_its_commands(self):
        self.enable()
        self.share("repo", "add", str(self.repo))
        self.agent(self.repo / ".claude", "builder", body="Builds it one way.", tools="Bash, Read")
        kiro = self.repo / ".kiro" / "agents" / "builder.json"
        data = json.loads(kiro.read_text())
        data["prompt"] = "Builds it another way."
        kiro.write_text(json.dumps(data, indent=2) + "\n")
        age(self.repo / ".claude" / "agents" / "builder.md", kiro)
        status = self.share("status", code=1)
        self.assertIn("agt share  on, 1 thing waits for you\n", status)
        self.assertRegex(status, r"\n  ! agent builder, in [a-z, -]+ \(repo app\)\n    The copies were edited differently\.\n"
                                 r"    Pick a version +agt share resolve builder --repo \S+/app\n")
        self.share("sync")  # a sync saves the repo's waits
        self.assertEqual(watch.badge(), "share:1!")  # the badge reads them too, without git

    def test_edits_in_a_repo_spread_and_status_names_the_repo(self):
        self.enable()
        self.share("repo", "add", str(self.repo))
        kiro = self.repo / ".kiro" / "agents" / "builder.json"
        data = json.loads(kiro.read_text())
        data["prompt"] = "Builds the app, fast."
        kiro.write_text(json.dumps(data, indent=2) + "\n")
        age(kiro)
        status = self.share("status")
        self.assertIn("agt share  on, 1 change to sync\n", status)  # to claude and codex
        self.assertRegex(status, r"\n  Repos +app  \d+ in sync, 1 to sync\n")
        self.share("sync")
        self.assertIn("Builds the app, fast.", (self.repo / ".claude" / "agents" / "builder.md").read_text())
        self.assertIn("builder.md", self.git("status", "--porcelain"))  # your review is git diff; nothing is staged

    def test_picks_for_a_repos_item_go_in_the_repos_settings(self):
        self.enable()
        self.share("repo", "add", str(self.repo))
        self.in_repo("pick", "builder", "--not-in", "kiro")
        self.assertFalse((self.repo / ".kiro" / "agents" / "builder.json").exists())
        text = (self.repo / ".agt" / "settings.toml").read_text()
        self.assertIn('"agents/builder" = { not_in = ["kiro"] }', text)
        self.assertNotIn("builder", (self.user / ".agt" / "settings.toml").read_text())

    def test_worktrees_join_by_themselves(self):
        self.enable()
        self.share("repo", "add", str(self.repo))
        tree = self.root / "work" / "app-feature"
        self.git("worktree", "add", "-q", str(tree))
        self.share("sync")
        link = tree / ".agents" / "skills" / "release-notes"
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.resolve(), (tree / ".claude" / "skills" / "release-notes").resolve())  # inside the worktree
        self.assertTrue((tree / ".kiro" / "agents" / "builder.json").exists())

    def test_worktrees_wait_for_repo_add_with_worktrees_command(self):
        self.enable()
        self.share("repo", "add", str(self.repo))
        with contextlib.redirect_stdout(io.StringIO()):
            cli.main(["config", "set", "share.worktrees", "command"])
        self.enable()
        self.assertEqual(settings.load().worktrees, "command")  # enable again keeps it
        tree = self.root / "work" / "app-later"
        self.git("worktree", "add", "-q", str(tree))
        self.share("sync")
        self.assertFalse((tree / ".kiro" / "agents" / "builder.json").exists())
        self.in_repo("repo", "add", ".", cwd=tree)
        self.assertTrue((tree / ".kiro" / "agents" / "builder.json").exists())

    def test_a_merge_in_progress_leaves_the_repo_alone(self):
        self.enable()
        self.share("repo", "add", str(self.repo))
        (self.repo / ".git" / "MERGE_HEAD").write_text("0" * 40 + "\n")
        self.agent(self.repo / ".claude", "builder", body="Mid-merge.")
        age(self.repo / ".claude" / "agents" / "builder.md")
        out = self.share("sync")
        self.assertIn("merge", out)
        self.assertNotIn("Mid-merge.", (self.repo / ".kiro" / "agents" / "builder.json").read_text())

    def test_skipped_repo_reports_last_counts_and_reason(self):
        self.enable()
        self.share("repo", "add", str(self.repo))
        age(self.agent(self.repo / ".claude", "waiting"))
        age(self.agent(self.repo / ".claude", "builder", body="First edit."))
        copy = self.repo / ".kiro/agents/builder.json"
        copy.write_text(json.dumps({**json.loads(copy.read_text()), "prompt": "Second edit."}))
        age(copy)
        checked = json.loads(self.share("status", "--record-check", "--json", code=1))
        self.assertEqual((checked["repos"][0]["to_sync"], checked["repos"][0]["waits"]), (1, 1))
        with scope.use(scope.Scope(self.repo)):
            folders = [p.folder for p in watch.included_folders(settings.load())]
        for reason, detail in (("merge", "Left alone while git is in the middle of a merge."), ("sync", "Another run has the folders.")):
            with self.subTest(reason=reason), contextlib.ExitStack() as held:
                if reason == "merge":
                    marker = self.repo / ".git/MERGE_HEAD"
                    marker.write_text("0" * 40)
                    held.callback(marker.unlink)
                else:
                    held.enter_context(apply.lock(folders, timeout=0))
                report = json.loads(self.share("status", "--json"))
                self.assertIs(report["check_complete"], False)
                repo, = report["repos"]
                self.assertIs(repo["check_complete"], False)
                self.assertEqual(repo["busy"], reason)
                self.assertEqual((report["to_sync"], repo["to_sync"]), (1, 1))
                self.assertEqual((report["waits"], repo["waits"]), (1, 1))
                self.assertIsNotNone(repo["last_checked_at"])
                text = self.share("status")
                self.assertIn("check incomplete", text.splitlines()[0])
                row = next(line for line in text.splitlines() if "Repos" in line)
                self.assertTrue(row.endswith(f"app  last completed check: 1 to sync, 1 wait. Check incomplete. {detail}"), row)
        pending.invalidate(scope.Scope(self.repo))
        with patch.object(scope, "busy", return_value=scope.UNVERIFIED):
            unknown = json.loads(self.share("status", "--json"))
            self.assertIs(unknown["check_complete"], False)
            self.assertIsNone(unknown["repos"][0]["to_sync"])
            self.assertIsNone(unknown["repos"][0]["waits"])
            lines = self.share("status").splitlines()
            self.assertEqual(lines[0], "agt share  on, check incomplete. Some counts are unknown")
            row = next(line for line in lines if "Repos" in line)
            self.assertTrue(row.endswith("app  no completed check yet. Check incomplete. Git couldn't verify this checkout. "
                                         "Run `agt share sync` once git can read it."), row)
            age(self.agent(self.claude, "new-agent"))
            age(self.agent(self.claude, "dana", body="One edit."))
            self.write_kiro("dana", prompt="Another edit.")
            self.assertEqual(self.share("status", code=1).splitlines()[0], "agt share  on, check incomplete. Some counts are unknown. "
                                                                          "Last known counts: 1 change to sync, 1 waiting")

    def test_recent_repo_edit_labels_the_last_completed_check_in_status_and_summary(self):
        self.enable()
        self.share("repo", "add", str(self.repo))
        edited = self.agent(self.repo / ".claude", "builder", body="Edited here.")
        age(edited)
        self.share("status", "--record-check")
        helpers.set_times(edited, time.time() + 3600)
        for label in ("last completed check: 1 to sync", "no completed check yet"):
            with self.subTest(label=label):
                row = next(line for line in self.share("status").splitlines() if "Repos" in line)
                self.assertTrue(row.endswith(f"app  {label} (check incomplete after a recent edit)"), row)
                repo, = json.loads(self.share("status", "--json"))["repos"]
                self.assertIn(f", check incomplete after a recent edit ({label}), ", repo["line"])
            pending.invalidate(scope.Scope(self.repo))

    def test_a_cleaned_copy_is_made_again(self):
        self.enable()
        self.share("repo", "add", str(self.repo))
        (self.repo / ".kiro" / "agents" / "builder.json").unlink()
        self.share("sync")
        self.assertTrue((self.repo / ".kiro" / "agents" / "builder.json").exists())

    def test_a_committed_original_gone_on_this_branch_takes_its_copies_away_and_back(self):
        self.agent(self.repo / ".claude", "tester", body="Tests the app.")  # so .claude/agents stays on the branch
        self.git("add", ".")
        self.git("commit", "-qm", "tester")
        self.enable()
        self.share("repo", "add", str(self.repo))
        self.git("checkout", "-q", "-b", "slim")
        self.git("rm", "-q", ".claude/agents/builder.md")
        self.git("commit", "-qm", "no builder here")
        self.share("sync")
        self.assertFalse((self.repo / ".kiro" / "agents" / "builder.json").exists())
        self.git("checkout", "-q", "-")
        age(self.repo / ".claude" / "agents" / "builder.md")
        self.share("sync")
        self.assertTrue((self.repo / ".kiro" / "agents" / "builder.json").exists())

    def test_repo_remove_with_remove_copies(self):
        self.enable()
        self.share("repo", "add", str(self.repo))
        self.share("repo", "remove", str(self.repo), "--remove-copies")
        self.assertFalse((self.repo / ".kiro" / "agents" / "builder.json").exists())
        self.assertTrue((self.repo / ".claude" / "agents" / "builder.md").exists())
        self.assertEqual(scope.listed(), [])

    def repo_files(self):
        return {str(path): os.readlink(path) if path.is_symlink() else ("dir" if path.is_dir() else path.read_bytes())
                for path in sorted(self.repo.rglob("*")) if ".git" not in path.relative_to(self.repo).parts}

    def exclude(self):
        return (self.repo / ".git" / "info" / "exclude").read_text()

    def test_cli_remove_takes_that_cli_out_of_listed_repos_too(self):
        self.enable()
        self.share("repo", "add", str(self.repo))
        kiro = self.repo / ".kiro" / "agents" / "builder.json"
        self.assertTrue(kiro.exists())
        out = self.share("cli", "remove", "kiro", "--remove-copies")
        self.assertIn("app", out)
        self.assertFalse(kiro.exists())
        self.assertFalse(os.path.lexists(self.repo / ".kiro" / "skills" / "release-notes"))
        self.assertNotIn("/.kiro/", self.exclude())
        self.assertTrue((self.repo / ".claude" / "agents" / "builder.md").exists())
        self.assertTrue(list((self.agt_home / "state" / "share" / "projects").rglob("builder.json")))  # backed up
        self.share("sync")
        self.assertFalse(kiro.exists())  # it doesn't come back
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_cli_add_fills_listed_repos_at_once(self):
        self.enable()
        self.share("cli", "remove", "kiro", "--remove-copies")
        self.share("repo", "add", str(self.repo))
        kiro = self.repo / ".kiro" / "agents" / "builder.json"
        self.assertFalse(kiro.exists())
        self.share("cli", "add", "kiro")
        self.assertTrue(kiro.exists())  # not at the next sync: now

    def test_removing_one_of_two_claude_folders_leaves_repos_alone(self):
        self.enable()
        self.share("repo", "add", str(self.repo))
        before = self.repo_files()
        self.share("cli", "remove", "claude-lab", "--remove-copies")
        self.assertEqual(self.repo_files(), before)  # the repo's Claude folder still shares, through ~/.claude

    def test_kinds_remove_takes_the_kind_out_of_listed_repos_too(self):
        self.enable()
        self.share("repo", "add", str(self.repo))
        self.share("kinds", "remove", "skills", "--remove-copies")
        self.assertFalse(os.path.lexists(self.repo / ".kiro" / "skills" / "release-notes"))
        self.assertFalse(os.path.lexists(self.repo / ".agents" / "skills" / "release-notes"))
        self.assertTrue((self.repo / ".claude" / "skills" / "release-notes" / "SKILL.md").exists())  # your original
        self.assertTrue((self.repo / ".kiro" / "agents" / "builder.json").exists())  # agents still share

    def test_one_answer_covers_your_folders_and_the_repos(self):
        self.enable()
        self.share("repo", "add", str(self.repo))
        for name in ("dana", "day-plan"):  # then Codex holds no copy of yours that agt made
            self.share("rm", name)
        out = json.loads(self.share("cli", "remove", "codex", "--json", code=3))
        self.assertEqual(out["error"], "needs_choice")
        self.assertIn(os.path.realpath(self.repo), {entry.get("repo") for entry in out["copies"]})
        builder = self.repo / ".codex" / "agents" / "builder.toml"
        self.assertTrue(builder.exists())
        self.share("cli", "remove", "codex", "--keep-copies")
        self.assertTrue(builder.exists())  # kept as your own file
        self.assertNotIn("/.codex/agents/builder.toml", self.exclude())

    def test_a_repo_in_the_middle_of_a_merge_stops_a_turn_off(self):
        self.enable()
        self.share("repo", "add", str(self.repo))
        (self.repo / ".git" / "MERGE_HEAD").write_text("0" * 40 + "\n")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.share("cli", "remove", "kiro", "--remove-copies", code=2)
        self.assertIn("middle of a merge", err.getvalue())
        self.assertTrue((self.repo / ".kiro" / "agents" / "builder.json").exists())
        self.assertIn("kiro", [folder.label for folder in settings.load().folders])  # nothing changed

    def agents_md(self, text="Use tabs.\n"):
        (self.repo / "AGENTS.md").write_text(text, encoding="utf-8")
        self.git("add", "AGENTS.md")
        self.git("commit", "-qm", "agents md")

    def test_a_repo_with_only_agents_md_gets_a_claude_md_that_imports_it(self):
        self.agents_md()
        self.enable()
        self.share("repo", "add", str(self.repo))
        claude_md = self.repo / "CLAUDE.md"
        self.assertFalse(claude_md.exists())  # instructions don't share yet
        self.share("kinds", "add", "instructions")
        self.assertEqual(claude_md.read_text(encoding="utf-8"), "@AGENTS.md\n")
        self.assertIn("/CLAUDE.md", self.exclude())
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.share("sync")
        self.assertEqual(claude_md.read_text(encoding="utf-8"), "@AGENTS.md\n")
        self.git("rm", "-q", "AGENTS.md")  # a branch without AGENTS.md
        self.git("commit", "-qm", "no agents md")
        self.share("sync")
        self.assertFalse(claude_md.exists())
        self.assertTrue(list((self.agt_home / "state" / "share" / "projects").rglob("CLAUDE.md")))  # backed up
        self.git("checkout", "-q", "HEAD~1")
        self.share("sync")
        self.assertTrue(claude_md.exists())  # and back with it
        out = self.share("kinds", "remove", "instructions")
        self.assertFalse(claude_md.exists())
        self.assertNotIn("/CLAUDE.md", self.exclude())
        self.assertIn("CLAUDE.md", out)

    def test_turning_instructions_off_in_a_worker_writes_nothing(self):
        self.agents_md()
        self.enable("--instructions", "block")
        self.share("repo", "add", str(self.repo))
        with patch.dict(os.environ, {"AGT_DEPTH": "1"}):
            self.share("kinds", "remove", "instructions", code=2)
        self.assertTrue((self.repo / "CLAUDE.md").exists())
        self.assertEqual(settings.load().instructions, "block")

    def test_a_claude_md_of_the_repos_own_is_left_alone(self):
        self.agents_md()
        self.enable("--instructions", "block")
        (self.repo / ".claude" / "CLAUDE.md").write_text("Claude's own.\n", encoding="utf-8")
        self.share("repo", "add", str(self.repo))
        self.assertFalse((self.repo / "CLAUDE.md").exists())
        (self.repo / ".claude" / "CLAUDE.md").unlink()
        (self.repo / "CLAUDE.md").write_text("Mine.\n", encoding="utf-8")
        self.share("sync")
        self.assertEqual((self.repo / "CLAUDE.md").read_text(encoding="utf-8"), "Mine.\n")
        self.assertNotIn("CLAUDE.md", self.exclude())

    def test_an_edited_import_is_yours(self):
        self.agents_md()
        self.enable("--instructions", "block")
        self.share("repo", "add", str(self.repo))
        claude_md = self.repo / "CLAUDE.md"
        claude_md.write_text("@AGENTS.md\n\nAlso: run the linter.\n", encoding="utf-8")
        out = self.share("sync")
        self.assertIn("it's yours now", out)
        self.assertNotIn("/CLAUDE.md", self.exclude())
        self.share("kinds", "remove", "instructions")
        self.assertTrue(claude_md.exists())

    def test_repo_remove_keeps_or_removes_the_import(self):
        self.agents_md()
        self.enable("--instructions", "block")
        self.share("repo", "add", str(self.repo))
        self.share("repo", "remove", str(self.repo), "--keep-copies")
        self.assertTrue((self.repo / "CLAUDE.md").exists())
        self.assertNotIn("/CLAUDE.md", self.exclude())
        (self.repo / "CLAUDE.md").unlink()
        self.share("repo", "add", str(self.repo))
        self.assertTrue((self.repo / "CLAUDE.md").exists())
        self.share("repo", "remove", str(self.repo), "--remove-copies")
        self.assertFalse((self.repo / "CLAUDE.md").exists())

    def test_status_counts_a_repo_import_added_later(self):
        self.enable("--instructions", "block")
        self.share("repo", "add", str(self.repo))
        (self.repo / "AGENTS.md").write_text("Use tabs.\n", encoding="utf-8")
        self.assertEqual(json.loads(self.share("status", "--json"))["repos"][0]["to_sync"], 1)
        self.share("sync")
        self.assertTrue((self.repo / "CLAUDE.md").exists())

    def test_what_agt_refuses_to_list(self):
        self.enable()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.share("repo", "add", str(self.user), code=2)
            plain = self.root / "plain"
            plain.mkdir()
            self.share("repo", "add", str(plain), code=2)
            self.share("repo", "add", str(self.repo / ".claude"), code=2)
        text = err.getvalue()
        self.assertIn("home folder", text)
        self.assertIn("isn't in a git checkout", text)
        self.assertIn("add that instead", text)

    def test_enable_can_list_the_repos_your_clis_know(self):
        (self.claude / ".claude.json").write_text(json.dumps({"projects": {str(self.repo): {}, str(self.root): {}}}))
        proposal = json.loads(self.share("enable", "--projects", "all-with-items", "--dry-run", "--json",
                                         "--resolve", "gamma-apikey=skip"))
        self.assertEqual(proposal["repos"], [os.path.realpath(self.repo)])
        self.enable("--projects", "all-with-items")
        self.assertTrue((self.repo / ".kiro" / "agents" / "builder.json").exists())

    def test_sync_user_only_leaves_a_listed_repo_for_manual_sync(self):
        self.enable()
        self.share("repo", "add", str(self.repo))
        self.agent(self.repo / ".claude", "builder", body="Watched.")
        age(self.repo / ".claude" / "agents" / "builder.md")
        self.share("sync", "--user-only")
        self.assertNotIn("Watched.", (self.repo / ".kiro/agents/builder.json").read_text())
        self.share("sync")
        self.assertIn("Watched.", (self.repo / ".kiro" / "agents" / "builder.json").read_text())

    def test_a_session_in_an_unlisted_repo_with_items_says_so_once(self):
        self.enable()
        payload = json.dumps({"cwd": str(self.repo)})
        first = watch.session("claude", payload)
        self.assertIn("this repo isn't shared: `agt share repo add .`", first)
        second = watch.session("claude", payload)
        self.assertTrue(second is None or "isn't shared" not in second)

    def test_user_scope_settings_never_take_project_folders(self):
        self.enable()
        self.share("repo", "add", str(self.repo))
        self.assertEqual([folder.label for folder in settings.load().folders], ["claude-lab", "claude", "codex", "kiro"])
        self.assertFalse((self.repo / ".claude" / "settings.json").exists())  # no hook entries in a repo


class WorktreeScopeTests(ProjectFixture, ItemBase):
    """`scope.scopes()`: listed roots, the worktrees that join them, and when agt asks git again."""

    def setUp(self):
        super().setUp()
        self.main = str(self.repo)
        self.cache = self.agt_home / "cache" / "share" / "worktrees.json"

    def tree(self, name):
        path = self.root / "work" / name
        self.git("worktree", "add", "-q", str(path))
        return str(path)

    @contextlib.contextmanager
    def asked(self, fail=False):
        """The checkouts agt asks git to list worktrees from while this runs; with `fail`, git answers none of them."""

        roots, real = [], scope._git

        def counted(root, *args, **kwargs):
            if args[:2] != ("worktree", "list"):
                return real(root, *args, **kwargs)
            roots.append(os.path.realpath(root))
            return None if fail else real(root, *args, **kwargs)

        with patch.object(scope, "_git", side_effect=counted):
            yield roots

    def found(self, **kwargs):
        """Each scope as (its root, its main checkout or None)."""

        return [(os.path.realpath(entry.root), entry.main and os.path.realpath(entry.main))
                for entry in scope.scopes(**kwargs)]

    def look(self, asks):
        """The scopes' roots, checking whether git was asked for the main checkout's worktrees."""

        with self.asked() as asked:
            found = self.found()
        self.assertEqual(asked, [self.main] if asks else [])
        return [root for root, _ in found]

    def test_a_repo_and_its_listed_worktrees_are_one_scope_each(self):
        one, two, three = self.tree("app-one"), self.tree("app-two"), self.tree("app-three")
        for root in (one, self.main, two):  # the main checkout is listed after one of its worktrees
            scope.add(Path(root))
        with self.asked() as asked:
            found = self.found()
        # A listed root is its own scope; the worktree nobody listed follows the main checkout.
        self.assertEqual(found, [(one, None), (self.main, None), (three, self.main), (two, None)])
        self.assertEqual(asked, [self.main])  # one call, from the main checkout, covers the family
        with self.asked() as asked:
            self.assertEqual(self.found(worktrees_join=False), [(one, None), (self.main, None), (two, None)])
        self.assertEqual(asked, [])

    def test_two_listed_worktrees_without_their_main_checkout_ask_git_once(self):
        one, two, three = self.tree("app-one"), self.tree("app-two"), self.tree("app-three")
        gitfile = Path(one, ".git")
        gitdir = gitfile.read_text().strip().removeprefix("gitdir: ")
        gitfile.write_text(f"gitdir: {os.path.relpath(gitdir, one)}\n")
        scope.add(Path(two))
        scope.add(Path(one))
        with self.asked() as asked:
            found = self.found()
        self.assertEqual(found, [(two, None), (self.main, two), (three, two), (one, None)])
        self.assertEqual(asked, [two])

    def test_a_foreign_git_dir_cannot_supply_a_listed_checkouts_family(self):
        one, two = self.tree("app-one"), self.tree("app-two")
        foreign = self.repo.with_name("foreign")
        self.git("init", "-q", str(foreign))
        scope.add(self.repo)
        scope.add(Path(one))
        repo_env = {"GIT_DIR": str(foreign / ".git"), "GIT_WORK_TREE": str(foreign), "GIT_COMMON_DIR": str(foreign / ".git"),
                    "GIT_INDEX_FILE": str(foreign / ".git/index"), "GIT_OBJECT_DIRECTORY": str(foreign / ".git/objects"),
                    "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(foreign / ".git/objects"), "GIT_NAMESPACE": "unrelated"}
        with patch.dict(os.environ, repo_env), self.asked() as asked, \
                patch.object(scope.subprocess, "run", wraps=scope.subprocess.run) as run:
            self.assertEqual(self.found(), [(self.main, None), (two, self.main), (one, None)])
        self.assertEqual(asked, [self.main])
        self.assertTrue(repo_env.keys().isdisjoint(run.call_args.kwargs["env"]))
        with self.asked() as asked:
            self.assertEqual(self.found(), [(self.main, None), (two, self.main), (one, None)])
        self.assertEqual(asked, [self.main])

    def test_busy_finds_the_merge_with_a_foreign_git_dir(self):
        foreign = self.repo.with_name("foreign")
        self.git("init", "-q", str(foreign))
        (self.repo / ".git/MERGE_HEAD").write_text("0" * 40 + "\n")
        with patch.dict(os.environ, {"GIT_DIR": str(foreign / ".git")}):
            self.assertEqual(scope.busy(self.repo), "merge")

    def test_a_main_checkout_rejects_a_git_list_that_omits_it(self):
        foreign = self.repo.with_name("foreign")
        self.git("init", "-q", str(foreign))
        scope.add(self.repo)
        with patch.object(scope, "_worktree_paths", return_value=[str(foreign)]):
            self.assertEqual(self.found(), [(self.main, None)])

    def test_a_clone_at_a_stale_worktree_path_expands_its_own_family(self):
        reused = self.tree("reused")
        shutil.rmtree(reused)
        self.git("clone", "-q", self.main, reused)
        linked = str(self.repo.with_name("clone-feature"))
        self.git("worktree", "add", "-q", linked, cwd=reused)
        listed = self.git("worktree", "list", "--porcelain").splitlines()
        self.assertIn(Path(reused), [Path(line.removeprefix("worktree ")) for line in listed if line.startswith("worktree ")])
        scope.add(self.repo)
        scope.add(Path(reused))
        for expected_calls in ([self.main, reused], [self.main, reused]):
            with self.asked() as asked:
                self.assertEqual(self.found(), [(self.main, None), (reused, None), (linked, reused)])
            self.assertEqual(asked, expected_calls)

    def test_unlisted_replacements_at_stale_worktree_paths_do_not_join(self):
        kept = self.tree("kept")
        clone, linked = self.tree("old-main"), self.tree("old-linked")
        scope.add(self.repo)
        for path in (clone, linked):
            shutil.rmtree(path)  # leave both registrations in the listed repo
        self.git("clone", "-q", self.main, clone)
        self.git("worktree", "add", "-q", linked, cwd=clone)
        for asks in (True, True):
            self.assertEqual(self.look(asks), [self.main, kept])

    def test_a_listed_subfolder_missing_its_git_file_does_not_expand_the_parent(self):
        self.tree("parent-feature")
        sub = self.repo / "sub"
        self.git("init", "-q", "--separate-git-dir", str(self.repo.with_name("sub-admin")), str(sub))
        scope.add(sub)
        (sub / ".git").unlink()
        with self.asked() as asked:
            self.assertEqual(self.found(), [(str(sub), None)])
        self.assertEqual(asked, [])

    def test_a_linked_checkout_at_a_stale_worktree_path_expands_its_own_family(self):
        reused = self.tree("reused")
        shutil.rmtree(reused)  # keep the registration in the first repo
        other = self.repo.with_name("other")
        self.git("clone", "-q", self.main, str(other))
        sibling = self.repo.with_name("sibling")
        self.git("worktree", "add", "-q", reused, cwd=other)
        self.git("worktree", "add", "-q", str(sibling), cwd=other)
        scope.add(self.repo)
        scope.add(Path(reused))
        with self.asked() as asked:
            self.assertEqual(self.found(), [(self.main, None), (reused, None), (str(other), reused), (str(sibling), reused)])
        self.assertEqual(asked, [self.main, reused])

    def test_a_checkout_with_a_separate_git_dir_brings_only_real_worktrees(self):
        main, admin, linked = (self.repo.with_name(name) for name in ("separate", "admin", "linked"))
        self.git("init", "-q", "--separate-git-dir", str(admin), str(main))
        self.git("commit", "--allow-empty", "-qm", "first", cwd=main)
        self.git("worktree", "add", "-q", str(linked), cwd=main)
        scope.add(main)
        self.assertEqual(self.found(), [(str(main), None), (str(linked), str(main))])
        self.assertEqual(scope.worktrees(main), [linked])
        self.assertEqual(scope.current_checkout(linked, worktrees_join=True), scope.Scope(linked, main))

    def test_a_symlinked_git_directory_keeps_its_worktrees(self):
        git_entry = self.repo / ".git"
        outside = self.repo.with_name("repo.git")
        git_entry.rename(outside)
        git_entry.symlink_to(outside, target_is_directory=True)
        linked = self.tree("app-feature")
        scope.add(self.repo)
        for calls in ([self.main], [self.main]):
            with self.asked() as asked:
                self.assertEqual(self.found(), [(self.main, None), (linked, self.main)])
            self.assertEqual(asked, calls)

    def test_a_gitdir_nested_under_a_worktree_registration_asks_git(self):
        checkout = Path(self.tree("linked"))
        gitdir = self.repo / ".git/worktrees/linked/modules/sub"
        gitdir.parent.mkdir()
        (checkout / ".git").unlink()  # the main checkout still lists this path
        self.git("init", "-q", "--separate-git-dir", str(gitdir), str(checkout))
        self.git("commit", "--allow-empty", "-qm", "submodule", cwd=checkout)
        sibling = self.repo.with_name("sub-feature")
        self.git("worktree", "add", "-q", str(sibling), cwd=checkout)
        scope.add(self.repo)
        scope.add(checkout)
        with self.asked() as asked:
            found = scope.scopes()
        self.assertEqual(asked, [self.main, str(checkout)])
        self.assertEqual(found, [scope.Scope(self.repo), scope.Scope(checkout), scope.Scope(sibling, checkout)])

    def test_a_temporarily_inaccessible_checkout_stays_listed(self):
        other = self.repo.with_name("other")
        self.git("init", "-q", str(other))
        for root in (self.repo, other):
            scope.add(root)
        listed = scope.listed()
        stat = os.stat

        def deny_repo(path, *args, **kwargs):
            if path in (self.repo, self.main):
                raise PermissionError(self.main)
            return stat(path, *args, **kwargs)

        with patch.object(os, "stat", side_effect=deny_repo):
            self.assertEqual(scope.scopes(), [scope.Scope(other)])
        self.assertEqual(scope.listed(), listed)
        self.assertEqual(scope.scopes(), [scope.Scope(self.repo), scope.Scope(other)])

    def test_listed_symlink_aliases_keep_the_first_spelling(self):
        alias = self.repo.with_name("alias")
        alias.symlink_to(self.repo, target_is_directory=True)
        projects = scope.list_path()
        fsutil.write_json(projects, {"repos": [{"root": str(alias)}, {"root": self.main}]})
        written = fsutil.stat_signature(projects)
        for join in (False, True):
            with self.subTest(worktrees_join=join):
                self.assertEqual(scope.scopes(worktrees_join=join), [scope.Scope(alias)])
                self.assertEqual(fsutil.stat_signature(projects), written)

    def case_alias(self):
        alias = self.repo.with_name(self.repo.name.swapcase())
        try:
            alias_stat = alias.stat()
        except FileNotFoundError:
            self.skipTest("the temporary volume is case-sensitive")
        self.assertTrue(os.path.samestat(alias_stat, self.repo.stat()))
        return alias

    def test_case_aliases_share_one_scope_per_checkout(self):
        alias = self.case_alias()
        tree = Path(self.tree("app-one"))
        scope.add(alias)
        for calls in ([os.path.realpath(alias)], [os.path.realpath(alias)]):
            with self.asked() as asked:
                self.assertEqual(scope.scopes(), [scope.Scope(alias), scope.Scope(tree, alias)])
            self.assertEqual(asked, calls)

        tree_alias = tree.with_name(tree.name.swapcase())
        listed = [alias, self.repo, tree_alias]
        fsutil.write_json(scope.list_path(), {"repos": [{"root": str(path)} for path in listed]})
        expected = [scope.Scope(alias), scope.Scope(tree_alias)]
        if os.path.realpath(alias) != self.main:
            expected.insert(1, scope.Scope(self.repo))
        for join in (False, True):
            with self.asked() as asked:
                self.assertEqual(scope.scopes(worktrees_join=join), expected)
            self.assertEqual(asked, [os.path.realpath(alias)] if join else [])

    def test_two_listed_case_spellings_each_resolve_their_scope(self):
        alias = self.case_alias()
        if os.path.realpath(alias) == self.main:
            self.skipTest("realpath normalizes the case of both spellings")
        tree = Path(self.tree("app-one"))
        scope.add(alias)
        scope.add(self.repo)
        with self.asked() as asked:
            self.assertEqual(scope.scopes(), [scope.Scope(alias), scope.Scope(tree, alias), scope.Scope(self.repo)])
        self.assertEqual(asked, [os.path.realpath(alias)])
        self.assertEqual(scope.scopes(worktrees_join=False), [scope.Scope(alias), scope.Scope(self.repo)])
        for root in (alias, self.repo):
            with self.subTest(root=root):
                self.assertEqual(scope.scope_of(root / ".claude"), scope.Scope(root))

    def test_a_single_listed_case_alias_resolves_from_the_disk_spelling(self):
        alias = self.case_alias()
        scope.add(alias)
        expected = scope.Scope(Path(os.path.realpath(alias)))
        with self.subTest(lookup="session"):
            self.assertEqual(scope.current_checkout(self.repo, worktrees_join=False), expected)
        with self.subTest(lookup="cwd"):
            self.assertEqual(scope.scope_of(self.repo / ".claude"), expected)
        with self.subTest(lookup="--repo"):
            try:
                found = commands._item_scope(argparse.Namespace(repo=str(self.repo)))
            except ValueError as err:
                self.fail(f"The listed checkout was refused: {err}")
            self.assertEqual(found, expected)
        with self.assertRaises(ValueError):
            commands._item_scope(argparse.Namespace(repo=str(self.repo / ".claude")))

    def test_a_nested_worktree_renamed_only_in_case_keeps_its_scope(self):
        tree = self.repo / "FEATURE"
        renamed = self.repo / "feature"
        self.git("worktree", "add", "-q", str(tree))
        if not renamed.is_dir():
            self.skipTest("the temporary volume is case-sensitive")
        scope.add(self.repo)
        scope.add(tree)
        # Git needs an unused destination for each move on a case-insensitive volume.
        interim = self.repo / "temporary"
        self.git("worktree", "move", str(tree), str(interim))
        self.git("worktree", "move", str(interim), str(renamed))
        self.assertEqual(scope.scope_of(renamed / ".claude"), scope.Scope(tree))

    def test_a_listed_worktree_alone_brings_its_main_checkout_and_asks_git_every_time(self):
        one, two = self.tree("app-one"), self.tree("app-two")
        scope.add(Path(one))
        for _ in range(2):
            with self.asked() as asked:
                self.assertEqual(self.found(), [(one, None), (self.main, one), (two, one)])
            self.assertEqual(asked, [one])  # its registry is in the main checkout, so nothing says when it changed
        self.assertFalse(self.cache.exists())


    def test_current_checkout_requires_a_registered_worktree_identity(self):
        linked = Path(self.tree("feature"))
        copied = linked.with_name("copy")
        shutil.copytree(linked, copied)
        scope.add(self.repo)
        self.assertIsNone(scope.current_checkout(copied, worktrees_join=True))
        self.assertEqual(scope.current_checkout(linked, worktrees_join=True), scope.Scope(linked, self.repo))

    def test_current_checkout_expands_only_its_family_and_never_prunes(self):
        linked = Path(self.tree("feature"))
        missing = self.repo.with_name("gone")
        other = self.repo.with_name("other")
        self.git("init", "-q", str(other))
        for root in (missing, other, self.repo):
            scope.add(root)
        with self.asked() as asked:
            self.assertEqual(scope.current_checkout(self.repo, worktrees_join=False), scope.Scope(self.repo))
            self.assertIsNone(scope.current_checkout(linked, worktrees_join=False))
            self.assertEqual(scope.current_checkout(linked, worktrees_join=True), scope.Scope(linked, self.repo))
        self.assertEqual(asked, [str(linked)])
        scope.remove(other)
        self.assertIsNone(scope.current_checkout(other, worktrees_join=True))
        self.assertIn(str(missing), [entry["root"] for entry in scope.listed()])


if __name__ == "__main__":
    unittest.main()
