"""Offline tests for commit-driven Dalec requests; no real ADO/registry writes."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import yaml

import dalec_pr as release


ROOT = Path(__file__).resolve().parents[1]
OLD, SOURCE, NEW, TARGET = (letter * 40 for letter in "abcd")
VERSIONS = {"cuda": "595.71.05", "cuda_lts": "580.196.11", "grid": "580.178.04",
            "grid_v20": "595.91.07", "amd": "31.70"}


def template(name):
    return f"""# syntax=ghcr.io/project-dalec/dalec/frontend:0.22.4
args:
  COMMIT: "" # preserve this comment
  VERSION: "0.0.0"
  REVISION: "1"
  TARGETARCH: ""
name: {name}
version: ${{VERSION}}
revision: ${{REVISION}}
x-build-extensions:
  repository: aks/gpu
sources:
  src:
    git:
      url: https://github.com/Azure/aks-gpu.git
      commit: ${{COMMIT}}
build:
  env:
    RELEASE_VERSION: ${{VERSION}}
  steps:
    - command: |
        echo "$UNCHANGED_RUNTIME_VARIABLE ${{VERSION}}"
"""


class Snapshot:
    def __init__(self, files, commit=TARGET):
        self.files, self.commit = files, commit
        self.paths = set(files)

    def read(self, path):
        if path not in self.files:
            raise release.ReleaseError("Missing committed file: " + path)
        return self.files[path]

    def is_ancestor(self, older, newer):
        return (older, newer) in {(OLD, SOURCE), (SOURCE, NEW), (OLD, NEW)}


def source_snapshot():
    config = {profile: {"drivers_version" if profile == "amd" else "version": version}
              for profile, version in VERSIONS.items()}
    return Snapshot({"driver_config.yml": yaml.safe_dump(config)}, SOURCE)


def dalec_snapshot():
    files = {f"{release.TEAM}/{name}/templates/{name}-specfile.yml": template(name)
             for name in release.COMPONENTS}
    files[release.TEAM + "/onboard.yml"] = yaml.safe_dump({
        name: {"tags": {"manual": True, "include": []}} for name in release.COMPONENTS})
    return Snapshot(files)


def add_spec(snapshot, name, revision, commit=OLD, version=None):
    version = version or VERSIONS[release.COMPONENTS[name]]
    path = f"{release.TEAM}/{name}/{name}-{version}-specfile.yml"
    snapshot.files[path] = release.render_spec(template(name), name, commit, version, revision)
    snapshot.paths.add(path)
    return path


class RenderingTests(unittest.TestCase):
    def test_only_three_argument_values_change(self):
        before = template("aks-gpu-cuda")
        after = release.render_spec(before, "aks-gpu-cuda", SOURCE, "595.71.05", 2)
        expected = before.replace('COMMIT: ""', f'COMMIT: "{SOURCE}"').replace(
            'VERSION: "0.0.0"', 'VERSION: "595.71.05"').replace('REVISION: "1"', 'REVISION: "2"')
        self.assertEqual(after, expected)
        self.assertIn("$UNCHANGED_RUNTIME_VARIABLE ${VERSION}", after)

    def test_invalid_templates_fail_closed(self):
        original = template("aks-gpu-cuda")
        for changed in (
            original.replace("# syntax=", "# removed="),
            original.replace("name: aks-gpu-cuda", "name: other"),
            original.replace("repository: aks/gpu", "repository: elsewhere"),
            original.replace("https://github.com/Azure/aks-gpu.git", "https://example.invalid/fork.git"),
            original.replace("RELEASE_VERSION: ${VERSION}", "RELEASE_VERSION: 1.0.0"),
            original.replace('  COMMIT: "" # preserve this comment\n', ""),
        ):
            with self.subTest(template=changed), self.assertRaises(release.ReleaseError):
                release.render_spec(changed, "aks-gpu-cuda", SOURCE, "595.71.05", 1)

    def test_duplicate_yaml_and_executable_tags_are_rejected(self):
        for text in ("args: {}\nargs: {}", "args: {VERSION: 1, VERSION: 2}",
                     "!!python/object/apply:os.system ['false']"):
            with self.subTest(text=text), self.assertRaises(release.ReleaseError):
                release.load_yaml(text)

    def test_aliases_cannot_redirect_a_release_value(self):
        text = template("aks-gpu-cuda").replace("args:\n", 'anchor: &value ""\nargs:\n').replace(
            'COMMIT: ""', "COMMIT: *value")
        with self.assertRaises(release.ReleaseError):
            release.render_spec(text, "aks-gpu-cuda", SOURCE, "595.71.05", 1)

    def test_only_direct_catalog_specfiles_are_selected(self):
        self.assertEqual(release.release_component(
            "specs/aks/gpu/aks-gpu-cuda/aks-gpu-cuda-595.71.05-specfile.yml"), "aks-gpu-cuda")
        for path in ("specs/aks/gpu/aks-gpu-cuda/templates/aks-gpu-cuda-specfile.yml",
                     "specs/aks/gpu/aks-gpu-cuda/es-metadata.yml",
                     "specs/aks/other/aks-gpu-cuda/aks-gpu-cuda-1.0.0-specfile.yml",
                     "specs/aks/gpu/foreign/foreign-1.0.0-specfile.yml"):
            self.assertIsNone(release.release_component(path))


class PlanningTests(unittest.TestCase):
    def setUp(self):
        self.source, self.dalec = source_snapshot(), dalec_snapshot()

    def plan(self, **kwargs):
        return release.build_plan(self.source, self.dalec, **kwargs)

    def test_initial_plan_covers_seven_components_and_blocks_amd(self):
        plan = self.plan(offline=True)
        self.assertEqual(len(plan["files"]), 7)
        self.assertTrue(plan["offline"])
        self.assertEqual(plan["blockers"], [release.AMD_BLOCKER])
        for item in plan["files"]:
            self.assertEqual(item["revision"], 1)
            self.assertEqual(item["version"], VERSIONS[release.COMPONENTS[item["component"]]])
            self.assertEqual(item["change_type"], "add")

    def test_cuda_lts_selects_both_images_and_uses_driver_version(self):
        plan = self.plan(profiles="cuda_lts")
        self.assertEqual({item["component"] for item in plan["files"]},
                         {"aks-gpu-cuda-lts", "aks-gpu-cuda-lts-arm64"})
        self.assertEqual(plan["blockers"], [])
        self.assertEqual(plan["files"][0]["image"],
            "mcr.microsoft.com/aks/v2/gpu/aks-gpu-cuda-lts:v580.196.11-1")

    def test_new_source_same_driver_increments_existing_revision(self):
        add_spec(self.dalec, "aks-gpu-grid", 4)
        item = self.plan(profiles="grid")["files"][0]
        self.assertEqual(item["revision"], 5)
        self.assertEqual(item["change_type"], "edit")
        self.assertEqual(release.spec_identity(item["content"], "aks-gpu-grid")[2], SOURCE)

    def test_new_driver_starts_its_own_revision(self):
        add_spec(self.dalec, "aks-gpu-grid", 7, version="580.170.01")
        item = self.plan(profiles="grid")["files"][0]
        self.assertEqual(item["revision"], 1)
        self.assertEqual(item["change_type"], "add")

    def test_committed_request_is_noop_including_permitted_changelog(self):
        path = add_spec(self.dalec, "aks-gpu-grid", 3, SOURCE)
        self.dalec.files[path] += "changelog: []\n"
        self.assertEqual(self.plan(profiles="grid")["files"], [])

    def test_same_commit_changed_template_requests_new_revision(self):
        add_spec(self.dalec, "aks-gpu-grid", 3, SOURCE)
        path = f"{release.TEAM}/aks-gpu-grid/templates/aks-gpu-grid-specfile.yml"
        self.dalec.files[path] += "description: a changed recipe\n"
        self.assertEqual(self.plan(profiles="grid")["files"][0]["revision"], 4)

    def test_retired_registry_tags_and_other_open_prs_reserve_revisions(self):
        pending = [{"component": "aks-gpu-grid", "pr": 42,
                    "content": release.render_spec(template("aks-gpu-grid"),
                        "aks-gpu-grid", OLD, VERSIONS["grid"], 8)}]
        item = self.plan(profiles="grid", reservations=pending,
                         published={"aks-gpu-grid": ["v580.178.04-6", "v580.178.04-10"]})["files"][0]
        self.assertEqual(item["revision"], 11)

    def test_retry_finds_existing_request_without_increment(self):
        initial = self.plan(profiles="grid")
        prs = [{"sourceRefName": "refs/heads/" + initial["branch"], "pullRequestId": 42,
                "description": "AKS-GPU-REQUEST: " + initial["request_key"]}]
        reservations = [{**initial["files"][0], "pr": 42}]
        retry = self.plan(profiles="grid", active_prs=prs, reservations=reservations)
        self.assertEqual(retry["existing_pr"], 42)
        self.assertEqual(retry["files"][0]["revision"], 1)
        self.assertEqual(retry["request_key"], initial["request_key"])

    def test_existing_request_with_stale_revision_fails(self):
        initial = self.plan(profiles="grid")
        add_spec(self.dalec, "aks-gpu-grid", 2)
        prs = [{"sourceRefName": "refs/heads/" + initial["branch"], "pullRequestId": 42,
                "description": "AKS-GPU-REQUEST: " + initial["request_key"]}]
        with self.assertRaisesRegex(release.ReleaseError, "stale"):
            self.plan(profiles="grid", active_prs=prs,
                      reservations=[{**initial["files"][0], "pr": 42}])

    def test_newer_source_on_main_or_in_pr_prevents_rollback(self):
        for pending in (False, True):
            with self.subTest(pending=pending):
                content = release.render_spec(template("aks-gpu-grid"),
                    "aks-gpu-grid", NEW, VERSIONS["grid"], 2)
                reservations = []
                if pending:
                    reservations = [{"component": "aks-gpu-grid", "content": content, "pr": 42}]
                else:
                    add_spec(self.dalec, "aks-gpu-grid", 2, NEW)
                plan = self.plan(profiles="grid", reservations=reservations)
                self.assertEqual(plan["files"], [])
                self.assertIn("newer source", plan["skipped"][0]["reason"])

    def test_invalid_inputs_and_non_manual_onboarding_fail(self):
        with self.assertRaises(release.ReleaseError):
            self.plan(profiles="../../outside")
        config = release.load_yaml(self.source.files["driver_config.yml"])
        for value in (580, "580.1; echo bad", "v580.196.11", "580.196.11-1"):
            config["cuda_lts"]["version"] = value
            self.source.files["driver_config.yml"] = yaml.safe_dump(config)
            with self.assertRaises(release.ReleaseError):
                self.plan(profiles="cuda_lts")
        self.source = source_snapshot()
        self.dalec.files[release.TEAM + "/onboard.yml"] = "aks-gpu-grid: {tags: {manual: false}}"
        with self.assertRaises(release.ReleaseError):
            self.plan(profiles="grid")

    def test_excluded_driver_versions_are_not_reintroduced(self):
        path = release.TEAM + "/onboard.yml"
        for pattern in (r"^v580\.178\.04$", r"^580\.178\.04$", "["):
            onboard = release.load_yaml(self.dalec.files[path])
            onboard["aks-gpu-grid"]["tags"]["exclude"] = [pattern]
            self.dalec.files[path] = yaml.safe_dump(onboard)
            with self.subTest(pattern=pattern), self.assertRaises(release.ReleaseError):
                self.plan(profiles="grid")

    def test_major_minor_override_is_used(self):
        path = f"{release.TEAM}/aks-gpu-grid/templates/580.178/aks-gpu-grid-specfile.yml"
        self.dalec.files[path] = template("aks-gpu-grid") + "description: version override\n"
        self.dalec.paths.add(path)
        self.assertIn("description: version override", self.plan(profiles="grid")["files"][0]["content"])


class FakeHttp:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def request(self, url, token=None, payload=None, missing_repository=False):
        self.calls.append((url, token, payload))
        if not self.replies:
            raise AssertionError("Unexpected HTTP request: " + url)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class RemoteTests(unittest.TestCase):
    def test_registry_reads_all_pages_without_credentials(self):
        http = FakeHttp([({"tags": ["v580.196.11-1"]},
                          {"Link": '<?n=1000&last=v580.196.11-1>; rel="next"'}),
                         ({"tags": ["v580.196.11-2"]}, {})])
        self.assertEqual(release.registry_tags("aks-gpu-cuda-lts", http),
                         {"v580.196.11-1", "v580.196.11-2"})
        self.assertTrue(all(call[1] is None for call in http.calls))

    def test_registry_pagination_cannot_change_host_or_repository(self):
        for target in ("https://example.invalid/steal", "/v2/other/tags/list",
                       "http://mcr.microsoft.com/v2/aks/v2/gpu/aks-gpu-cuda/tags/list"):
            http = FakeHttp([({"tags": []}, {"Link": f'<{target}>; rel="next"'})])
            with self.assertRaises(release.ReleaseError):
                release.registry_tags("aks-gpu-cuda", http)
            self.assertEqual(len(http.calls), 1)

    def test_registry_errors_fail_closed(self):
        http = FakeHttp([release.ReleaseError("access denied")])
        with self.assertRaises(release.ReleaseError):
            release.registry_tags("aks-gpu-cuda", http)
        with self.assertRaises(release.ReleaseError):
            release.registry_tags("aks-gpu-cuda", FakeHttp([({}, {})]))

    def test_active_prs_read_changed_specs_and_ignore_templates(self):
        name = "aks-gpu-grid"
        content = release.render_spec(template(name), name, OLD, VERSIONS["grid"], 4)
        path = f"/{release.TEAM}/{name}/{name}-{VERSIONS['grid']}-specfile.yml"
        http = FakeHttp([
            ({"value": [{"pullRequestId": 42, "lastMergeSourceCommit": {"commitId": OLD}}]}, {}),
            ({"value": [{"id": 1}, {"id": 3, "sourceRefCommit": {"commitId": OLD}}]}, {}),
            ({"changeEntries": [{"item": {"path": path}, "changeType": "edit"},
                {"item": {"path": f"/{release.TEAM}/{name}/templates/{name}-specfile.yml"},
                 "changeType": "edit"}], "nextSkip": 0}, {}),
            ({"content": content}, {}),
        ])
        prs, specs = release.Ado("secret", http).active_specs()
        self.assertEqual(prs[0]["pullRequestId"], 42)
        self.assertEqual(len(specs), 1)
        self.assertEqual(specs[0]["content"], content)
        self.assertIn("iterations/3/changes", http.calls[2][0])

    def test_ref_prefix_match_is_not_an_exact_main_match(self):
        http = FakeHttp([({"value": [{"name": "refs/heads/main-old", "objectId": TARGET}]}, {})])
        self.assertIsNone(release.Ado("secret", http).tip())

    def test_pr_change_pagination_reads_every_page(self):
        http = FakeHttp([
            ({"value": [{"pullRequestId": 42}]}, {}),
            ({"value": [{"id": 1, "sourceRefCommit": {"commitId": OLD}}]}, {}),
            ({"changeEntries": [], "nextSkip": 2000}, {}),
            ({"changeEntries": [], "nextSkip": 0}, {}),
        ])
        self.assertEqual(release.Ado("secret", http).active_specs()[1], [])
        self.assertIn("%24skip=2000", http.calls[-1][0])

    def test_branch_creation_rejection_stops_before_a_commit(self):
        plan = release.build_plan(source_snapshot(), dalec_snapshot(), profiles="grid")
        http = FakeHttp([
            ({"value": [{"name": release.MAIN, "objectId": TARGET}]}, {}),
            ({"value": []}, {}), ({"value": [{"success": False}]}, {}),
        ])
        with self.assertRaisesRegex(release.ReleaseError, "rejected branch"):
            release.Ado("secret", http).publish(plan)
        self.assertFalse(any("/pushes?" in call[0] for call in http.calls))

    def test_publish_uses_review_branch_and_no_approval_or_autocomplete(self):
        plan = release.build_plan(source_snapshot(), dalec_snapshot(), profiles="grid")
        http = FakeHttp([
            ({"value": [{"name": release.MAIN, "objectId": TARGET}]}, {}),
            ({"value": []}, {}), ({"value": [{"success": True}]}, {}),
            ({}, {}), ({"pullRequestId": 42}, {}),
        ])
        result = release.Ado("secret", http).publish(plan)
        self.assertEqual(result, {"status": "created", "pullRequestId": 42})
        bodies = [call[2] for call in http.calls if call[2] is not None]
        self.assertEqual(bodies[0][0]["oldObjectId"], "0" * 40)
        self.assertNotEqual(bodies[0][0]["name"], release.MAIN)
        self.assertNotEqual(bodies[1]["refUpdates"][0]["name"], release.MAIN)
        self.assertEqual(bodies[1]["refUpdates"][0]["oldObjectId"], TARGET)
        self.assertEqual(bodies[2]["targetRefName"], release.MAIN)
        for prohibited in ("autoCompleteSetBy", "completionOptions", "reviewers", "bypassPolicy"):
            self.assertNotIn(prohibited, bodies[2])

    def test_publish_refuses_blocked_offline_and_changed_main(self):
        for kwargs in ({}, {"profiles": "grid", "offline": True}):
            http = FakeHttp([])
            with self.assertRaises(release.ReleaseError):
                release.Ado("secret", http).publish(release.build_plan(
                    source_snapshot(), dalec_snapshot(), **kwargs))
            self.assertEqual(http.calls, [])
        plan = release.build_plan(source_snapshot(), dalec_snapshot(), profiles="grid")
        http = FakeHttp([({"value": [{"name": release.MAIN, "objectId": NEW}]}, {})])
        with self.assertRaisesRegex(release.ReleaseError, "main changed"):
            release.Ado("secret", http).publish(plan)
        self.assertEqual(len(http.calls), 1)

    def test_existing_pr_is_reused_without_remote_writes(self):
        plan = release.build_plan(source_snapshot(), dalec_snapshot(), profiles="grid")
        plan["existing_pr"] = 42
        http = FakeHttp([])
        self.assertEqual(release.Ado("secret", http).publish(plan),
                         {"status": "existing", "pullRequestId": 42})
        self.assertEqual(http.calls, [])

    def test_orphan_branch_is_recovered_only_if_contents_match(self):
        plan = release.build_plan(source_snapshot(), dalec_snapshot(), profiles="grid")
        for changed in (False, True):
            content = plan["files"][0]["content"] + ("# user edit\n" if changed else "")
            http = FakeHttp([
                ({"value": [{"name": release.MAIN, "objectId": TARGET}]}, {}),
                ({"value": [{"name": "refs/heads/" + plan["branch"], "objectId": OLD}]}, {}),
                ({"content": content}, {}), ({"pullRequestId": 42}, {}),
            ])
            if changed:
                with self.assertRaises(release.ReleaseError):
                    release.Ado("secret", http).publish(plan)
            else:
                self.assertEqual(release.Ado("secret", http).publish(plan)["pullRequestId"], 42)
            self.assertFalse(any("/pushes?" in call[0] for call in http.calls))


class ContextTests(unittest.TestCase):
    def test_post_merge_onboarding_files_are_required_before_writes(self):
        dalec = dalec_snapshot()
        with self.assertRaisesRegex(release.ReleaseError, "onboarding is incomplete"):
            release.require_onboarded(dalec, "cuda_lts")
        dalec.paths.update({"pipelines/build-wrappers/aks_gpu.Wrapper.Build.yaml",
                           f"{release.TEAM}/aks-gpu-cuda-lts/es-metadata.yml",
                           f"{release.TEAM}/aks-gpu-cuda-lts-arm64/es-metadata.yml"})
        release.require_onboarded(dalec, "cuda_lts")

    def test_only_trusted_main_pipeline_context_can_write(self):
        valid = {"TF_BUILD": "True", "BUILD_SOURCEBRANCH": release.MAIN,
                 "BUILD_SOURCEVERSION": SOURCE, "BUILD_REPOSITORY_URI": release.SOURCE_URL,
                 "BUILD_REASON": "IndividualCI", "DALEC_PR_LOCK_HELD": "true"}
        with patch.dict(os.environ, valid, clear=True):
            release.require_publish_context(source_snapshot())
        for key, value in {"TF_BUILD": "", "BUILD_SOURCEBRANCH": "refs/pull/12/merge",
                           "BUILD_SOURCEVERSION": OLD, "BUILD_REPOSITORY_URI": "https://github.com/fork/repo",
                           "BUILD_REASON": "PullRequest", "DALEC_PR_LOCK_HELD": "false"}.items():
            with self.subTest(key=key), patch.dict(os.environ, {**valid, key: value}, clear=True):
                with self.assertRaises(release.ReleaseError):
                    release.require_publish_context(source_snapshot())

    def test_git_snapshot_ignores_worktree_changes(self):
        root = ROOT / "tmp" / "dalec-pr-tests"
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as directory:
            def git(*args):
                return subprocess.run(["git", "-C", directory, *args], check=True,
                                      capture_output=True, text=True).stdout.strip()
            git("init", "-b", "main")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            path = Path(directory) / "driver_config.yml"
            path.write_text("cuda_lts: {version: '580.196.11'}\n")
            git("add", "driver_config.yml")
            git("commit", "-m", "fixture")
            commit = git("rev-parse", "HEAD")
            path.write_text("uncommitted: ignored\n")
            snapshot = release.GitSnapshot(directory, commit)
            self.assertIn("580.196.11", snapshot.read("driver_config.yml"))
            self.assertNotIn("uncommitted", snapshot.read("driver_config.yml"))

    def test_output_is_new_and_contains_no_recipe_in_summary(self):
        root = ROOT / "tmp" / "dalec-pr-tests"
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as directory:
            output = Path(directory) / "plan"
            plan = release.build_plan(source_snapshot(), dalec_snapshot(), profiles="grid", offline=True)
            summary = release.write_plan(plan, output)
            self.assertNotIn("content", summary["files"][0])
            self.assertTrue((output / plan["files"][0]["path"]).is_file())
            self.assertEqual(json.loads((output / "plan.json").read_text()), summary)
            with self.assertRaises(FileExistsError):
                release.write_plan(plan, output)


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.pipeline = yaml.safe_load((ROOT / ".pipelines/dalec-pr.yml").read_text())
        self.stages = self.pipeline["extends"]["parameters"]["stages"]

    def test_main_ci_does_not_batch_commits_or_run_on_pull_requests(self):
        self.assertEqual(self.pipeline["trigger"],
                         {"batch": False, "branches": {"include": ["main"]}})
        self.assertEqual(self.pipeline["pr"], "none")
        self.assertEqual(self.pipeline["parameters"][0]["name"], "createPullRequest")
        self.assertIs(self.pipeline["parameters"][0]["default"], False)

    def test_preview_has_no_write_task_and_only_uses_offline_planning(self):
        steps = self.stages[0]["jobs"][0]["steps"]
        script = next(step for step in steps if "bash" in step)
        self.assertIn("--offline", script["bash"])
        self.assertNotIn("--publish", script["bash"])
        self.assertNotIn("ADO_BEARER_TOKEN", script["env"])
        self.assertFalse(any(step.get("task", "").startswith("AzureCLI") for step in steps))
        for step in steps:
            if "checkout" in step:
                self.assertIs(step["persistCredentials"], False)

    def test_write_stage_is_opt_in_main_only_and_sequential(self):
        stage = self.stages[1]["${{ if parameters.createPullRequest }}"][0]
        self.assertIn("refs/heads/main", stage["condition"])
        self.assertIn("IndividualCI", stage["condition"])
        self.assertEqual(stage["lockBehavior"], "sequential")
        task = next(step for step in stage["jobs"][0]["steps"] if step.get("task") == "AzureCLI@2")
        self.assertIn("--publish", task["inputs"]["inlineScript"])
        self.assertIn("set +x", task["inputs"]["inlineScript"])
        self.assertEqual(task["env"]["DALEC_PR_LOCK_HELD"], "true")
        self.assertNotIn("$(System.AccessToken)", task["inputs"]["inlineScript"])

    def test_all_inline_bash_parses(self):
        write = self.stages[1]["${{ if parameters.createPullRequest }}"][0]
        for stage in (self.stages[0], write):
            for job in stage["jobs"]:
                for step in job["steps"]:
                    script = step.get("bash") or step.get("inputs", {}).get("inlineScript")
                    if script:
                        subprocess.run(["bash", "-n"], input=script, text=True,
                                       check=True, capture_output=True)


if __name__ == "__main__":
    unittest.main()
