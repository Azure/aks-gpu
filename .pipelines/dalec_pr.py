#!/usr/bin/env python3
"""Request Managed Dalec releases from approved AKS GPU commits, without tags.

Default operation plans a request and writes local review artifacts only.
--offline omits ADO/registry reads and cannot be combined with --publish.
Publishing creates a branch and a PR, never changes main, approves a PR,
enables auto-complete, or publishes an image. It requires a trusted ADO run.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

import yaml


SOURCE_URL = "https://github.com/Azure/aks-gpu"
ADO_URL = "https://dev.azure.com/msazure/CloudNativeCompute/_apis/git/repositories/aks-managed-dalec"
TEAM = "specs/aks/gpu"
MAIN = "refs/heads/main"
SHA = re.compile(r"[0-9a-f]{40}\Z")
VERSION = re.compile(r"[0-9]+(?:\.[0-9]+)+\Z")
COMPONENTS = {
    "aks-gpu-cuda": "cuda",
    "aks-gpu-cuda-arm64": "cuda",
    "aks-gpu-cuda-lts": "cuda_lts",
    "aks-gpu-cuda-lts-arm64": "cuda_lts",
    "aks-gpu-grid": "grid",
    "aks-gpu-grid-v20": "grid_v20",
    "aks-gpu-amd": "amd",
}
AMD_BLOCKER = (
    "AMD is blocked: Managed Dalec must support two-part driver versions in "
    "spec validation and publication before v31.70-1 can be released."
)


class ReleaseError(Exception):
    """An input, state conflict, or unmet prerequisite stopped the request."""


class UniqueLoader(yaml.SafeLoader):
    """Reject duplicate YAML keys instead of choosing one silently."""

    def construct_mapping(self, node, deep=False):
        mapping = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if key in mapping:
                raise ReleaseError(f"Duplicate YAML key: {key}")
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def load_yaml(text):
    """Read a YAML mapping without executing tags or accepting duplicate keys."""
    try:
        value = yaml.load(text, Loader=UniqueLoader)
    except yaml.YAMLError as exc:
        raise ReleaseError("Invalid YAML input") from exc
    if not isinstance(value, dict):
        raise ReleaseError("Expected a YAML mapping")
    return value


def require_sha(value):
    """Require a full lowercase Git commit ID, not a branch or abbreviated SHA."""
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise ReleaseError("A full 40-character source commit SHA is required")
    return value


def spec_identity(text, component):
    """Read a release's identity; malformed existing state must not be ignored."""
    doc = load_yaml(text)
    args = doc.get("args", {})
    if doc.get("name") != component or not isinstance(args, dict):
        raise ReleaseError(f"Invalid spec identity for {component}")
    version = args.get("VERSION")
    revision = str(args.get("REVISION", ""))
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        raise ReleaseError(f"Invalid VERSION for {component}")
    if not re.fullmatch(r"[1-9][0-9]*", revision):
        raise ReleaseError(f"Invalid REVISION for {component}")
    return version, int(revision), require_sha(args.get("COMMIT"))


