#!/usr/bin/env python3
"""Tests for scripts/upstream.py (no network)."""

import contextlib
import datetime as dt
import importlib.util
import io
import subprocess
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("upstream", Path(__file__).parent.parent / "scripts" / "upstream.py")
upstream = importlib.util.module_from_spec(spec)
spec.loader.exec_module(upstream)

NOW = dt.datetime(2026, 10, 17, 17, 0, tzinfo=dt.timezone.utc)
CURRENT = {"upstream": "a" * 40, "bases": "b", "source": "c"}
PUBLISHED = {
    "io.crunch41.upstream.commit": "a" * 40,
    "io.crunch41.inputs.bases": "b",
    "io.crunch41.inputs.source": "c",
    "org.opencontainers.image.created": "2026-10-16T17:00:00Z",
}


class Decision(unittest.TestCase):
    def test_unchanged_scheduled_run_skips(self):
        self.assertEqual(upstream.decision(CURRENT, PUBLISHED, "schedule", 0, NOW), [])

    def test_unchanged_push_and_manual_runs_skip(self):
        self.assertEqual(upstream.decision(CURRENT, PUBLISHED, "push", 0, NOW), [])
        self.assertEqual(upstream.decision(CURRENT, PUBLISHED, "workflow_dispatch", 0, NOW), [])

    def test_manual_run_with_a_ref_builds(self):
        self.assertEqual(upstream.decision(CURRENT, PUBLISHED, "workflow_dispatch", 0, NOW, "v1.2.3"),
                         ["manual run for v1.2.3"])
        self.assertEqual(upstream.decision(CURRENT, PUBLISHED, "push", 0, NOW, "v1.2.3"), [])

    def test_changed_source_builds_on_push(self):
        changed = dict(CURRENT, source="new")
        self.assertEqual(upstream.decision(changed, PUBLISHED, "push", 0, NOW), ["source changed"])

    def test_nothing_published_builds(self):
        self.assertEqual(upstream.decision(CURRENT, {}, "schedule", 0, NOW), ["nothing published yet"])

    def test_each_changed_input_is_a_reason(self):
        for key in CURRENT:
            changed = dict(CURRENT, **{key: "new"})
            self.assertEqual(upstream.decision(changed, PUBLISHED, "schedule", 0, NOW), [f"{key} changed"])

    def test_refresh_after_the_configured_age(self):
        old = dict(PUBLISHED, **{"org.opencontainers.image.created": "2026-10-10T17:30:00Z"})
        self.assertEqual(upstream.decision(CURRENT, old, "schedule", 7, NOW), ["image older than 7 days"])
        self.assertEqual(upstream.decision(CURRENT, PUBLISHED, "schedule", 7, NOW), [])
        self.assertEqual(upstream.decision(CURRENT, old, "schedule", 0, NOW), [])


class Dockerfiles(unittest.TestCase):
    def test_base_images_skip_stages_and_scratch(self):
        text = "FROM ubuntu:24.04 AS build\nFROM build AS test\nFROM --platform=linux/amd64 alpine:3\nFROM scratch\n"
        self.assertEqual(upstream.base_images(text), ["alpine:3", "ubuntu:24.04"])

    def test_build_arguments_in_from_are_refused(self):
        with self.assertRaises(SystemExit):
            upstream.base_images("FROM node:${NODE}\n")


def resolve_from(listed, ref=None, remote=lambda url, ref: "e" * 40, **cfg):
    """upstream.resolve with these releases and git refs instead of the network."""
    cfg = {"repository": "o/r", "url": "https://example.invalid/o/r.git", "track": "release",
           "prereleases": False, "forge": "https://github.com", **cfg}
    original = upstream.releases, upstream.ls_remote
    upstream.releases, upstream.ls_remote = (lambda _: listed), remote
    try:
        return upstream.resolve(cfg, ref)
    finally:
        upstream.releases, upstream.ls_remote = original


