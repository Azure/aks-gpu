"""Test release decisions and immutable publication without GitHub writes."""

import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "dalec_source_tags", ROOT / ".github/scripts/dalec_source_tags.py"
)
tagger = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tagger)

BEFORE = "1" * 40
AFTER = "2" * 40
REMOTE = "https://github.com/Azure/aks-gpu.git"
CONFIG = '''cuda:
  version: "595.71.05"
cuda_lts:
  version: "580.196.11"
grid:
  version: "580.178.04"
  url: "https://example.test/grid.run"
grid_v20:
  version: "595.91.07"
amd:
  drivers_version: "31.70"
'''


class TagPlanTests(unittest.TestCase):
    """Check the mapping shared with the four Dalec onboarding components."""

    def test_profile_tag_names_preserve_zeroes(self):
        """Each changed profile produces only its own version tag."""
        cases = [
            ("595.71.05", "595.71.06", "cuda/v595.71.06"),
            ("580.196.11", "580.196.12", "cuda-lts/v580.196.12"),
            ("580.178.04", "580.178.05", "grid/v580.178.05"),
            ("595.91.07", "595.91.08", "grid-v20/v595.91.08"),
        ]
        for old, new, tag in cases:
            with self.subTest(tag=tag):
                self.assertEqual(tagger.changed_tags(CONFIG, CONFIG.replace(old, new)), [tag])

    def test_multiple_versions(self):
        """One push can release more than one profile."""
        after = CONFIG.replace("580.196.11", "580.196.12").replace("580.178.04", "580.178.05")
        self.assertEqual(tagger.changed_tags(CONFIG, after), ["cuda-lts/v580.196.12", "grid/v580.178.05"])

    def test_no_version_change(self):
        """Comments, URLs, AMD and unchanged source do not produce tags."""
        for after in (
            CONFIG,
            CONFIG + "# comment\n",
            CONFIG.replace("example.test", "other.test"),
            CONFIG.replace("31.70", "32.00"),
        ):
            with self.subTest(after=after):
                self.assertEqual(tagger.changed_tags(CONFIG, after), [])

    def test_invalid_configs(self):
        """Both revisions must contain valid string versions for all profiles."""
        invalid = [
            "", "[]", "[", CONFIG.replace("cuda_lts:", "missing:"),
            CONFIG.replace('"580.196.11"', '"581.196.11"'),
            CONFIG.replace('"580.196.11"', "580"),
            CONFIG.replace('"580.196.11"', "null"),
            CONFIG.replace('"580.196.11"', '"580.196.11-20261216"'),
            CONFIG.replace('"580.196.11"', '"v580.196.11"'),
            CONFIG.replace('"580.196.11"', '"580.196.11\\n"'),
            CONFIG + 'cuda:\n  version: "595.71.06"\n',
        ]
        for bad in invalid:
            for before, after in ((bad, CONFIG), (CONFIG, bad)):
                with self.subTest(bad=bad):
                    with self.assertRaises((ValueError, YAMLError)):
                        tagger.changed_tags(before, after)


