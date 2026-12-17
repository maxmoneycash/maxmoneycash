import datetime
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest


SCRIPTS = pathlib.Path(__file__).resolve().parent
ARTIFACTS = ["tokens.json", "cursor-cache.json", "grok-cache.json", "hermes-cache.json"]


class PublisherGitStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.repo = self.root / "collector"
        self.remote = self.root / "origin.git"
        subprocess.run(["git", "init", "--bare", "-q", str(self.remote)], check=True)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.git("symbolic-ref", "HEAD", "refs/heads/main")
        self.git("config", "user.name", "Publisher test")
        self.git("config", "user.email", "publisher@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "core.hooksPath", str(self.root / "no-hooks"))
        (self.repo / "scripts").mkdir()
        for name in ["collect_tokens.sh", "publish_tokens.sh", "publication_checkpoint.py"]:
            shutil.copyfile(SCRIPTS / name, self.repo / "scripts" / name)
        (self.repo / "data").mkdir()
        for name in ARTIFACTS:
            (self.repo / "data" / name).write_text("{}\n")
        self.write_total(1_000_000_000)
        (self.repo / "README.md").write_text("original user content\n")
        self.git("add", "data", "scripts", "README.md")
        self.git("commit", "-q", "-m", "published fixture")
        self.git("remote", "add", "origin", str(self.remote))
        self.git("push", "-q", "-u", "origin", "main")
        self.bin = self.root / "bin"
        self.bin.mkdir()
        sleep = self.bin / "sleep"
        sleep.write_text("#!/bin/sh\nexit 0\n")
        sleep.chmod(0o755)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def write_total(self, total):
        value = {"totals": {"totalTokens": total},
                 "generated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        (self.repo / "data/tokens.json").write_text(json.dumps(value))

    def run_publisher(self, *extra):
        return subprocess.run(["bash", str(self.repo / "scripts/publish_tokens.sh"),
                               str(self.repo), "--lock-held", *extra], capture_output=True, text=True,
                              timeout=45, env={**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}"})

    def test_existing_git_operations_and_locks_are_untouched(self):
        before = self.git("rev-parse", "HEAD")
        self.write_total(1_030_000_000)
        for name in ["index.lock", "rebase-merge", "rebase-apply", "MERGE_HEAD", "SQUASH_MSG",
                     "CHERRY_PICK_HEAD", "REVERT_HEAD"]:
            with self.subTest(state=name):
                path = pathlib.Path(self.git("rev-parse", "--git-path", name))
                if not path.is_absolute():
                    path = self.repo / path
                if name.startswith("rebase-"):
                    path.mkdir()
                    sentinel = path / "user-state"
                else:
                    sentinel = path
                sentinel.write_text(before + "\n")
                result = self.run_publisher()
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(f"Git state {name} exists", result.stdout)
                self.assertEqual(sentinel.read_text(), before + "\n")
                self.assertEqual(self.git("rev-parse", "HEAD"), before)
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink()

    def test_unrelated_staged_work_is_neither_committed_nor_unstaged(self):
        (self.repo / "README.md").write_text("user's staged edit\n")
        self.git("add", "README.md")
        index = self.repo / ".git/index"
        before_index = hashlib.sha256(index.read_bytes()).hexdigest()
        before_head = self.git("rev-parse", "HEAD")
        self.write_total(1_030_000_000)
        result = self.run_publisher()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("unrelated staged changes", result.stdout)
        self.assertEqual(hashlib.sha256(index.read_bytes()).hexdigest(), before_index)
        self.assertEqual(self.git("rev-parse", "HEAD"), before_head)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "README.md")
        self.assertEqual((self.repo / "README.md").read_text(), "user's staged edit\n")

    def test_collector_stops_before_scanning_or_overwriting_a_merge(self):
        head = self.git("rev-parse", "HEAD")
        state = self.repo / ".git/MERGE_HEAD"
        state.write_text(head + "\n")
        ledger = self.repo / "data/tokens.json"
        ledger.write_text("user is resolving this file\n")
        scanner = self.bin / "scanner"
        marker = self.root / "scanner-ran"
        scanner.write_text(f'#!/bin/sh\ntouch "{marker}"\nexit 1\n')
        scanner.chmod(0o755)
        lockf = self.bin / "lockf"
        lockf.write_text("#!/bin/sh\nexit 0\n")
        lockf.chmod(0o755)
        result = subprocess.run(["bash", str(self.repo / "scripts/collect_tokens.sh")],
                                capture_output=True, text=True, timeout=20,
                                env={**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}",
                                     "CCUSAGE": str(scanner), "TMPDIR": str(self.root)})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Git state MERGE_HEAD exists", result.stdout)
        self.assertFalse(marker.exists())
        self.assertEqual(ledger.read_text(), "user is resolving this file\n")
        self.assertEqual(state.read_text(), head + "\n")

    def test_stash_conflict_without_merge_head_is_left_untouched(self):
        self.write_total(1_010_000_000)
        self.git("stash", "push", "-q", "-m", "user's ledger work")
        self.write_total(1_020_000_000)
        self.git("add", "data/tokens.json")
        self.git("commit", "-q", "-m", "main changes ledger")
        conflict = subprocess.run(["git", "-C", str(self.repo), "stash", "pop"],
                                  capture_output=True, text=True)
        self.assertEqual(conflict.returncode, 1)
        self.assertFalse((self.repo / ".git/MERGE_HEAD").exists())
        self.assertFalse((self.repo / ".git/SQUASH_MSG").exists())
        self.assertTrue(self.git("ls-files", "--unmerged"))
        before = (self.repo / "data/tokens.json").read_bytes()
        index_before = (self.repo / ".git/index").read_bytes()
        result = self.run_publisher("--check-git-idle")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("unresolved index entries", result.stdout)
        self.assertEqual((self.repo / "data/tokens.json").read_bytes(), before)
        self.assertEqual((self.repo / ".git/index").read_bytes(), index_before)

    def test_resolved_staged_squash_merge_is_left_untouched(self):
        self.git("checkout", "-q", "-b", "other")
        self.write_total(1_010_000_000)
        self.git("add", "data/tokens.json")
        self.git("commit", "-q", "-m", "other changes ledger")
        self.git("checkout", "-q", "main")
        self.write_total(1_020_000_000)
        self.git("add", "data/tokens.json")
        self.git("commit", "-q", "-m", "main changes ledger")
        conflict = subprocess.run(["git", "-C", str(self.repo), "merge", "--squash", "other"],
                                  capture_output=True, text=True)
        self.assertEqual(conflict.returncode, 1)
        self.assertFalse((self.repo / ".git/MERGE_HEAD").exists())
        self.write_total(1_035_000_000)
        self.git("add", "data/tokens.json")
        self.assertFalse(self.git("ls-files", "--unmerged"))
        self.assertTrue((self.repo / ".git/SQUASH_MSG").exists())
        before = (self.repo / "data/tokens.json").read_bytes()
        index_before = (self.repo / ".git/index").read_bytes()
        result = self.run_publisher("--check-git-idle")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Git state SQUASH_MSG exists", result.stdout)
        self.assertEqual((self.repo / "data/tokens.json").read_bytes(), before)
        self.assertEqual((self.repo / ".git/index").read_bytes(), index_before)

    def queue_snapshot(self):
        self.write_total(1_030_000_000)
        self.git("remote", "set-url", "origin", str(self.root / "offline.git"))
        result = self.run_publisher()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.git("remote", "set-url", "origin", str(self.remote))
        self.assertEqual(self.git("rev-parse", "refs/tokenstats/pending-push"), self.git("rev-parse", "HEAD"))
        return self.git("rev-parse", "HEAD:data/tokens.json")

    def upstream_change(self, file, content):
        upstream = self.root / "upstream"
        subprocess.run(["git", "clone", "-q", "--branch", "main", str(self.remote), str(upstream)], check=True)
        (upstream / file).parent.mkdir(parents=True, exist_ok=True)
        (upstream / file).write_text(content)
        subprocess.run(["git", "-C", str(upstream), "add", "--", file], check=True)
        subprocess.run(["git", "-C", str(upstream), "-c", "user.name=Upstream",
                        "-c", "user.email=upstream@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-qm", "upstream change", "--", file], check=True)
        subprocess.run(["git", "-C", str(upstream), "push", "-q", "origin", "main"], check=True)

    def test_failed_push_recovers_once_over_a_new_card_render(self):
        blob = self.queue_snapshot()
        self.git("config", "rebase.updateRefs", "true")
        original = self.git("rev-parse", "HEAD")
        self.git("branch", "user-backup")
        self.upstream_change("README.md", "new cards\n")
        result = self.run_publisher("--retry-queued")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("published queued token stats", result.stdout)
        self.assertEqual(self.git("rev-parse", "origin/main:data/tokens.json"), blob)
        self.assertEqual(self.git("show", "origin/main:README.md"), "new cards")
        self.assertEqual(self.git("rev-parse", "user-backup"), original)
        head = self.git("rev-parse", "HEAD")
        self.assertEqual(self.git("rev-parse", "origin/main"), head)
        self.assertFalse(self.git("for-each-ref", "refs/tokenstats/"))
        self.git("remote", "set-url", "origin", str(self.root / "offline.git"))
        again = self.run_publisher("--retry-queued")
        self.assertEqual((again.returncode, again.stdout, again.stderr), (0, "", ""))
        self.assertEqual(self.git("rev-parse", "HEAD"), head)

    def test_next_collector_can_retry_before_a_timeout_but_only_in_live_mode(self):
        blob = self.queue_snapshot()
        remote = self.git("rev-parse", "origin/main")
        (self.root / "Library" / "Logs").mkdir(parents=True)
        for name, code in (("lockf", 0), ("fixture-turbotokens", 124)):
            program = self.bin / name
            program.write_text(f"#!/bin/sh\nexit {code}\n")
            program.chmod(0o755)
        # Only a local bare remote is available. Stop on the failed scan.
        attempted = self.root / "reconciled"
        (self.repo / "scripts" / "reconcile_server.py").write_text(
            f"from pathlib import Path\nPath({str(attempted)!r}).touch()\n")
        (self.repo / "scripts" / "validate_monthly_scope.py").write_text("raise SystemExit(1)\n")
        for flags in ({"TOKENSTATS_OFFLINE": "1"}, {"TOKENSTATS_NO_GIT": "1"}, {}):
            result = subprocess.run(["bash", str(self.repo / "scripts/collect_tokens.sh")],
                                    capture_output=True, text=True, timeout=45,
                                    env={"PATH": f"{self.bin}:{os.environ['PATH']}",
                                         "HOME": str(self.root), "TMPDIR": str(self.root),
                                         "CCUSAGE": str(self.bin / "fixture-turbotokens"), **flags})
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("monthly timed out", result.stdout, result.stderr)
            if flags.get("TOKENSTATS_OFFLINE"):
                self.assertFalse(attempted.exists())
            if flags:
                self.assertEqual(self.git("rev-parse", "origin/main"), remote)
            else:
                self.assertIn("published queued token stats", result.stdout)
                self.assertEqual(self.git("rev-parse", "origin/main:data/tokens.json"), blob)

    def test_recovery_does_not_rebase_over_an_upstream_ledger(self):
        blob = self.queue_snapshot()
        self.upstream_change("data/tokens.json", "newer upstream data\n")
        self.assertEqual(self.run_publisher("--retry-queued").returncode, 0)
        self.assertEqual(self.git("show", "origin/main:data/tokens.json"), "newer upstream data")
        self.assertEqual(self.git("rev-parse", "HEAD:data/tokens.json"), blob)
        self.assertEqual(self.git("status", "--porcelain"), "")

        self.write_total(1_070_000_000)
        refused = self.run_publisher()
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(self.git("show", "origin/main:data/tokens.json"), "newer upstream data")

    def test_rebase_preserves_untracked_and_ignored_card_paths(self):
        self.queue_snapshot()
        self.upstream_change("assets/extra.txt", "new remote asset")
        local = self.repo / "assets" / "extra.txt"
        local.parent.mkdir()
        local.write_text("user file")
        for ignored in (False, True):
            if ignored:
                (self.repo / ".git/info/exclude").write_text("assets/extra.txt\n")
            for args in (("--retry-queued",), ()):
                before = self.git("rev-parse", "HEAD")
                result = self.run_publisher(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.git("rev-parse", "HEAD"), before)
                self.assertEqual(local.read_text(), "user file")
                self.assertEqual(self.git("show", "origin/main:assets/extra.txt"), "new remote asset")

    def test_offline_publisher_keeps_queue_even_when_new_data_is_ready(self):
        self.queue_snapshot()
        remote = self.git("rev-parse", "origin/main")
        self.write_total(1_070_000_000)
        env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}",
               "HOME": str(self.root), "TMPDIR": str(self.root), "TOKENSTATS_OFFLINE": "1"}
        for args in (("--retry-queued",), ()):
            result = subprocess.run(["bash", str(self.repo / "scripts/publish_tokens.sh"),
                                     str(self.repo), "--lock-held", *args],
                                    capture_output=True, text=True, env=env, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("rev-parse", "origin/main"), remote)
        self.assertTrue(self.git("rev-parse", "refs/tokenstats/pending-push"))


    def test_retry_leaves_edits_and_new_local_commits_alone(self):
        self.queue_snapshot()
        remote = self.git("rev-parse", "origin/main")
        (self.repo / "README.md").write_text("work in progress\n")
        for stage in ("unstaged", "staged", "committed"):
            if stage == "staged":
                self.git("add", "README.md")
            if stage == "committed":
                self.git("commit", "-qm", "work in progress")
            before = self.git("status", "--porcelain")
            result = self.run_publisher("--retry-queued")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.git("status", "--porcelain"), before)
            self.assertEqual(self.git("rev-parse", "origin/main"), remote)

        self.write_total(1_080_000_000)
        self.assertEqual(self.run_publisher().returncode, 0)
        self.assertEqual(self.git("rev-parse", "origin/main"), remote)

    def test_no_retry_of_unrelated_history_even_with_a_collector_subject(self):
        (self.repo / "README.md").write_text("private draft\n")
        self.git("commit", "-qm", "chore: token stats 2026-12-14T07:00Z", "--", "README.md")
        self.queue_snapshot()
        remote = self.git("rev-parse", "origin/main")
        result = self.run_publisher("--retry-queued")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("rev-parse", "origin/main"), remote)

    def test_retry_stays_queued_when_offline_then_recovers(self):
        blob = self.queue_snapshot()
        self.git("remote", "set-url", "origin", str(self.root / "offline.git"))
        missed = self.run_publisher("--retry-queued")
        self.assertEqual(missed.returncode, 0, missed.stderr)
        self.assertIn("still offline", missed.stdout)
        self.git("remote", "set-url", "origin", str(self.remote))
        res = self.run_publisher("--retry-queued")
        self.assertIn("published queued token stats", res.stdout)
        self.assertEqual(self.git("rev-parse", "origin/main:data/tokens.json"), blob)

    def test_uncertain_push_acknowledgment_does_not_replay_an_accepted_commit(self):
        self.queue_snapshot()
        self.git("push", "-q", "origin", "main")
        remote = self.git("rev-parse", "origin/main")
        self.assertEqual(self.run_publisher("--retry-queued").returncode, 0)
        self.assertFalse(self.git("for-each-ref", "refs/tokenstats/"))
        self.assertEqual(self.git("rev-parse", "origin/main"), remote)

    def test_normal_generated_changes_publish(self):
        self.write_total(1_030_000_000)
        result = self.run_publisher()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("pushed token stats", result.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.git("rev-parse", "origin/main"))
        self.assertEqual(self.git("diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"),
                         "data/tokens.json")

    def test_rejected_push_does_not_remove_unrelated_work(self):
        hook = self.remote / "hooks/pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        (self.repo / "README.md").write_text("user's unstaged edit\n")
        self.write_total(1_030_000_000)
        result = self.run_publisher()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("failed to push after 5 attempts", result.stdout)
        self.assertEqual((self.repo / "README.md").read_text(), "user's unstaged edit\n")
        self.assertFalse((self.repo / ".git/rebase-merge").exists())
        self.assertNotEqual(self.git("rev-parse", "HEAD"), self.git("rev-parse", "origin/main"))

    def test_only_collectors_failed_rebase_is_aborted(self):
        upstream = self.root / "upstream"
        subprocess.run(["git", "clone", "-q", "--branch", "main", str(self.remote), str(upstream)], check=True)
        subprocess.run(["git", "-C", str(upstream), "config", "user.name", "Upstream fixture"], check=True)
        subprocess.run(["git", "-C", str(upstream), "config", "user.email", "upstream@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(upstream), "config", "commit.gpgsign", "false"], check=True)
        subprocess.run(["git", "-C", str(upstream), "rm", "-q", "data/cursor-cache.json"], check=True)
        subprocess.run(["git", "-C", str(upstream), "commit", "-q", "-m", "upstream removes cache"], check=True)
        subprocess.run(["git", "-C", str(upstream), "push", "-q", "origin", "main"], check=True)
        (self.repo / "data/cursor-cache.json").write_text('{"fixture": "new data"}\n')
        self.write_total(1_030_000_000)
        result = self.run_publisher()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertFalse((self.repo / ".git/rebase-merge").exists())
        self.assertFalse((self.repo / ".git/rebase-apply").exists())
        self.assertEqual((self.repo / "data/cursor-cache.json").read_text(), '{"fixture": "new data"}\n')
        self.assertEqual(json.loads(self.git("show", "HEAD:data/tokens.json"))["totals"]["totalTokens"],
                         1_030_000_000)


if __name__ == "__main__":
    unittest.main()