def render_spec(template, component, commit, version, revision):
    """Fill only the three release args, preserving the frontend and recipe.

    YAML node positions avoid rewriting shell substitutions, comments, quoting,
    or the syntax directive. Aliased release values are deliberately rejected.
    """
    doc = load_yaml(template)
    if not template.startswith("# syntax="):
        raise ReleaseError(f"Missing frontend directive for {component}")
    if (doc.get("name") != component or doc.get("version") != "${VERSION}"
            or doc.get("revision") != "${REVISION}"):
        raise ReleaseError(f"Unexpected template identity for {component}")
    if doc.get("sources", {}).get("src", {}).get("git") != {
        "url": SOURCE_URL + ".git", "commit": "${COMMIT}"
    }:
        raise ReleaseError(f"Template does not pin the AKS GPU source: {component}")
    if doc.get("x-build-extensions", {}).get("repository") != "aks/gpu":
        raise ReleaseError(f"Unexpected image repository for {component}")
    if doc.get("build", {}).get("env", {}).get("RELEASE_VERSION") != "${VERSION}":
        raise ReleaseError(f"Merge the driver-version template checks first: {component}")
    root = yaml.compose(template)
    args = next((node for key, node in root.value if key.value == "args"), None)
    if not isinstance(args, yaml.MappingNode):
        raise ReleaseError(f"Missing args mapping for {component}")
    values = {"COMMIT": require_sha(commit), "VERSION": version, "REVISION": str(revision)}
    replacements = []
    for key, value in args.value:
        if key.value in values:
            if not isinstance(value, yaml.ScalarNode) or value.start_mark.index < key.end_mark.index:
                raise ReleaseError("Release args must be plain scalar values, not YAML aliases")
            replacements.append((value.start_mark.index, value.end_mark.index,
                                 json.dumps(values.pop(key.value))))
    if values:
        raise ReleaseError(f"Template is missing release args: {sorted(values)}")
    for start, end, value in sorted(replacements, reverse=True):
        template = template[:start] + value + template[end:]
    spec_identity(template, component)
    return template


def comparable(text):
    """Compare recipe content and release inputs, excluding permitted changelog edits."""
    doc = load_yaml(text)
    doc.pop("changelog", None)
    doc["args"]["REVISION"] = str(doc["args"]["REVISION"])
    return (text.splitlines()[0], doc)


class GitSnapshot:
    """Read committed files only; worktree edits never enter a release request."""

    def __init__(self, directory, ref="HEAD"):
        self.directory = str(Path(directory).resolve())
        self.commit = self.git("rev-parse", "--verify", ref + "^{commit}").strip()
        require_sha(self.commit)
        self.paths = set(self.git("ls-tree", "-r", "--name-only", self.commit).splitlines())

    def git(self, *args):
        result = subprocess.run(["git", "-C", self.directory, *args],
                                capture_output=True, text=True)
        if result.returncode:
            raise ReleaseError("Cannot read or compare the required Git commits")
        return result.stdout

    def read(self, path):
        if path not in self.paths:
            raise ReleaseError(f"Missing committed file: {path}")
        return self.git("show", f"{self.commit}:{path}")

    def is_ancestor(self, older, newer):
        result = subprocess.run(["git", "-C", self.directory, "merge-base",
                                 "--is-ancestor", require_sha(older), require_sha(newer)],
                                capture_output=True)
        if result.returncode not in (0, 1):
            raise ReleaseError("Source history is incomplete; fetch full main history and retry")
        return result.returncode == 0


