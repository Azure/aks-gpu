"""Create Dalec source tags for driver versions changed by a main-branch push.

Run only in the push workflow, with its exact commit checked out. Branch rules
provide PR approval; this script does not approve releases or publish images.
Version-only tags match ADO onboarding PR 18281304. Dalec owns image revisions.
An unchanged version needs an approved Dalec revision, not a moved source tag.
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


def changed_tags(before_yaml, after_yaml):
    """Return tag names for changed NVIDIA versions; reject invalid configs.

    Both inputs are driver_config.yml text from committed source. AMD and
    non-version fields do not affect the result. Leading zeroes are preserved.
    """
    versions = []
    for label, source in (("before", before_yaml), ("after", after_yaml)):
        config = YAML(typ="safe").load(source)
        if not isinstance(config, dict):
            raise ValueError(f"{label}: driver config must be a mapping")
        current = {}
        for key, (_, pattern) in PROFILES.items():
            profile = config.get(key)
            version = profile.get("version") if isinstance(profile, dict) else None
            if not isinstance(version, str) or not re.fullmatch(pattern, version):
                raise ValueError(f"{label}: invalid {key}.version (expected {pattern})")
            current[key] = version
        versions.append(current)
    before, after = versions
    return [
        f"{prefix}/v{after[key]}"
        for key, (prefix, _) in PROFILES.items()
        if before[key] != after[key]
    ]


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


def publish_tags(tags, commit, token):
    """Create all missing tags atomically on origin, without replacing any tag.

    Origin must be this repository's HTTPS URL. A tag already at commit is a
    successful no-op, including annotated tags. A conflicting tag is an error.
    The token is passed to Git through its environment, never its arguments.
    """
    if not tags:
        print("No NVIDIA driver version changed; no source tags needed.")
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
    refs = [f"refs/tags/{tag}" for tag in tags]

    def missing_refs():
        """Return absent refs; fail if any existing tag points elsewhere."""
        output = subprocess.run(
            ["git", "ls-remote", "--tags", remote, *refs, *(ref + "^{}" for ref in refs)],
            check=True, capture_output=True, text=True, env=git_env, timeout=60,
        ).stdout
        existing = {ref: sha for sha, ref in (line.split() for line in output.splitlines())}
        missing = []
        for ref in refs:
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
                ["git", "push", "--atomic", remote, *(f"{commit}:{ref}" for ref in missing)],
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
    for tag in tags:
        print(f"{tag} -> {commit} (verified)")


def main():
    """Publish tags for this workflow push; fail if local history is incomplete."""
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    before, after = push_commits(event, os.environ)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], check=True, capture_output=True, text=True,
    ).stdout.strip()
    if head != after:
        raise ValueError("Checkout HEAD does not match the push commit")
    subprocess.run(
        ["git", "merge-base", "--is-ancestor", before, after],
        check=True, capture_output=True, text=True,
    )
    configs = [
        subprocess.run(
            ["git", "show", f"{commit}:driver_config.yml"],
            check=True, capture_output=True, text=True,
        ).stdout
        for commit in (before, after)
    ]
    publish_tags(changed_tags(*configs), after, os.environ.get("GITHUB_TOKEN"))


if __name__ == "__main__":
    try:
        main()
    except (KeyError, ValueError, RuntimeError, OSError, YAMLError, subprocess.SubprocessError) as error:
        print(f"Source tagging failed: {error}", file=sys.stderr)
        sys.exit(1)