class Versions(unittest.TestCase):
    def test_versions_order_numerically(self):
        tags = ["v4.0.9.2244", "v4.0.20.3014", "v3.9.99", "1.18.5", "v2.0.1"]
        self.assertEqual(max(tags, key=upstream.version_key), "v4.0.20.3014")
        self.assertGreater(upstream.version_key("v2.0.1"), upstream.version_key("1.18.5"))

    def test_final_release_outranks_its_prereleases(self):
        order = ["v1.0.0-beta.9", "v1.0.0-rc.1", "v1.0.0-rc.2", "v1.0.0", "v1.0.1-rc.1"]
        self.assertEqual(sorted(reversed(order), key=upstream.version_key), order)

    def test_short_versions_equal_padded_ones(self):
        self.assertEqual(upstream.version_key("v2.2"), upstream.version_key("2.2.0"))

    def test_a_beta_that_is_not_marked_as_one_waits_for_the_finished_version(self):
        def newest(*tags, prereleases=False):
            return resolve_from([{"tag_name": tag} for tag in tags], prereleases=prereleases)["ref"]
        self.assertEqual(newest("v1.1.0-rc.2", "v1.1.0-beta3", "v1.0.0", "v1.0.0-rc.4"), "v1.0.0")
        self.assertEqual(newest("v1.0.0-beta29", "v1.0.0-rc.1"), "v1.0.0-rc.1")  # nothing finished yet
        self.assertEqual(newest("v1.1.0-rc.2", "v1.0.0", prereleases=True), "v1.1.0-rc.2")
        for finished in ("v2.0.1", "4.0.20.3014", "v1.10.6-2", "v3.0.0-hotfix", "previews-1.2"):
            self.assertFalse(upstream.UNFINISHED.search(finished), finished)

    def test_newest_version_wins_over_newest_published(self):
        listed = [
            {"tag_name": "1.18.5", "published_at": "2026-10-10T00:00:00Z"},
            {"tag_name": "v2.0.1", "published_at": "2026-09-01T00:00:00Z"},
            {"tag_name": "v2.1.0-beta.1", "published_at": "2026-10-12T00:00:00Z", "prerelease": True},
        ]
        self.assertEqual(resolve_from(listed)["ref"], "v2.0.1")


class Hold(unittest.TestCase):
    """"major" in upstream.json keeps a newer major version from being built."""

    def resolve(self, tags, **cfg):
        return resolve_from([{"tag_name": tag, "published_at": "2026-10-10T00:00:00Z"} for tag in tags], **cfg)

    def test_a_newer_major_is_held_and_named(self):
        got = self.resolve(["v5.0.1.4000", "v5.0.0.3999", "v4.0.21.3100", "v4.0.20.3014"], major=4)
        self.assertEqual((got["ref"], got["held"]), ("v4.0.21.3100", "v5.0.1.4000"))

    def test_nothing_is_held_without_a_newer_major(self):
        got = self.resolve(["v4.0.21.3100", "v4.0.20.3014"], major=4)
        self.assertEqual((got["ref"], got["held"]), ("v4.0.21.3100", ""))

    def test_raising_major_releases_the_hold(self):
        got = self.resolve(["v5.0.1.4000", "v4.0.21.3100"], major=5)
        self.assertEqual((got["ref"], got["held"]), ("v5.0.1.4000", ""))

    def test_without_major_the_newest_wins(self):
        got = self.resolve(["v5.0.1.4000", "v4.0.21.3100"])
        self.assertEqual((got["ref"], got["held"]), ("v5.0.1.4000", ""))

    def test_no_release_at_the_held_major_fails(self):
        with self.assertRaises(SystemExit):
            self.resolve(["v5.0.1.4000"], major=4)


