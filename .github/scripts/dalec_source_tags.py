"""Create four immutable Dalec source tags for every new main-line commit.

Run only in the push workflow, with its exact commit checked out. Branch rules
provide PR approval; this script does not approve releases or publish images.
Tags include the driver's version, main's first-parent commit count and the
full source SHA. The count orders source commits; it is NOT the image revision.
The Dalec consumer must accept this format and process every commit in order,
not select only the newest tag. That change is not yet in ADO PR 18281304.
VERSION remains the driver version; Dalec owns numeric image REVISION.
"""

import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError


REPOSITORY = "Azure/aks-gpu"
PROFILES = {
    "cuda": ("cuda", r"[0-9]+\.[0-9]+\.[0-9]+"),
    "cuda_lts": ("cuda-lts", r"580\.[0-9]+\.[0-9]+"),
    "grid": ("grid", r"[0-9]+\.[0-9]+\.[0-9]+"),
    "grid_v20": ("grid-v20", r"[0-9]+\.[0-9]+\.[0-9]+"),
}


def source_tags(config_yaml, commit, main_sequence):
    """Return all four profile tags for a main commit, even with no version bump.

    config_yaml is committed driver_config.yml text; commit is its full SHA.
    main_sequence is its positive first-parent commit count, not a workflow run
    number or image revision. Reject invalid inputs; preserve version spelling.
    """
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit) or commit == "0" * 40:
        raise ValueError("Source commit must be a full nonzero Git SHA")
    if type(main_sequence) is not int or not 0 < main_sequence < 2**63:
        raise ValueError("Main sequence must be a positive 63-bit commit count")
    config = YAML(typ="safe").load(config_yaml)
    if not isinstance(config, dict):
        raise ValueError("Driver config must be a mapping")
    tags = []
    for key, (prefix, pattern) in PROFILES.items():
        profile = config.get(key)
        version = profile.get("version") if isinstance(profile, dict) else None
        if not isinstance(version, str) or not re.fullmatch(pattern, version):
            raise ValueError(f"Invalid {key}.version (expected {pattern})")
        tags.append(f"{prefix}/v{version}-main.{main_sequence}.g{commit}")
    return tags


def push_commits(event, environ):
    """Return validated before/after SHAs for a normal Azure/aks-gpu main push.

    Reject other events, branch creation/deletion, force pushes, and mismatched
    runner context before any remote write. This does not replace branch rules.
    """
    if (
        environ.get("GITHUB_EVENT_NAME") != "push"
        or environ.get("GITHUB_REPOSITORY") != REPOSITORY
        or environ.get("GITHUB_REF") != "refs/heads/main"
        or event.get("repository", {}).get("full_name") != REPOSITORY
        or event.get("ref") != "refs/heads/main"
    ):
        raise ValueError("Source tags require an Azure/aks-gpu main push")
    if any(event.get(flag) is not False for flag in ("created", "deleted", "forced")):
        raise ValueError("Refusing a created, deleted, forced, or incomplete push")
    before, after = event.get("before"), event.get("after")
    for commit in (before, after):
        if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise ValueError("Push commits must be full Git SHAs")
        if commit == "0" * 40:
            raise ValueError("Push commits must not be zero")
    if environ.get("GITHUB_SHA") != after:
        raise ValueError("Push commit does not match GITHUB_SHA")
    return before, after


def plan_push_tags(before, after):
    """Return an ordered tag-to-SHA map for every new first-parent main commit.

    before and after must be validated push SHAs. HEAD must equal after, with
    complete history and before on its first-parent chain. Read each commit's
    own config and validate the whole push before returning any tags to publish.
    Side-branch commits enter a release through their main-line merge commit.
    """
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], check=True, capture_output=True, text=True,
    ).stdout.strip()
    if head != after:
        raise ValueError("Checkout HEAD does not match the push commit")
    shallow = subprocess.run(
        ["git", "rev-parse", "--is-shallow-repository"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    if shallow != "false":
        raise ValueError("Complete Git history is required to order source tags")
    history = subprocess.run(
        ["git", "rev-list", "--first-parent", "--reverse", after],
        check=True, capture_output=True, text=True,
    ).stdout.splitlines()
    if before not in history:
        raise ValueError("Push before commit is not on the main first-parent history")
    start = history.index(before) + 1
    planned = {}
    # The full first-parent position is stable on reruns. Processing the whole
    # range preserves intermediate commits even when versions change and revert.
    for sequence, commit in enumerate(history[start:], start + 1):
        config = subprocess.run(
            ["git", "show", f"{commit}:driver_config.yml"],
            check=True, capture_output=True, text=True,
        ).stdout
        planned.update(dict.fromkeys(source_tags(config, commit, sequence), commit))
    return planned


def publish_tags(tags, token):
    """Publish a tag-to-SHA map atomically, without replacing existing tags.

    Origin must be this repository's HTTPS URL. Each tag already at its expected
    commit is a no-op, including annotated tags. Any conflict fails the batch.
    The token is passed to Git through its environment, never its arguments.
    """
    if not tags:
        print("No source tags to publish.")
        return
    if not token:
        raise ValueError("GITHUB_TOKEN is required to publish source tags")
    remote = subprocess.run(
        ["git", "remote", "get-url", "--push", "--all", "origin"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    if remote not in (f"https://github.com/{REPOSITORY}", f"https://github.com/{REPOSITORY}.git"):
        raise ValueError("Origin must be the Azure/aks-gpu HTTPS remote")
    authorization = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    git_env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {authorization}",
    }
    refs = {f"refs/tags/{tag}": commit for tag, commit in tags.items()}

    def missing_refs():
        """Return absent refs; fail if any existing tag points elsewhere."""
        output = subprocess.run(
            ["git", "ls-remote", "--tags", remote, *refs, *(ref + "^{}" for ref in refs)],
            check=True, capture_output=True, text=True, env=git_env, timeout=60,
        ).stdout
        existing = {ref: sha for sha, ref in (line.split() for line in output.splitlines())}
        missing = []
        for ref, commit in refs.items():
            target = existing.get(ref + "^{}", existing.get(ref))
            if target is None:
                missing.append(ref)
            elif target != commit:
                raise ValueError(f"{ref} already points to {target}; refusing to move it")
        return missing

    missing = missing_refs()
    if missing:
        try:
            result = subprocess.run(
                ["git", "push", "--atomic", remote, *(f"{refs[ref]}:{ref}" for ref in missing)],
                capture_output=True, text=True, env=git_env, timeout=60,
            )
            push_status = f"git exit {result.returncode}"
        except subprocess.TimeoutExpired:
            push_status = "git push timed out"
        # Another run can win the race, or Git can lose the response after success.
        # Re-read every tag instead of retrying or forcing a write.
        if missing_refs():
            raise RuntimeError(
                f"Source tag publication incomplete ({push_status}); "
                "check GitHub contents:write permission, tag rules, and connectivity"
            )
    for tag, commit in tags.items():
        print(f"{tag} -> {commit} (verified)")


def main():
    """Publish tags for this workflow push; fail if local history is incomplete."""
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    before, after = push_commits(event, os.environ)
    publish_tags(plan_push_tags(before, after), os.environ.get("GITHUB_TOKEN"))


if __name__ == "__main__":
    try:
        main()
    except (KeyError, ValueError, RuntimeError, OSError, YAMLError, subprocess.SubprocessError) as error:
        print(f"Source tagging failed: {error}", file=sys.stderr)
        sys.exit(1)
