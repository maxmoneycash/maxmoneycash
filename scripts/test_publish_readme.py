"""Exercise the Actions publisher against a shallow, local-only Git remote."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class PublishReadmeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.remote = self.root / "remote.git"
        self.seed = self.root / "seed"
        self.runner = self.root / "runner"
        self.env = {
            **os.environ, "GIT_ALLOW_PROTOCOL": "file", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "Render test",
            "GIT_AUTHOR_EMAIL": "render@example.invalid", "GIT_COMMITTER_NAME": "Render test",
            "GIT_COMMITTER_EMAIL": "render@example.invalid",
            "GITHUB_REF": "refs/heads/main", "GITHUB_REPOSITORY": "owner/repo",
            "README_CACHE_VER": "123",
        }
        self.git(self.root, "init", "--bare", "-b", "main", str(self.remote))
        self.git(self.root, "init", "-b", "main", str(self.seed))
        for sub in ["assets", "scripts", "data"]:
            (self.seed / sub).mkdir()
        for name in ["cachebust_readme.py", "publish_readme.sh"]:
            shutil.copyfile(Path(__file__).with_name(name), self.seed / "scripts" / name)
        (self.seed / "README.md").write_text('<img src="./assets/tokens-row.svg?v=1"/>')
        for card in ("tokens-row.svg", "tokens-stack.svg", "neofetch.svg", "wrapped.svg", "wrapped.png"):
            (self.seed / "assets" / card).write_text("old render")
        (self.seed / "data/tokens.json").write_text("{}")
        self.git(self.seed, "add", "--", "README.md", "assets", "scripts", "data")
        self.git(self.seed, "commit", "-m", "seed")
        self.git(self.seed, "push", str(self.remote), "main")
        self.git(self.remote, "config", "core.logAllRefUpdates", "true")
        self.git(self.root, "clone", "--depth=1", self.remote.as_uri(), str(self.runner))
        self.env["GITHUB_SHA"] = self.git(self.runner, "rev-parse", "HEAD")
        (self.runner / "assets/tokens-row.svg").write_text("new render")

    def git(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, env=self.env, text=True,
                              capture_output=True, check=True).stdout.strip()

    def publish(self):
        return subprocess.run(["bash", "scripts/publish_readme.sh"], cwd=self.runner,
                              env=self.env, text=True, capture_output=True, timeout=35)

    def test_readme_names_a_reachable_asset_commit_in_one_push(self):
        result = self.publish()
        self.assertEqual(result.returncode, 0, result.stderr)
        rev = self.git(self.remote, "rev-parse", "main^")
        self.assertEqual(self.git(self.remote, "rev-parse", "main^^"), self.env["GITHUB_SHA"])
        self.assertEqual(self.git(self.remote, "show", f"{rev}:assets/tokens-row.svg"), "new render")
        self.assertEqual(self.git(self.remote, "show", "main:README.md"),
                         f'<img src="https://raw.githubusercontent.com/owner/repo/{rev}/assets/tokens-row.svg?v=123"/>')
        self.assertEqual(self.git(self.remote, "reflog", "show", "--format=%H", "main"),
                         self.git(self.remote, "rev-parse", "main"))

    def test_unchanged_assets_reuse_checkout_id(self):
        (self.runner / "assets/tokens-row.svg").write_text("old render")
        result = self.publish()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git(self.remote, "rev-parse", "main^"), self.env["GITHUB_SHA"])
        self.assertIn(self.env["GITHUB_SHA"], self.git(self.remote, "show", "main:README.md"))

    def advance_remote(self, filename, value):
        (self.seed / filename).write_text(value)
        self.git(self.seed, "commit", "-am", "newer work")
        self.git(self.seed, "push", str(self.remote), "main")
        return self.git(self.seed, "rev-parse", "HEAD")

    def test_new_scan_wins_over_an_older_in_flight_render(self):
        latest = self.advance_remote("data/tokens.json", '{"new": true}')
        result = self.publish()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("newer run", result.stdout)
        self.assertEqual(self.git(self.remote, "rev-parse", "main"), latest)
        self.assertEqual(self.git(self.remote, "show", "main:data/tokens.json"), '{"new": true}')

    def test_concurrent_readme_edit_is_preserved_and_reported(self):
        latest = self.advance_remote("README.md", "user edit")
        result = self.publish()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.git(self.remote, "rev-parse", "main"), latest)
        self.assertEqual(self.git(self.remote, "show", "main:README.md"), "user edit")

    def test_push_rejections_cannot_report_success(self):
        hook = self.remote / "hooks/pre-receive"
        hook.write_text("#!/bin/sh\necho attempt >> attempts\nexit 1\n")
        hook.chmod(0o755)
        sleep = self.root / "sleep"
        sleep.write_text("#!/bin/sh\nexit 0\n")
        sleep.chmod(0o755)
        self.env["PATH"] = f"{self.root}:{self.env['PATH']}"
        result = self.publish()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.remote / "attempts").read_text().splitlines(), ["attempt"] * 5)
        self.assertEqual(self.git(self.remote, "rev-parse", "main"), self.env["GITHUB_SHA"])

    def test_non_main_checkout_cannot_publish(self):
        self.env["GITHUB_REF"] = "refs/heads/feature"
        result = self.publish()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.git(self.remote, "rev-parse", "main"), self.env["GITHUB_SHA"])

    def test_missing_or_empty_asset_cannot_break_downloads(self):
        path = self.runner / "assets/wrapped.png"
        path.unlink()
        for missing in (True, False):
            with self.subTest(missing=missing):
                if not missing:
                    path.touch()
                result = self.publish()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("assets/wrapped.png", result.stderr)
                self.assertEqual(self.git(self.remote, "rev-parse", "main"), self.env["GITHUB_SHA"])


if __name__ == "__main__":
    unittest.main()