class PushContextTests(unittest.TestCase):
    """Check event and checkout boundaries before publication."""

    def setUp(self):
        """Set a normal push context; no live token is used."""
        self.event = {
            "repository": {"full_name": "Azure/aks-gpu"}, "ref": "refs/heads/main",
            "before": BEFORE, "after": AFTER, "created": False, "deleted": False, "forced": False,
        }
        self.environ = {
            "GITHUB_EVENT_NAME": "push", "GITHUB_REPOSITORY": "Azure/aks-gpu",
            "GITHUB_REF": "refs/heads/main", "GITHUB_SHA": AFTER,
            "GITHUB_EVENT_PATH": "unused-event.json", "GITHUB_TOKEN": "test-token",
        }

    def test_valid_push(self):
        """Return the event's exact commits, not a moving branch tip."""
        self.assertEqual(tagger.push_commits(self.event, self.environ), (BEFORE, AFTER))

    def test_untrusted_context(self):
        """Reject PR events, forks, other branches and mismatched commit IDs."""
        for key, value in (
            ("GITHUB_EVENT_NAME", "pull_request"), ("GITHUB_REPOSITORY", "fork/aks-gpu"),
            ("GITHUB_REF", "refs/heads/feature"), ("GITHUB_SHA", BEFORE),
        ):
            with self.subTest(key=key), self.assertRaises(ValueError):
                tagger.push_commits(self.event, {**self.environ, key: value})
        for changed in (
            {"repository": {"full_name": "fork/aks-gpu"}}, {"ref": "refs/tags/v1"},
            {"created": True}, {"deleted": True}, {"forced": True}, {"forced": None},
        ):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                tagger.push_commits({**self.event, **changed}, self.environ)

    def test_invalid_commit(self):
        """Null, abbreviated, zero, option-like and malformed SHAs fail."""
        for key in ("before", "after"):
            for value in (None, "", "1" * 7, "0" * 40, "z" * 40, "--all", "A" * 40):
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    tagger.push_commits({**self.event, key: value}, self.environ)

    def test_main_uses_committed_configs(self):
        """Read both event SHAs and pass the exact after SHA to the publisher."""
        after_config = CONFIG.replace("580.196.11", "580.196.12")
        outputs = [AFTER + "\n", "", CONFIG, after_config]
        with (
            patch.dict(os.environ, self.environ),
            patch.object(Path, "read_text", return_value=json.dumps(self.event)),
            patch.object(tagger.subprocess, "run", side_effect=[
                subprocess.CompletedProcess([], 0, stdout=value) for value in outputs
            ]) as run,
            patch.object(tagger, "publish_tags") as publish,
        ):
            tagger.main()
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            ["git", "rev-parse", "HEAD"],
            ["git", "merge-base", "--is-ancestor", BEFORE, AFTER],
            ["git", "show", f"{BEFORE}:driver_config.yml"],
            ["git", "show", f"{AFTER}:driver_config.yml"],
        ])
        publish.assert_called_once_with(["cuda-lts/v580.196.12"], AFTER, "test-token")

    def test_wrong_checkout_or_missing_history_never_publishes(self):
        """Stop before writing if checkout or ancestry validation fails."""
        for outputs in (
            [subprocess.CompletedProcess([], 0, stdout=BEFORE)],
            [subprocess.CompletedProcess([], 0, stdout=AFTER), subprocess.CalledProcessError(1, ["git"])],
        ):
            with (
                patch.dict(os.environ, self.environ),
                patch.object(Path, "read_text", return_value=json.dumps(self.event)),
                patch.object(tagger.subprocess, "run", side_effect=outputs),
                patch.object(tagger, "publish_tags") as publish,
                self.assertRaises((ValueError, subprocess.CalledProcessError)),
            ):
                tagger.main()
            publish.assert_not_called()