class NoRedirect(HTTPRedirectHandler):
    """Never forward an ADO credential to a redirect target."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Http:
    """Bound JSON requests and sanitize failures so credentials cannot enter logs."""

    def __init__(self):
        self.opener = build_opener(NoRedirect)

    def request(self, url, token=None, payload=None, missing_repository=False):
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode()
        try:
            with self.opener.open(Request(url, data=data, headers=headers), timeout=60) as response:
                return json.load(response), response.headers
        except HTTPError as exc:
            if missing_repository and exc.code == 404:
                try:
                    errors = json.load(exc).get("errors", [])
                except (ValueError, AttributeError):
                    errors = []
                if errors and all(error.get("code") == "NAME_UNKNOWN" for error in errors):
                    return {"tags": []}, {}
            raise ReleaseError(f"Remote request failed with HTTP {exc.code}; no credential was logged") from None
        except (URLError, TimeoutError, ValueError):
            raise ReleaseError("Remote request failed; check connectivity and JSON response") from None


class Ado:
    """Read reservations and create only review branches/PRs in the fixed Dalec repo."""

    def __init__(self, token, http=None):
        if not token:
            raise ReleaseError("ADO_BEARER_TOKEN is required for live planning or PR creation")
        self.token = token
        self.http = http or Http()

    def call(self, resource, params=None, payload=None):
        query = {"api-version": "7.1", **(params or {})}
        return self.http.request(ADO_URL + "/" + resource + "?" + urlencode(query),
                                 self.token, payload)[0]

    def tip(self, branch="main"):
        refs = self.call("refs", {"filter": "heads/" + branch})["value"]
        matches = [ref["objectId"] for ref in refs if ref["name"] == "refs/heads/" + branch]
        return require_sha(matches[0]) if matches else None

    def read(self, path, commit):
        result = self.call("items", {"path": "/" + path, "includeContent": "true",
                                    "$format": "json", "versionDescriptor.versionType": "commit",
                                    "versionDescriptor.version": require_sha(commit)})
        if not isinstance(result.get("content"), str):
            raise ReleaseError("ADO did not return the requested spec content")
        return result["content"]

    def active_specs(self):
        """Read changed GPU specs from every active PR, including CVE reservations."""
        prs, specs = [], []
        for skip in range(0, 100000, 100):
            page = self.call("pullrequests", {"searchCriteria.status": "active",
                "searchCriteria.targetRefName": MAIN, "$top": 100, "$skip": skip})["value"]
            prs.extend(page)
            if len(page) < 100:
                break
        else:
            raise ReleaseError("Too many active PRs; reservations are incomplete")
        for pr in prs:
            number = pr["pullRequestId"]
            iterations = self.call(f"pullRequests/{number}/iterations")["value"]
            if not iterations:
                raise ReleaseError(f"Cannot inspect active PR {number}")
            latest = max(iterations, key=lambda item: item["id"])
            iteration = latest["id"]
            source_commit = require_sha(latest.get("sourceRefCommit", {}).get("commitId"))
            skip = 0
            for _ in range(10000):
                changes = self.call(f"pullRequests/{number}/iterations/{iteration}/changes",
                                    {"$compareTo": 0, "$top": 2000, "$skip": skip})
                if not isinstance(changes.get("changeEntries"), list):
                    raise ReleaseError("ADO did not return a complete PR change list")
                for change in changes["changeEntries"]:
                    path = change.get("item", {}).get("path", "").lstrip("/")
                    component = release_component(path)
                    if component and "delete" not in str(change.get("changeType", "")).lower():
                        content = self.read(path, source_commit)
                        specs.append({"component": component, "content": content,
                                      "pr": number, "path": path})
                next_skip = changes.get("nextSkip", 0)
                if not next_skip:
                    break
                if next_skip <= skip:
                    raise ReleaseError("ADO PR-change pagination did not advance")
                skip = next_skip
            else:
                raise ReleaseError("Too many PR changes; reservations are incomplete")
        return prs, specs

    def publish(self, plan):
        """Create a PR without force pushes; recover a branch left by a failed PR POST."""
        if plan["blockers"] or plan["offline"]:
            raise ReleaseError("This plan is not eligible for PR creation")
        if not plan["files"]:
            return {"status": "unchanged"}
        if plan.get("existing_pr"):
            return {"status": "existing", "pullRequestId": plan["existing_pr"]}
        if self.tip() != plan["dalec_commit"]:
            raise ReleaseError("Dalec main changed during planning; rerun to recalculate revisions")
        branch = plan["branch"]
        tip = self.tip(branch)
        if tip is None:
            result = self.call("refs", payload=[{"name": "refs/heads/" + branch,
                "oldObjectId": "0" * 40, "newObjectId": plan["dalec_commit"]}])
            if len(result.get("value", [])) != 1 or not result["value"][0].get("success"):
                raise ReleaseError("ADO rejected branch creation; rerun to inspect the winning request")
            tip = plan["dalec_commit"]
        if tip == plan["dalec_commit"]:
            changes = [{"changeType": item["change_type"], "item": {"path": "/" + item["path"]},
                        "newContent": {"content": item["content"], "contentType": "rawtext"}}
                       for item in plan["files"]]
            self.call("pushes", payload={"refUpdates": [{"name": "refs/heads/" + branch,
                       "oldObjectId": tip}], "commits": [{"comment": "[Dalec] Request AKS GPU release "
                       + plan["source_commit"], "changes": changes}]})
        else:
            # Do not overwrite a branch changed by another writer, even on retries.
            for item in plan["files"]:
                if self.read(item["path"], tip) != item["content"]:
                    raise ReleaseError("Existing request branch differs; inspect it instead of force pushing")
        pr = self.call("pullrequests", payload={"sourceRefName": "refs/heads/" + branch,
            "targetRefName": MAIN, "title": "[Dalec] aks/gpu: release " + plan["source_commit"][:12],
            "description": "AKS-GPU-REQUEST: " + plan["request_key"] + "\n\nSource: "
                + SOURCE_URL + "/commit/" + plan["source_commit"]
                + "\n\nExact driver VERSION; numeric REVISION. Require normal owner approval, "
                  "template, freshness, build, test and signing checks. No auto-complete.",
            "isDraft": False})
        return {"status": "created", "pullRequestId": pr["pullRequestId"]}


def registry_tags(component, http=None):
    """Read all MCR tags; fail closed on access errors or foreign pagination URLs."""
    http = http or Http()
    path = f"/v2/aks/v2/gpu/{component}/tags/list"
    url = "https://mcr.microsoft.com" + path + "?n=1000"
    tags, visited = set(), set()
    while url:
        parsed = urlparse(url)
        if (parsed.scheme != "https" or parsed.netloc != "mcr.microsoft.com"
                or parsed.path != path or url in visited or len(visited) >= 10000):
            raise ReleaseError("Invalid registry pagination URL")
        visited.add(url)
        data, headers = http.request(url, missing_repository=True)
        if not isinstance(data, dict) or "tags" not in data:
            raise ReleaseError("Registry response is missing its tag list")
        page = data["tags"] or []
        if not isinstance(page, list) or any(not isinstance(tag, str) for tag in page):
            raise ReleaseError("Invalid registry tag list")
        tags.update(page)
        link = headers.get("Link", "")
        if not link:
            break
        match = re.fullmatch(r'<([^>]+)>;\s*rel="next"', link)
        if not match:
            raise ReleaseError("Unknown registry pagination format")
        url = urljoin(url, match[1])
    return tags


def release_component(path):
    """Identify only direct GPU release files, never templates or generated metadata."""
    parts = path.split("/")
    if len(parts) != 5 or "/".join(parts[:3]) != TEAM or parts[3] not in COMPONENTS:
        return None
    name = parts[3]
    return name if parts[4].startswith(name + "-") and parts[4].endswith("-specfile.yml") else None


def selected_components(profiles):
    """Select fixed component paths; CUDA profiles always include their ARM64 alias."""
    if profiles == "all":
        return list(COMPONENTS)
    if profiles == "nvidia":
        return [name for name, profile in COMPONENTS.items() if profile != "amd"]
    if profiles not in set(COMPONENTS.values()):
        raise ReleaseError("Unknown profile selection")
    return [name for name, profile in COMPONENTS.items() if profile == profiles]


def build_plan(source, dalec, profiles="all", active_prs=(), reservations=(),
               published=None, offline=False):
    """Plan against immutable source/templates and observed revision reservations.

    One versioned file per component follows Managed Dalec's in-place layout.
    Retries use a stable source+recipe key. Older source requests cannot roll
    back a component already requested from a descendant commit.
    """
    config = load_yaml(source.read("driver_config.yml"))
    onboard = load_yaml(dalec.read(TEAM + "/onboard.yml"))
    components = selected_components(profiles)
    templates, versions, committed = {}, {}, {name: [] for name in components}
    for name in components:
        profile = COMPONENTS[name]
        entry = onboard.get(name, {})
        if not entry.get("tags", {}).get("manual"):
            raise ReleaseError(f"Commit-driven releases require tags.manual: true for {name}")
        settings = config.get(profile, {})
        key = "drivers_version" if profile == "amd" else "version"
        version = settings.get(key)
        if not isinstance(version, str) or not VERSION.fullmatch(version):
            raise ReleaseError(f"Invalid or unquoted driver version for {profile}")
        for pattern in entry.get("tags", {}).get("exclude", []):
            try:
                excluded = re.search(pattern, version) or re.search(pattern, "v" + version)
            except (TypeError, re.error) as exc:
                raise ReleaseError(f"Invalid exclusion pattern for {name}") from exc
            if excluded:
                raise ReleaseError(f"Driver version {version} is excluded from maintenance for {name}")
        versions[name] = version
        base = f"{TEAM}/{name}/templates/"
        major, minor, *_ = version.split(".")
        override = base + f"{int(major)}.{int(minor)}/{name}-specfile.yml"
        path = override if override in dalec.paths else base + f"{name}-specfile.yml"
        templates[name] = dalec.read(path)
    for path in sorted(dalec.paths):
        name = release_component(path)
        if name in committed:
            content = dalec.read(path)
            version, revision, commit = spec_identity(content, name)
            committed[name].append((version, revision, commit, content))
    fingerprints = {name: render_spec(templates[name], name, source.commit, versions[name], 1)
                    for name in components}
    request_key = hashlib.sha256(json.dumps(fingerprints, sort_keys=True).encode()).hexdigest()
    branch = "automation/aks-gpu/" + source.commit[:12] + "-" + request_key[:16]
    matching = [pr for pr in active_prs if pr["sourceRefName"] == "refs/heads/" + branch]
    if len(matching) > 1:
        raise ReleaseError("More than one active PR exists for this request")
    existing = matching[0]["pullRequestId"] if matching else None
    if matching and "AKS-GPU-REQUEST: " + request_key not in matching[0].get("description", ""):
        raise ReleaseError("Existing PR does not carry the expected request identity")
    plan = {"source_commit": source.commit, "dalec_commit": dalec.commit,
            "request_key": request_key, "branch": branch, "offline": offline,
            "blockers": [AMD_BLOCKER] if "aks-gpu-amd" in components else [],
            "existing_pr": existing, "files": [], "skipped": []}
    for name in components:
        version = versions[name]
        main_specs = committed[name]
        pending = [item for item in reservations if item["component"] == name]
        all_specs = main_specs + [(*spec_identity(item["content"], name), item["content"])
                                  for item in pending]
        if any(commit != source.commit and source.is_ancestor(source.commit, commit)
               for _, _, commit, _ in all_specs):
            plan["skipped"].append({"component": name, "reason": "newer source already requested"})
            continue
        same_version = [item for item in main_specs if item[0] == version]
        latest = max(same_version, key=lambda item: item[1], default=None)
        if latest and latest[2] == source.commit and comparable(latest[3]) == comparable(
                render_spec(templates[name], name, source.commit, version, latest[1])):
            plan["skipped"].append({"component": name, "reason": "source and recipe already on main"})
            continue
        revisions = [item[1] for item in all_specs if item[0] == version]
        for tag in (published or {}).get(name, []):
            match = re.fullmatch("v" + re.escape(version) + r"-([1-9][0-9]*)", tag)
            if match:
                revisions.append(int(match[1]))
        own = [item for item in pending if item["pr"] == existing]
        if existing:
            if len(own) != 1:
                raise ReleaseError("Existing request has missing or duplicate component specs")
            _, revision, _ = spec_identity(own[0]["content"], name)
            content = render_spec(templates[name], name, source.commit, version, revision)
            if comparable(content) != comparable(own[0]["content"]):
                raise ReleaseError("Existing PR content differs from the requested source/recipe")
            if latest and latest[1] >= revision:
                raise ReleaseError("Existing PR revision is stale; reconcile it with Dalec main")
            if "v" + version + "-" + str(revision) in (published or {}).get(name, []):
                raise ReleaseError("Existing PR tag is already published; reconcile its revision")
        else:
            revision = max(revisions, default=0) + 1
            content = render_spec(templates[name], name, source.commit, version, revision)
        path = f"{TEAM}/{name}/{name}-{version}-specfile.yml"
        plan["files"].append({"component": name, "version": version, "revision": revision,
            "path": path, "content": content, "change_type": "edit" if path in dalec.paths else "add",
            "image": f"mcr.microsoft.com/aks/v2/gpu/{name}:v{version}-{revision}"})
    return plan


def require_publish_context(source):
    """Reject local, fork, PR and non-main writes; resource checks remain mandatory."""
    if (os.environ.get("TF_BUILD", "").lower() != "true"
            or os.environ.get("BUILD_SOURCEBRANCH") != MAIN
            or os.environ.get("BUILD_SOURCEVERSION") != source.commit
            or os.environ.get("BUILD_REPOSITORY_URI", "").removesuffix(".git") != SOURCE_URL
            or os.environ.get("BUILD_REASON") not in ("IndividualCI", "Manual")
            or os.environ.get("DALEC_PR_LOCK_HELD") != "true"):
        raise ReleaseError("PR writes require the approved main-only ADO job with its exclusive lock")


def require_onboarded(dalec, profiles):
    """Require generated ownership and build-wrapper files before creating releases.

    This is a local prerequisite check, not proof of pipeline registration or
    MCR approval. Those resource checks still belong to the onboarding owner.
    """
    required = ["pipelines/build-wrappers/aks_gpu.Wrapper.Build.yaml"]
    required.extend(f"{TEAM}/{name}/es-metadata.yml" for name in selected_components(profiles))
    missing = [path for path in required if path not in dalec.paths]
    if missing:
        raise ReleaseError("Post-merge onboarding is incomplete; missing: " + ", ".join(missing))


def write_plan(plan, directory):
    """Write review artifacts into a new directory, never into the source/spec repos."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=False)
    for item in plan["files"]:
        path = directory / item["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(item["content"])
    summary = {**plan, "files": [{k: v for k, v in item.items() if k != "content"}
                                for item in plan["files"]]}
    (directory / "plan.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary


def main(argv=None):
    """Plan first; make remote writes only with the explicit --publish opt-in."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-repo", required=True)
    parser.add_argument("--source-commit", required=True)
    parser.add_argument("--dalec-repo", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--profiles", choices=["all", "nvidia", "cuda", "cuda_lts", "grid", "grid_v20", "amd"], default="all")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--offline", action="store_true", help="No network; revisions are provisional")
    mode.add_argument("--publish", action="store_true", help="Create a review branch and PR in ADO")
    args = parser.parse_args(argv)
    require_sha(args.source_commit)
    source = GitSnapshot(args.source_repo, args.source_commit)
    dalec = GitSnapshot(args.dalec_repo)
    if args.publish:
        require_publish_context(source)
        if "aks-gpu-amd" in selected_components(args.profiles):
            raise ReleaseError(AMD_BLOCKER)
        require_onboarded(dalec, args.profiles)
    prs, reservations, published, ado = [], [], {}, None
    if not args.offline:
        ado = Ado(os.environ.get("ADO_BEARER_TOKEN"))
        if ado.tip() != dalec.commit:
            raise ReleaseError("Check out the current Dalec main before live planning")
        prs, reservations = ado.active_specs()
        published = {name: registry_tags(name) for name in selected_components(args.profiles)}
    plan = build_plan(source, dalec, args.profiles, prs, reservations, published, args.offline)
    summary = write_plan(plan, args.output_dir)
    print(json.dumps(summary, indent=2))
    if args.publish:
        print(json.dumps(ado.publish(plan)))


if __name__ == "__main__":
    try:
        main()
    except (ReleaseError, OSError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        sys.exit(1)
