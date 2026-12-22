#!/usr/bin/env python3
"""Resolve the upstream code to build, and decide whether a build is needed.

upstream.json says what to follow: the newest release (the default) or the tip
of a branch. "major" holds releases at that major version: a newer major isn't
built, and decide names it in its "held" output. The published image is the build record: every image carries
labels naming the upstream commit and hashes of the other build inputs, so a
run only builds when something differs from the image published as :latest,
or when a manual run asks for a specific upstream ref.

  upstream.py resolve [--ref REF]               the upstream to build, as JSON
  upstream.py decide --image IMAGE [--ref REF]  compare with IMAGE and write GitHub outputs
  upstream.py pin --dockerfile FILE             pin FILE's base images to the digests decide saw
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

CONFIG = Path("upstream.json")
LABEL = "io.crunch41"
# Files that never change what gets built: documentation, review notes, the
# issue and review scripts, and the tests. A push that only changes a test
# doesn't build; the next build runs it.
IGNORED = re.compile(
    r"(^|/)[^/]*\.md$|^docs/|^LICENSE(\.txt)?$|^\.gitattributes$|^\.gitignore$"
    r"|^patch-watch\.json$|^integrations/"
    r"|^scripts/(check-shared\.sh|issue\.sh|patch-watch\.py|retry\.sh|shared\.sha256)$"
    r"|^(fork/)?tests/")
SERIES = re.compile(r"^patches/v(\d+)/")  # the patches of one major version (patches.sh)
# A name like v1.1.0-rc.1, for projects that don't mark those releases as pre-releases.
UNFINISHED = re.compile(r"\d[-._+]?(alpha|beta|rc|preview|pre|dev)(?![a-z])", re.I)
RETRY_WAITS = (5, 20, 60)  # seconds before each new attempt


def run(args: list[str]) -> str:
    return subprocess.check_output(args, text=True, timeout=120).strip()


def retry(action, what: str):
    """Return action(), trying again after a pause when it fails.

    Forges and registries now and then refuse a request (403, 5xx) or drop the
    connection; one such answer must not fail a weekly run."""
    for wait in (*RETRY_WAITS, None):
        try:
            return action()
        except FileNotFoundError:
            raise  # a missing program stays missing
        except (subprocess.SubprocessError, OSError, http.client.HTTPException, ValueError) as error:
            if wait is None or getattr(error, "code", None) == 404:
                raise
            print(f"{what} failed ({error}); trying again in {wait} s", file=sys.stderr)
            time.sleep(wait)


def config() -> dict:
    data = json.loads(CONFIG.read_text())
    data.setdefault("forge", "https://github.com")
    data.setdefault("track", "release")
    data.setdefault("prereleases", False)
    data.setdefault("dockerfiles", ["Dockerfile"])
    data.setdefault("refresh_days", 0)
    data["url"] = f'{data["forge"].rstrip("/")}/{data["repository"]}.git'
    return data


def api(url: str) -> object:
    request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "crunch41-ci"})
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token and url.startswith("https://api.github.com/"):
        request.add_header("Authorization", f"Bearer {token}")

    def fetch() -> object:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    return retry(fetch, url)


def releases(cfg: dict, pages: int = 10) -> list[dict]:
    """Every release, newest first. Pre-releases can push the newest stable
    release past the first page, so read until a short page."""
    if cfg["forge"] == "https://github.com":
        base, size = f'https://api.github.com/repos/{cfg["repository"]}/releases?per_page=100', 100
    else:  # Forgejo and Gitea serve the same fields under /api/v1.
        base, size = f'{cfg["forge"].rstrip("/")}/api/v1/repos/{cfg["repository"]}/releases?limit=50', 50
    found: list[dict] = []
    for page in range(1, pages + 1):
        batch = api(f"{base}&page={page}")
        found.extend(batch)
        if len(batch) < size:
            break
    return found


def version_key(tag: str) -> tuple:
    """Order release tags by version: v4.0.20 > v4.0.9, 1.0.0 > 1.0.0-rc.2 > 1.0.0-rc.1.

    A fix released later for an older line (say 1.18.5 after 2.0.1) must not
    win just because it was published last. Tags without a version number sort
    lowest."""
    match = re.match(r"^\D*?(\d+(?:\.\d+)*)(.*)$", tag)
    if not match:
        return ((), 0, ())
    numbers = tuple(int(n) for n in match[1].split("."))
    numbers += (0,) * (6 - len(numbers))  # 1.2 == 1.2.0
    suffix = match[2].lower()
    if not suffix.strip("-+._"):
        return (numbers, 1, ())  # a final release outranks its pre-releases
    stage = 0 if "alpha" in suffix else 2 if "rc" in suffix else 1  # alpha < beta/preview < rc
    return (numbers, 0, (stage,) + tuple(int(n) for n in re.findall(r"\d+", suffix)))


def ls_remote(url: str, ref: str) -> str | None:
    rows = retry(lambda: run(["git", "ls-remote", url, ref, f"{ref}^{{}}"]), f"git ls-remote {url}").splitlines()
    peeled = [r.split()[0] for r in rows if r.endswith("^{}")]
    plain = [r.split()[0] for r in rows if not r.endswith("^{}")]
    return (peeled or plain or [None])[0]


def major(tag: str) -> int:
    return (version_key(tag)[0] or (0,))[0]


def resolve(cfg: dict, ref: str | None = None) -> dict:
    """Return the upstream to build: its ref (tag or branch), commit and version,
    and the newest release that "major" in upstream.json holds back ("" when none)."""
    held = ""
    if not ref:
        if cfg["track"] == "branch":
            ref = cfg["branch"]
        else:
            candidates = [r for r in releases(cfg)
                          if not r.get("draft") and (cfg["prereleases"] or not r.get("prerelease"))]
            if not candidates:
                raise SystemExit(f'No published release found for {cfg["repository"]}')
            if not cfg["prereleases"]:
                candidates = [r for r in candidates if not UNFINISHED.search(r["tag_name"])] or candidates
            candidates.sort(key=lambda r: (version_key(r["tag_name"]), r.get("published_at") or ""), reverse=True)
            if cfg.get("major") is not None:
                allowed = [r for r in candidates if major(r["tag_name"]) <= cfg["major"]]
                if not allowed:
                    raise SystemExit(f'{cfg["repository"]} has no release at major version {cfg["major"]} or below')
                if major(candidates[0]["tag_name"]) > cfg["major"]:
                    held = candidates[0]["tag_name"]
                candidates = allowed
            ref = candidates[0]["tag_name"]
    tagged = None
    if re.fullmatch(r"[0-9a-f]{40}", ref):
        commit = ref
    else:
        if ref != cfg.get("branch"):
            tagged = ls_remote(cfg["url"], f"refs/tags/{ref}")
        commit = tagged or ls_remote(cfg["url"], f"refs/heads/{ref}")
    if not commit:
        raise SystemExit(f'{ref} not found in {cfg["url"]}')
    # Only a tag names a version. A branch moves, and one called "latest" must not name an image.
    version = re.sub(r"^v(?=\d)", "", ref) if tagged else commit[:10]
    return {"repository": cfg["repository"], "url": cfg["url"], "ref": ref, "commit": commit, "version": version,
            "held": held}


def base_images(dockerfile: str) -> list[str]:
    stages, refs = set(), []
    for line in dockerfile.splitlines():
        match = re.match(r"^\s*FROM\s+(?:--platform=\S+\s+)?(\S+)(?:\s+AS\s+(\S+))?", line, re.I)
        if not match:
            continue
        ref, stage = match.groups()
        if "$" in ref:
            raise SystemExit(f"FROM {ref}: build arguments in FROM lines are not supported")
        if ref not in stages and ref != "scratch":
            refs.append(ref)
        if stage:
            stages.add(stage)
    return sorted(set(refs))


def dockerfile_text(path: str, upstream: dict) -> str:
    # "upstream:<path>" names a Dockerfile in the upstream repository at the commit being built.
    if path.startswith("upstream:"):
        return run(["git", "-C", "upstream", "show", f'{upstream["commit"]}:{path[9:]}']) \
            if Path("upstream/.git").exists() else _raw_upstream_file(upstream, path[9:])
    return Path(path).read_text()


def _raw_upstream_file(upstream: dict, path: str) -> str:
    if "github.com" not in upstream["url"]:
        raise SystemExit("upstream: Dockerfiles outside GitHub need the upstream checkout first")
    url = f'https://raw.githubusercontent.com/{upstream["repository"]}/{upstream["commit"]}/{path}'

    def fetch() -> str:
        with urllib.request.urlopen(url, timeout=30) as response:
            return response.read().decode()
    return retry(fetch, url)


def image_digest(ref: str) -> str:
    if "@sha256:" in ref:
        return ref.split("@", 1)[1]
    output = retry(lambda: run(["docker", "buildx", "imagetools", "inspect", ref]), f"Inspecting {ref}")
    match = re.search(r"^Digest:\s+(sha256:[0-9a-f]{64})\s*$", output, re.M)
    if not match:
        raise SystemExit(f"{ref}: the registry returned no digest")
    return match.group(1)


def changes_build(path: str, version: str = "") -> bool:
    """Whether a change to this file can change a build of this upstream version.

    patches/v<major>/ only counts for its own major version, or when the
    version doesn't tell (a commit or a branch)."""
    series = SERIES.match(path)
    if series and "." in version and int(series[1]) != major(version):
        return False
    return not IGNORED.search(path)