class PublicationTests(unittest.TestCase):
    """Exercise real Git writes against a private local bare repository only."""

    def setUp(self):
        """Create isolated Git repositories under the workspace tmp directory."""
        temp_root = ROOT / "tmp"
        temp_root.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="tag-test-", dir=temp_root)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "source"
        self.remote = self.root / "remote.git"
        self.repo.mkdir()
        self.real_run = subprocess.run
        self.git("init", "--quiet")
        self.git("init", "--quiet", "--bare", str(self.remote))
        self.git("config", "user.name", "Tag test")
        self.git("config", "user.email", "tag-test@example.test")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "tag.gpgsign", "false")
        self.git("remote", "add", "origin", REMOTE)
        self.git("commit", "--quiet", "--allow-empty", "-m", "before")
        self.before = self.git("rev-parse", "HEAD")
        self.git("commit", "--quiet", "--allow-empty", "-m", "after")
        self.after = self.git("rev-parse", "HEAD")
        self.git("push", "--quiet", str(self.remote), "HEAD:refs/heads/main")
        self.tags = ["cuda/v595.71.06", "cuda-lts/v580.196.12"]
        self.race = None
        self.lose_push_response = False
        self.calls = []
        self.runner = patch.object(tagger.subprocess, "run", side_effect=self.local_run)
        self.runner.start()
        self.addCleanup(self.runner.stop)
        self.output = io.StringIO()
        capture = patch("sys.stdout", self.output)
        capture.start()
        self.addCleanup(capture.stop)

    def git(self, *args):
        """Run a fixture command only inside the isolated source repository."""
        return self.real_run(
            ["git", *args], cwd=self.repo, check=True, capture_output=True, text=True,
        ).stdout.strip()

    def local_run(self, args, **kwargs):
        """Redirect the publisher's GitHub URL to the local test remote."""
        self.calls.append((args, kwargs))
        if args[:2] == ["git", "push"] and self.race:
            for tag in self.tags:
                self.git("push", "--quiet", str(self.remote), f"{self.race}:refs/tags/{tag}")
        result = self.real_run(
            [str(self.remote) if arg == REMOTE else arg for arg in args],
            cwd=self.repo, **kwargs,
        )
        if args[:2] == ["git", "push"] and self.lose_push_response:
            raise subprocess.TimeoutExpired(args, 60)
        return result

    def test_atomic_publication_and_rerun(self):
        """Create both tags, then rerun without another write."""
        tagger.publish_tags(self.tags, self.after, "test-token")
        tagger.publish_tags(self.tags, self.after, "test-token")
        pushes = [args for args, _ in self.calls if args[:2] == ["git", "push"]]
        self.assertEqual(pushes, [[
            "git", "push", "--atomic", REMOTE,
            *(f"{self.after}:refs/tags/{tag}" for tag in self.tags),
        ]])
        for tag in self.tags:
            self.assertEqual(self.git("--git-dir", str(self.remote), "rev-parse", f"refs/tags/{tag}"), self.after)
        self.assertNotIn("test-token", str([args for args, _ in self.calls]))
        self.assertNotIn("test-token", self.output.getvalue())
        for args, kwargs in self.calls:
            if args[1] in ("push", "ls-remote"):
                self.assertEqual(kwargs["env"]["GIT_CONFIG_KEY_0"], "http.https://github.com/.extraheader")

    def test_annotated_tag_at_same_commit(self):
        """An existing annotated tag is not replaced with a lightweight tag."""
        tag = self.tags[0]
        self.git("tag", "-a", tag, self.after, "-m", "existing")
        self.git("push", "--quiet", str(self.remote), f"refs/tags/{tag}")
        tagger.publish_tags([tag], self.after, "test-token")
        self.assertFalse(any(args[:2] == ["git", "push"] for args, _ in self.calls))

    def test_conflict_stops_all_publication(self):
        """Check all refs before creating any missing tag."""
        self.git("push", "--quiet", str(self.remote), f"{self.before}:refs/tags/{self.tags[1]}")
        with self.assertRaisesRegex(ValueError, "refusing to move"):
            tagger.publish_tags(self.tags, self.after, "test-token")
        self.assertFalse(any(args[:2] == ["git", "push"] for args, _ in self.calls))

    def test_annotated_tag_conflict(self):
        """Peel annotated tags before comparing their source commits."""
        tag = self.tags[1]
        self.git("tag", "-a", tag, self.before, "-m", "existing")
        self.git("push", "--quiet", str(self.remote), f"refs/tags/{tag}")
        with self.assertRaisesRegex(ValueError, "refusing to move"):
            tagger.publish_tags(self.tags, self.after, "test-token")
        self.assertFalse(any(args[:2] == ["git", "push"] for args, _ in self.calls))

    def test_atomic_remote_rejection_creates_no_tags(self):
        """A per-ref server rejection must not leave a partial release."""
        hook = self.remote / "hooks/update"
        hook.write_text('#!/bin/sh\ncase "$1" in refs/tags/cuda-lts/*) exit 1 ;; esac\n')
        hook.chmod(0o755)
        with self.assertRaisesRegex(RuntimeError, "publication incomplete"):
            tagger.publish_tags(self.tags, self.after, "test-token")
        self.assertEqual(self.git("ls-remote", "--tags", str(self.remote)), "")

    def test_race_at_same_commit_is_success(self):
        """Another publisher creating identical refs is an idempotent success."""
        self.race = self.after
        tagger.publish_tags(self.tags, self.after, "test-token")

    def test_lost_success_response(self):
        """Verify remote refs after a timeout instead of repeating the write."""
        self.lose_push_response = True
        tagger.publish_tags(self.tags, self.after, "test-token")
        self.assertEqual(sum(args[:2] == ["git", "push"] for args, _ in self.calls), 1)

    def test_read_failure_never_publishes(self):
        """Do not interpret a remote lookup failure as an absent tag."""
        with patch.object(tagger.subprocess, "run", side_effect=[
            subprocess.CompletedProcess([], 0, stdout=REMOTE),
            subprocess.CalledProcessError(128, ["git", "ls-remote"]),
        ]) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                tagger.publish_tags(self.tags, self.after, "test-token")
        self.assertFalse(any(call.args[0][:2] == ["git", "push"] for call in run.call_args_list))

    def test_race_at_other_commit_is_failure(self):
        """A race never permits moving a tag to a different commit."""
        self.race = self.before
        with self.assertRaisesRegex(ValueError, "refusing to move"):
            tagger.publish_tags(self.tags, self.after, "test-token")

    def test_empty_plan_needs_no_token_or_git(self):
        """Code-only changes are a no-op even without write credentials."""
        tagger.publish_tags([], self.after, None)
        self.assertEqual(self.calls, [])

    def test_missing_token_or_wrong_remote(self):
        """Do not send credentials to a different repository or extra push URL."""
        with self.assertRaisesRegex(ValueError, "GITHUB_TOKEN"):
            tagger.publish_tags(self.tags, self.after, None)
        for remote in ("https://github.com/other/repo.git", "git@github.com:Azure/aks-gpu.git"):
            self.git("remote", "set-url", "origin", remote)
            with self.assertRaisesRegex(ValueError, "HTTPS remote"):
                tagger.publish_tags(self.tags, self.after, "test-token")
        self.git("remote", "set-url", "origin", REMOTE)
        self.git("remote", "set-url", "--add", "--push", "origin", REMOTE)
        self.git("remote", "set-url", "--add", "--push", "origin", "https://github.com/other/repo.git")
        with self.assertRaisesRegex(ValueError, "HTTPS remote"):
            tagger.publish_tags(self.tags, self.after, "test-token")


