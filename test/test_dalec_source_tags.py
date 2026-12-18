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
cuda_lts_r620:
  version: "620.70.10"
grid:
  version: "580.178.04"
  url: "https://example.test/grid.run"
grid_v20:
  version: "595.91.07"
amd:
  drivers_version: "31.70"
'''


class TagPlanTests(unittest.TestCase):
    """Check the mapping shared with the five Dalec onboarding components."""

    def test_profile_tag_names_preserve_zeroes(self):
        """Each main commit gets all five profiles with exact driver versions."""
        self.assertEqual(tagger.source_tags(CONFIG, AFTER), [
            f"{base}-g{AFTER}" for base in (
                "cuda/v595.71.05", "cuda-lts/v580.196.11",
                "cuda-lts-r620/v620.70.10",
                "grid/v580.178.04", "grid-v20/v595.91.07",
            )
        ])

    def test_multiple_versions(self):
        """Updated versions come from the new config; all profiles get tags."""
        after = CONFIG.replace("580.196.11", "580.196.12").replace("580.178.04", "580.178.05")
        tags = tagger.source_tags(after, AFTER)
        self.assertEqual(len(tags), 5)
        self.assertIn(f"cuda-lts/v580.196.12-g{AFTER}", tags)
        self.assertIn(f"grid/v580.178.05-g{AFTER}", tags)

    def test_checked_in_config_tags_all_five_profiles(self):
        """The actual source config must include the separate R620 release line."""
        config_text = (ROOT / "driver_config.yml").read_text()
        config = YAML(typ="safe").load(config_text)
        tags = tagger.source_tags(config_text, AFTER)
        self.assertEqual({tag.split("/", 1)[0] for tag in tags}, {
            "cuda", "cuda-lts", "cuda-lts-r620", "grid", "grid-v20",
        })
        self.assertIn(f"cuda-lts-r620/v{config['cuda_lts_r620']['version']}-g{AFTER}", tags)

    def test_r620_update_keeps_the_other_driver_versions(self):
        """An R620 upgrade must not change R580 or the other profile versions."""
        updated = CONFIG.replace("620.70.10", "620.70.11")
        tags = tagger.source_tags(updated, AFTER)
        self.assertIn(f"cuda-lts-r620/v620.70.11-g{AFTER}", tags)
        self.assertEqual(tags, [
            tag.replace("cuda-lts-r620/v620.70.10", "cuda-lts-r620/v620.70.11")
            for tag in tagger.source_tags(CONFIG, AFTER)
        ])

    def test_invalid_r620_configs(self):
        """R620 is required, stays on branch 620 and uses an exact driver version."""
        invalid = [CONFIG.replace("cuda_lts_r620:", "missing:")]
        invalid.extend(CONFIG.replace('"620.70.10"', json.dumps(version)) for version in (
            None, 620, "", "580.196.11", "619.70.10", "621.70.10", "620.70",
            "620.70.10.0", "v620.70.10", "620.70.10-1", "620.70.10-20261217",
            f"620.70.10-g{AFTER}", "620.70.10\n",
        ))
        for bad in invalid:
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "cuda_lts_r620.version"):
                tagger.source_tags(bad, AFTER)

    def test_no_version_change(self):
        """Code-only, comment, URL and AMD-only pushes still tag every profile."""
        for after in (
            CONFIG,
            CONFIG + "# comment\n",
            CONFIG.replace("example.test", "other.test"),
            CONFIG.replace("31.70", "32.00"),
        ):
            with self.subTest(after=after):
                tags = tagger.source_tags(after, AFTER)
                self.assertEqual(len(tags), 5)
                self.assertTrue(all(tag.endswith(f"-g{AFTER}") for tag in tags))

    def test_same_version_at_new_commit_gets_new_tags(self):
        """Main commit identity, not a version change, determines new tags."""
        old = tagger.source_tags(CONFIG, BEFORE)
        new = tagger.source_tags(CONFIG, AFTER)
        self.assertTrue(set(old).isdisjoint(new))
        self.assertEqual(new, tagger.source_tags(CONFIG, AFTER))

    def test_full_sha_distinguishes_commits_with_the_same_short_prefix(self):
        """Do not collapse separate commits into an abbreviated source identity."""
        first = "a" * 12 + "1" * 28
        second = "a" * 12 + "2" * 28
        first_tags = tagger.source_tags(CONFIG, first)
        second_tags = tagger.source_tags(CONFIG, second)
        self.assertTrue(set(first_tags).isdisjoint(second_tags))
        self.assertTrue(all(tag.endswith("-g" + first) for tag in first_tags))
        self.assertTrue(all(tag.endswith("-g" + second) for tag in second_tags))

    def test_invalid_source_identity(self):
        """Reject incomplete, zero, uppercase or non-hex commit IDs before publishing."""
        for sha in (None, "", "a" * 7, "a" * 39, "a" * 41, "0" * 40, "A" * 40, "z" * 40):
            with self.subTest(sha=sha), self.assertRaises(ValueError):
                tagger.source_tags(CONFIG, sha)

    def test_invalid_configs(self):
        """The committed config must contain valid strings for all profiles."""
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
            with self.subTest(bad=bad):
                with self.assertRaises((ValueError, YAMLError)):
                    tagger.source_tags(bad, AFTER)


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

    def test_main_reads_each_committed_config_in_order(self):
        """A multi-commit push uses each config, not just the final version."""
        middle = "3" * 40
        changed = CONFIG.replace("580.196.11", "580.196.12")
        outputs = [AFTER + "\n", "false\n", f"{BEFORE}\n{middle}\n{AFTER}\n", CONFIG, changed]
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
            ["git", "rev-parse", "--is-shallow-repository"],
            ["git", "rev-list", "--first-parent", "--reverse", AFTER],
            ["git", "show", f"{middle}:driver_config.yml"],
            ["git", "show", f"{AFTER}:driver_config.yml"],
        ])
        expected = dict.fromkeys(tagger.source_tags(CONFIG, middle), middle)
        expected.update(dict.fromkeys(tagger.source_tags(changed, AFTER), AFTER))
        publish.assert_called_once_with(expected, "test-token")
        self.assertEqual(list(publish.call_args.args[0].values()), [middle] * 5 + [AFTER] * 5)

    def test_wrong_checkout_or_missing_history_never_publishes(self):
        """Stop before writing if checkout or ancestry validation fails."""
        for outputs in (
            [BEFORE],
            [AFTER, "true"],
            [AFTER, "false", AFTER],
            [AFTER, subprocess.CalledProcessError(1, ["git"])],
        ):
            with (
                patch.dict(os.environ, self.environ),
                patch.object(Path, "read_text", return_value=json.dumps(self.event)),
                patch.object(tagger.subprocess, "run", side_effect=[
                    subprocess.CompletedProcess([], 0, stdout=value) if isinstance(value, str) else value
                    for value in outputs
                ]),
                patch.object(tagger, "publish_tags") as publish,
                self.assertRaises((ValueError, subprocess.CalledProcessError)),
            ):
                tagger.main()
            publish.assert_not_called()

    def test_invalid_intermediate_config_stops_whole_push(self):
        """Validate every config before publishing any commit in the range."""
        middle = "3" * 40
        for bad in ("[]", CONFIG.replace("620.70.10", "621.70.10")):
            outputs = [AFTER, "false", f"{BEFORE}\n{middle}\n{AFTER}\n", bad, CONFIG]
            with (
                self.subTest(config=bad),
                patch.dict(os.environ, self.environ),
                patch.object(Path, "read_text", return_value=json.dumps(self.event)),
                patch.object(tagger.subprocess, "run", side_effect=[
                    subprocess.CompletedProcess([], 0, stdout=value) for value in outputs
                ]),
                patch.object(tagger, "publish_tags") as publish,
                self.assertRaises(ValueError),
            ):
                tagger.main()
            publish.assert_not_called()


class PublicationTests(unittest.TestCase):
    """Exercise planning and publication against private local Git repositories."""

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
        (self.repo / "driver_config.yml").write_text(CONFIG)
        self.git("add", "driver_config.yml")
        self.git("commit", "--quiet", "-m", "before")
        self.before = self.git("rev-parse", "HEAD")
        self.git("commit", "--quiet", "--allow-empty", "-m", "after")
        self.after = self.git("rev-parse", "HEAD")
        self.git("push", "--quiet", str(self.remote), "HEAD:refs/heads/main")
        self.tags = tagger.source_tags(CONFIG, self.after)
        self.targets = dict.fromkeys(self.tags, self.after)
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

    def test_multi_commit_push_preserves_toolkit_and_driver_changes(self):
        """Each commit gets five SHA-based tags from its own config, oldest first."""
        (self.repo / "install.sh").write_text("NVIDIA_CONTAINER_TOOLKIT_VER=1.20.2\n")
        self.git("add", "install.sh")
        self.git("commit", "--quiet", "-m", "toolkit update without driver change")
        toolkit_commit = self.git("rev-parse", "HEAD")
        upgraded = CONFIG.replace("595.71.05", "595.71.06")
        (self.repo / "driver_config.yml").write_text(upgraded)
        self.git("add", "driver_config.yml")
        self.git("commit", "--quiet", "-m", "CUDA driver update")
        driver_commit = self.git("rev-parse", "HEAD")
        r620_upgraded = upgraded.replace("620.70.10", "620.70.11")
        (self.repo / "driver_config.yml").write_text(r620_upgraded)
        self.git("commit", "--quiet", "-am", "R620 driver update")
        r620_commit = self.git("rev-parse", "HEAD")

        planned = tagger.plan_push_tags(self.before, r620_commit)
        expected = dict(self.targets)
        expected.update(dict.fromkeys(tagger.source_tags(CONFIG, toolkit_commit), toolkit_commit))
        expected.update(dict.fromkeys(tagger.source_tags(upgraded, driver_commit), driver_commit))
        expected.update(dict.fromkeys(tagger.source_tags(r620_upgraded, r620_commit), r620_commit))
        self.assertEqual(planned, expected)
        self.assertEqual(list(planned.values()),
                         [self.after] * 5 + [toolkit_commit] * 5 + [driver_commit] * 5 + [r620_commit] * 5)
        self.assertEqual(planned[f"cuda-lts-r620/v620.70.10-g{toolkit_commit}"], toolkit_commit)
        self.assertEqual(planned[f"cuda-lts-r620/v620.70.11-g{r620_commit}"], r620_commit)
        tagger.publish_tags(planned, "test-token")
        tagger.publish_tags(tagger.plan_push_tags(self.before, r620_commit), "test-token")
        actual = {ref.removeprefix("refs/tags/"): sha for sha, ref in (
            line.split() for line in self.git("ls-remote", "--tags", str(self.remote)).splitlines()
        )}
        self.assertEqual(actual, expected)
        self.assertEqual(sum(args[:2] == ["git", "push"] for args, _ in self.calls), 1)

    def test_driver_update_then_revert_does_not_lose_intermediate_version(self):
        """Equal before/after configs must not hide a driver update in between."""
        upgraded = CONFIG.replace("595.71.05", "595.71.06")
        (self.repo / "driver_config.yml").write_text(upgraded)
        self.git("commit", "--quiet", "-am", "driver update")
        middle = self.git("rev-parse", "HEAD")
        (self.repo / "driver_config.yml").write_text(CONFIG)
        self.git("commit", "--quiet", "-am", "revert driver update")
        tip = self.git("rev-parse", "HEAD")
        planned = tagger.plan_push_tags(self.after, tip)
        self.assertEqual(len(planned), 10)
        self.assertEqual(planned[f"cuda/v595.71.06-g{middle}"], middle)
        self.assertEqual(planned[f"cuda/v595.71.05-g{tip}"], tip)

    def test_merge_tags_main_snapshot_not_unmerged_side_branch_commits(self):
        """A merge contributes one main-line release with its approved config."""
        main = self.git("branch", "--show-current")
        self.git("checkout", "--quiet", "-b", "topic")
        self.git("commit", "--quiet", "--allow-empty", "-m", "topic work 1")
        side = self.git("rev-parse", "HEAD")
        upgraded = CONFIG.replace("595.71.05", "595.71.06")
        (self.repo / "driver_config.yml").write_text(upgraded)
        self.git("commit", "--quiet", "-am", "topic work 2")
        self.git("checkout", "--quiet", main)
        self.git("merge", "--quiet", "--no-ff", "topic", "-m", "approved merge")
        merged = self.git("rev-parse", "HEAD")
        self.assertEqual(tagger.plan_push_tags(self.after, merged),
                         dict.fromkeys(tagger.source_tags(upgraded, merged), merged))
        with self.assertRaisesRegex(ValueError, "first-parent history"):
            tagger.plan_push_tags(side, merged)

    def test_plan_ignores_working_tree_config(self):
        """Only committed source can change release tags."""
        (self.repo / "driver_config.yml").write_text("not valid config")
        self.assertEqual(tagger.plan_push_tags(self.before, self.after), self.targets)

    def test_empty_main_range_is_a_noop(self):
        """A previously processed range does not invent a new source release."""
        self.assertEqual(tagger.plan_push_tags(self.after, self.after), {})

    def test_conflict_in_later_commit_prevents_earlier_commit_publication(self):
        """Preflight the entire multi-commit batch before writing any ref."""
        self.git("commit", "--quiet", "--allow-empty", "-m", "later main commit")
        later = self.git("rev-parse", "HEAD")
        planned = tagger.plan_push_tags(self.before, later)
        conflict = list(planned)[-1]
        self.git("push", "--quiet", str(self.remote), f"{self.before}:refs/tags/{conflict}")
        with self.assertRaisesRegex(ValueError, "refusing to move"):
            tagger.publish_tags(planned, "test-token")
        self.assertFalse(any(args[:2] == ["git", "push"] for args, _ in self.calls))
        self.assertEqual(self.git("ls-remote", "--tags", str(self.remote)),
                         f"{self.before}\trefs/tags/{conflict}")

    def test_atomic_publication_and_rerun(self):
        """Create all five tags, then rerun without another write."""
        tagger.publish_tags(self.targets, "test-token")
        tagger.publish_tags(self.targets, "test-token")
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
        tagger.publish_tags({tag: self.after}, "test-token")
        self.assertFalse(any(args[:2] == ["git", "push"] for args, _ in self.calls))

    def test_existing_r620_tag_is_reused(self):
        """Keep a manual R620 tag and create only the four missing profile tags."""
        tag = f"cuda-lts-r620/v620.70.10-g{self.after}"
        self.git("push", "--quiet", str(self.remote), f"{self.after}:refs/tags/{tag}")
        tagger.publish_tags(self.targets, "test-token")
        pushes = [args for args, _ in self.calls if args[:2] == ["git", "push"]]
        self.assertEqual(pushes, [[
            "git", "push", "--atomic", REMOTE,
            *(f"{self.after}:refs/tags/{name}" for name in self.tags if name != tag),
        ]])
        actual = {ref.removeprefix("refs/tags/"): sha for sha, ref in (
            line.split() for line in self.git("ls-remote", "--tags", str(self.remote)).splitlines()
        )}
        self.assertEqual(actual, self.targets)

    def test_r620_conflict_stops_all_publication(self):
        """An R620 tag at the wrong commit blocks writes for every profile."""
        tag = f"cuda-lts-r620/v620.70.10-g{self.after}"
        self.git("push", "--quiet", str(self.remote), f"{self.before}:refs/tags/{tag}")
        with self.assertRaisesRegex(ValueError, "refusing to move"):
            tagger.publish_tags(self.targets, "test-token")
        self.assertFalse(any(args[:2] == ["git", "push"] for args, _ in self.calls))
        self.assertEqual(self.git("ls-remote", "--tags", str(self.remote)),
                         f"{self.before}\trefs/tags/{tag}")

    def test_same_version_pushes_keep_both_commits_when_runs_finish_out_of_order(self):
        """Later and earlier pushes create distinct refs; reruns move neither."""
        old_tags = tagger.source_tags(CONFIG, self.before)
        old_targets = dict.fromkeys(old_tags, self.before)
        tagger.publish_tags(self.targets, "test-token")
        tagger.publish_tags(old_targets, "test-token")
        tagger.publish_tags(self.targets, "test-token")
        tagger.publish_tags(old_targets, "test-token")
        actual = {ref: sha for sha, ref in (
            line.split() for line in self.git("ls-remote", "--tags", str(self.remote)).splitlines()
        )}
        expected = {f"refs/tags/{tag}": self.before for tag in old_tags}
        expected.update({f"refs/tags/{tag}": self.after for tag in self.tags})
        self.assertEqual(actual, expected)
        self.assertEqual(sum(args[:2] == ["git", "push"] for args, _ in self.calls), 2)

    def test_conflict_stops_all_publication(self):
        """Check all refs before creating any missing tag."""
        self.git("push", "--quiet", str(self.remote), f"{self.before}:refs/tags/{self.tags[1]}")
        with self.assertRaisesRegex(ValueError, "refusing to move"):
            tagger.publish_tags(self.targets, "test-token")
        self.assertFalse(any(args[:2] == ["git", "push"] for args, _ in self.calls))

    def test_annotated_tag_conflict(self):
        """Peel annotated tags before comparing their source commits."""
        tag = self.tags[1]
        self.git("tag", "-a", tag, self.before, "-m", "existing")
        self.git("push", "--quiet", str(self.remote), f"refs/tags/{tag}")
        with self.assertRaisesRegex(ValueError, "refusing to move"):
            tagger.publish_tags(self.targets, "test-token")
        self.assertFalse(any(args[:2] == ["git", "push"] for args, _ in self.calls))

    def test_atomic_remote_rejection_creates_no_tags(self):
        """A per-ref server rejection must not leave a partial multi-commit batch."""
        self.git("commit", "--quiet", "--allow-empty", "-m", "next commit")
        tip = self.git("rev-parse", "HEAD")
        planned = tagger.plan_push_tags(self.before, tip)
        self.assertEqual(len(planned), 10)
        hook = self.remote / "hooks/update"
        hook.write_text('#!/bin/sh\ncase "$1" in refs/tags/cuda-lts-r620/*) exit 1 ;; esac\n')
        hook.chmod(0o755)
        with self.assertRaisesRegex(RuntimeError, "publication incomplete"):
            tagger.publish_tags(planned, "test-token")
        self.assertEqual(self.git("ls-remote", "--tags", str(self.remote)), "")

    def test_race_at_same_commit_is_success(self):
        """Another publisher creating identical refs is an idempotent success."""
        self.race = self.after
        tagger.publish_tags(self.targets, "test-token")

    def test_lost_success_response(self):
        """Verify remote refs after a timeout instead of repeating the write."""
        self.lose_push_response = True
        tagger.publish_tags(self.targets, "test-token")
        self.assertEqual(sum(args[:2] == ["git", "push"] for args, _ in self.calls), 1)

    def test_read_failure_never_publishes(self):
        """Do not interpret a remote lookup failure as an absent tag."""
        with patch.object(tagger.subprocess, "run", side_effect=[
            subprocess.CompletedProcess([], 0, stdout=REMOTE),
            subprocess.CalledProcessError(128, ["git", "ls-remote"]),
        ]) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                tagger.publish_tags(self.targets, "test-token")
        self.assertFalse(any(call.args[0][:2] == ["git", "push"] for call in run.call_args_list))

    def test_race_at_other_commit_is_failure(self):
        """A race never permits moving a tag to a different commit."""
        self.race = self.before
        with self.assertRaisesRegex(ValueError, "refusing to move"):
            tagger.publish_tags(self.targets, "test-token")

    def test_empty_plan_needs_no_token_or_git(self):
        """An explicitly empty publication batch does not need credentials."""
        tagger.publish_tags({}, None)
        self.assertEqual(self.calls, [])

    def test_missing_token_or_wrong_remote(self):
        """Do not send credentials to a different repository or extra push URL."""
        with self.assertRaisesRegex(ValueError, "GITHUB_TOKEN"):
            tagger.publish_tags(self.targets, None)
        for remote in ("https://github.com/other/repo.git", "git@github.com:Azure/aks-gpu.git"):
            self.git("remote", "set-url", "origin", remote)
            with self.assertRaisesRegex(ValueError, "HTTPS remote"):
                tagger.publish_tags(self.targets, "test-token")
        self.git("remote", "set-url", "origin", REMOTE)
        self.git("remote", "set-url", "--add", "--push", "origin", REMOTE)
        self.git("remote", "set-url", "--add", "--push", "origin", "https://github.com/other/repo.git")
        with self.assertRaisesRegex(ValueError, "HTTPS remote"):
            tagger.publish_tags(self.targets, "test-token")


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