def source_hash(version: str = "") -> str:
    rows = [r for r in run(["git", "ls-tree", "-r", "HEAD"]).splitlines()
            if changes_build(r.split("\t", 1)[1], version)]
    return hashlib.sha256("\n".join(rows).encode()).hexdigest()


def digest_of(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def published_labels(image: str) -> dict:
    """Labels of the published image, or {} when nothing is published yet."""
    def inspect() -> str:
        result = subprocess.run(["docker", "buildx", "imagetools", "inspect", image, "--format", "{{json .Image}}"],
                                capture_output=True, text=True, timeout=120)
        if result.returncode and "not found" not in result.stderr.lower():
            raise subprocess.SubprocessError(result.stderr.strip())
        return "" if result.returncode else result.stdout

    try:
        raw = retry(inspect, f"Reading {image}")
    except subprocess.SubprocessError as error:
        print(f"::warning::Can't read {image}, so this run treats it as not published yet: {error}")
        return {}
    data = json.loads(raw or "{}")
    if "config" not in data and data:  # multi-platform index: {platform: image}
        data = next(iter(data.values()))
    return (data.get("config") or {}).get("Labels") or {}


def decision(current: dict, previous: dict, event: str, refresh_days: int, now: dt.datetime,
             ref: str = "") -> list[str]:
    """Why this run should build; an empty list means it shouldn't.

    A scheduled or push run builds only when an input changed. So does a run by
    hand, unless --ref names what to build. The repositories that merge upstream
    into main always name the release they merged, so there a run by hand always
    builds."""
    reasons = []
    if event == "workflow_dispatch" and ref:
        reasons.append(f"manual run for {ref}")
    if not previous.get(f"{LABEL}.upstream.commit"):
        reasons.append("nothing published yet")
    else:
        for key, label in (("upstream", "upstream.commit"), ("bases", "inputs.bases"), ("source", "inputs.source")):
            if current[key] != previous.get(f"{LABEL}.{label}"):
                reasons.append(f"{key} changed")
        created = previous.get("org.opencontainers.image.created")
        if refresh_days and created:
            age = now - dt.datetime.fromisoformat(created.replace("Z", "+00:00"))
            if age >= dt.timedelta(days=refresh_days) - dt.timedelta(hours=12):
                reasons.append(f"image older than {refresh_days} days")
    return reasons


def write_outputs(values: dict) -> None:
    target = os.environ.get("GITHUB_OUTPUT")
    lines = []
    for key, value in values.items():
        if "\n" in str(value):
            lines.append(f"{key}<<EOF_{key}\n{value}\nEOF_{key}")
        else:
            lines.append(f"{key}={value}")
    if target:
        with open(target, "a") as out:
            out.write("\n".join(lines) + "\n")
    else:
        print("\n".join(lines))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=["resolve", "decide", "pin"])
    parser.add_argument("--ref", default="", help="build this tag, branch or commit instead")
    parser.add_argument("--image", help="published image to compare with, e.g. ghcr.io/owner/name:latest")
    parser.add_argument("--dockerfile", help="Dockerfile to pin (pin)")
    parser.add_argument("--state", default=os.path.join(os.environ.get("RUNNER_TEMP", "."), "upstream-state.json"))
    args = parser.parse_args()
    cfg = config()

    if args.action == "resolve":
        print(json.dumps(resolve(cfg, args.ref or None), indent=2))
        return 0

    if args.action == "pin":
        bases = json.loads(Path(args.state).read_text())["bases"]
        path = Path(args.dockerfile)
        text = path.read_text()
        for ref, digest in bases.items():
            if "@" not in ref:
                text = re.sub(rf"(?mi)^(\s*FROM\s+(?:--platform=\S+\s+)?){re.escape(ref)}(?=\s|$)",
                              lambda m: f"{m[1]}{ref}@{digest}", text)
        path.write_text(text)
        return 0

    upstream = resolve(cfg, args.ref or None)
    refs = sorted({ref for path in cfg["dockerfiles"] for ref in base_images(dockerfile_text(path, upstream))})
    bases = {ref: image_digest(ref) for ref in refs}
    current = {"upstream": upstream["commit"], "bases": digest_of(bases),
               "source": source_hash(upstream["version"])}
    previous = published_labels(args.image) if args.image else {}
    reasons = decision(current, previous, os.environ.get("GITHUB_EVENT_NAME", ""), cfg["refresh_days"],
                       dt.datetime.now(dt.timezone.utc), args.ref)
    Path(args.state).write_text(json.dumps({"upstream": upstream, "bases": bases}, indent=2) + "\n")
    labels = "\n".join([
        f'{LABEL}.upstream.repository={upstream["repository"]}',
        f'{LABEL}.upstream.ref={upstream["ref"]}',
        f'{LABEL}.upstream.commit={upstream["commit"]}',
        f'{LABEL}.inputs.bases={current["bases"]}',
        f'{LABEL}.inputs.source={current["source"]}',
    ])
    write_outputs({
        "build": str(bool(reasons)).lower(),
        "reasons": ", ".join(reasons) or "nothing changed",
        "ref": upstream["ref"],
        "commit": upstream["commit"],
        "version": upstream["version"],
        "url": upstream["url"],
        "previous_commit": previous.get(f"{LABEL}.upstream.commit", ""),
        "held": upstream["held"],
        "labels": labels,
    })
    print(f'Upstream {upstream["ref"]} ({upstream["commit"][:10]}): '
          f'{"build: " + ", ".join(reasons) if reasons else "nothing changed, no build"}', file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