class WorkflowTests(unittest.TestCase):
    """Keep the publisher on main pushes with a read-only PR test job."""

    def test_triggers_permissions_and_exact_checkout(self):
        """PRs cannot publish, and newer pushes cannot cancel earlier releases."""
        workflow = YAML(typ="safe").load((ROOT / ".github/workflows/dalec-source-tags.yml").read_text())
        self.assertEqual(workflow["on"], {"pull_request": {"branches": ["main"]}, "push": {"branches": ["main"]}})
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        self.assertNotIn("concurrency", workflow)
        tag = workflow["jobs"]["tag"]
        self.assertEqual(tag["needs"], "test")
        self.assertIn("github.event_name == 'push'", tag["if"])
        self.assertIn("github.ref == 'refs/heads/main'", tag["if"])
        self.assertIn("github.repository == 'Azure/aks-gpu'", tag["if"])
        self.assertEqual(tag["permissions"], {"contents": "write"})
        self.assertNotIn("concurrency", tag)
        self.assertEqual(tag["steps"][0]["with"], {
            "ref": "${{ github.sha }}", "fetch-depth": 0, "persist-credentials": False,
        })
        for job in workflow["jobs"].values():
            for step in job["steps"]:
                if "uses" in step:
                    self.assertRegex(step["uses"], r"@[0-9a-f]{40}$")
        self.assertNotIn("permissions", workflow["jobs"]["test"])


if __name__ == "__main__":
    unittest.main()