class Retry(unittest.TestCase):
    def setUp(self):
        self.waits, upstream.RETRY_WAITS = upstream.RETRY_WAITS, (0, 0, 0)

    def tearDown(self):
        upstream.RETRY_WAITS = self.waits

    def attempts(self, error, failures):
        calls = []

        def action():
            calls.append(1)
            if len(calls) <= failures:
                raise error
            return "done"

        with contextlib.redirect_stderr(io.StringIO()):
            try:
                return upstream.retry(action, "test"), len(calls)
            except type(error):
                return "failed", len(calls)

    def test_tries_again_after_a_refused_request(self):
        refused = subprocess.CalledProcessError(128, ["git", "ls-remote"])
        self.assertEqual(self.attempts(refused, 2), ("done", 3))

    def test_gives_up_after_the_last_wait(self):
        self.assertEqual(self.attempts(OSError("connection reset"), 9), ("failed", 4))

    def test_not_found_and_a_missing_program_fail_at_once(self):
        missing = upstream.urllib.error.HTTPError("https://example.invalid", 404, "Not Found", None, None)
        self.assertEqual(self.attempts(missing, 9), ("failed", 1))
        self.assertEqual(self.attempts(FileNotFoundError("docker"), 9), ("failed", 1))


class Source(unittest.TestCase):
    def test_files_that_never_change_the_image(self):
        for path in ("README.md", "docs/a.png", "LICENSE", "LICENSE.txt", "patch-watch.json", "integrations/x/y.php",
                     "scripts/issue.sh", "scripts/patch-watch.py", "scripts/retry.sh", "scripts/shared.sha256",
                     "tests/test_upstream.py", "tests/image-checks.sh", "fork/tests/test_twitch.py"):
            self.assertFalse(upstream.changes_build(path), path)

    def test_files_that_may(self):
        for path in ("Dockerfile", "patches/001-x.patch", "scripts/upstream.py", "scripts/patches.sh", "upstream.json",
                     ".github/workflows/build.yml", "src/LICENSE.txt", "src/tests/x.py", "fork/changes.py"):
            self.assertTrue(upstream.changes_build(path), path)

    def test_patches_for_another_major_version_do_not_count(self):
        for path, version, counts in (("patches/v5/001-x.patch", "4.0.20.3014", False),
                                      ("patches/v5/001-x.patch", "5.0.1.4000", True),
                                      ("patches/v5/001-x.patch", "4a5b6c7d8e", True),  # a commit: can't tell
                                      ("patches/001-x.patch", "4.0.20.3014", True)):
            self.assertEqual(upstream.changes_build(path, version), counts, (path, version))


class Releases(unittest.TestCase):
    def test_reads_pages_until_a_short_page(self):
        calls = []

        def fake_api(url):
            calls.append(url)
            page = int(url.rsplit("page=", 1)[1])
            return [{"tag_name": f"v0.{page}.{i}"} for i in range(100 if page < 3 else 7)]

        original = upstream.api
        upstream.api = fake_api
        try:
            found = upstream.releases({"forge": "https://github.com", "repository": "o/r"})
        finally:
            upstream.api = original
        self.assertEqual((len(calls), len(found)), (3, 207))


class Resolve(unittest.TestCase):
    def test_a_commit_ref_needs_no_network(self):
        cfg = {"repository": "o/r", "url": "https://example.invalid/o/r.git", "track": "release"}
        result = upstream.resolve(cfg, "f" * 40)
        self.assertEqual((result["commit"], result["version"], result["held"]), ("f" * 40, "f" * 10, ""))

    def test_only_a_tag_names_the_image(self):
        found = {"refs/tags/v2.0.1": "a" * 40, "refs/heads/latest": "b" * 40, "refs/heads/master": "c" * 40}
        versions = {ref: resolve_from([], ref, remote=lambda url, name: found.get(name), branch="master")["version"]
                    for ref in ("v2.0.1", "latest", "master")}
        self.assertEqual(versions, {"v2.0.1": "2.0.1", "latest": "b" * 10, "master": "c" * 10})


if __name__ == "__main__":
    unittest.main()
