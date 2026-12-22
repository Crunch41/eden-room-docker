#!/usr/bin/env python3
"""Tests for scripts/issue.sh, scripts/retry.sh and patches.sh's download (no network).

gh is replaced by a small script that keeps issues in a directory.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASH = os.environ.get("BASH_PATH") or shutil.which("bash")

# Just enough of gh for issue.sh: issues are numbered JSON files in $GH_STATE.
FAKE_GH = r'''
import json, os, sys
from pathlib import Path
state, args = Path(os.environ["GH_STATE"]), sys.argv[1:]
opt = {a: args[i + 1] for i, a in enumerate(args[:-1]) if a.startswith("-")}
issues = {int(p.stem): json.loads(p.read_text(encoding="utf-8")) for p in state.glob("*.json")}
def save(n, issue): (state / f"{n}.json").write_text(json.dumps(issue), encoding="utf-8")
def body(): return opt["--body"] if "--body" in opt else Path(opt["--body-file"]).read_text(encoding="utf-8")
refused = state / "refused"
if refused.exists() and int(refused.read_text()) > 0:
    refused.write_text(str(int(refused.read_text()) - 1)); sys.exit("HTTP 502")
if args[0] == "api" and opt.get("--method") == "POST":
    if os.environ.get("GH_NO_ASSIGN"): sys.exit("HTTP 403")
    number = int([a for a in args if a.startswith("repos/")][0].split("/")[4]); issue = issues[number]
    issue["assignees"].append(opt["-f"].split("=")[1]); save(number, issue); sys.exit()
if args[0] == "api":
    if "started_at" in opt["--jq"]: print(os.environ["GH_STARTED"]); sys.exit()
    calls = state / "calls"; n = int(calls.read_text()) + 1 if calls.exists() else 1
    calls.write_text(str(n)); print("Publish" if n >= int(os.environ["GH_STEP_AFTER"]) else "")
    sys.exit()
verb = args[1]
if verb == "list":
    title = opt["--jq"].split('"')[1]
    hits = [n for n, i in issues.items() if i["title"] == title and (opt["--state"] == "all" or i["open"])]
    print(max(hits) if hits else "")
elif verb == "create":
    number = max(issues, default=0) + 1
    save(number, {"title": opt["--title"], "body": body(), "open": True, "comments": [], "assignees": []})
    print(f'https://github.com/{opt["--repo"]}/issues/{number}')
else:
    number = int(args[2]); issue = issues[number]
    if verb == "comment": issue["comments"].append(body())
    elif verb == "edit": issue["body"] = body()
    elif verb == "close": issue["open"] = False; issue["comments"].append(opt["--comment"])
    elif verb == "view": print(issue["body"])
    save(number, issue)
'''


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="shell-test-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.env = {**os.environ, "RETRY_WAITS": "0 0 0", "ISSUE_WAITS": "0 0 0"}

    def bash(self, *args, check=True, **env):
        done = subprocess.run([BASH, *map(str, args)], cwd=self.dir, env={**self.env, **env},
                              capture_output=True, text=True, encoding="utf-8")
        if check:
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done


class Issues(Case):
    def setUp(self):
        super().setUp()
        (self.dir / "state").mkdir()
        (self.dir / "bin").mkdir()
        (self.dir / "bin" / "fake_gh.py").write_text(FAKE_GH, encoding="utf-8")
        gh = self.dir / "bin" / "gh"
        gh.write_text(f'#!/usr/bin/env bash\nexec "{Path(sys.executable).as_posix()}" '
                      f'"{(self.dir / "bin" / "fake_gh.py").as_posix()}" "$@"\n', encoding="utf-8", newline="\n")
        gh.chmod(0o755)
        self.env.update(PATH=f'{self.dir / "bin"}{os.pathsep}{os.environ["PATH"]}', GH_STATE=str(self.dir / "state"),
                        GITHUB_REPOSITORY="o/r", GITHUB_RUN_ID="7", GH_STEP_AFTER="1")

    def issue(self, action, title, text, **env):
        body = self.dir / "body.md"
        body.write_text(text, encoding="utf-8", newline="\n")
        return self.bash(ROOT / "scripts" / "issue.sh", action, title,
                         text if action == "close" else body.as_posix(), **env)

    def issues(self):
        return [json.loads(p.read_text(encoding="utf-8")) for p in sorted((self.dir / "state").glob("*.json"))]

    def test_open_then_comment_then_close(self):
        self.issue("open", "Build failed", "first")
        self.issue("open", "Build failed", "second")
        self.issue("close", "Build failed", "Working again")
        self.issue("close", "Build failed", "nothing open: no effect")
        self.assertEqual(self.issues(), [{"title": "Build failed", "body": "first", "open": False,
                                          "comments": ["second", "Working again"], "assignees": ["o"]}])

    def test_every_new_issue_is_assigned_to_the_owner(self):
        for action in ("open", "update", "once"):
            self.issue(action, action, "text")
        self.assertEqual([i["assignees"] for i in self.issues()], [["o"]] * 3)

    def test_a_refused_assignment_keeps_the_issue_and_the_run(self):
        done = self.issue("open", "Build failed", "text", GH_NO_ASSIGN="1")
        self.assertEqual([(i["title"], i["assignees"]) for i in self.issues()], [("Build failed", [])])
        self.assertIn("::warning::https://github.com/o/r/issues/1 has no assignee", done.stdout)

    def test_a_refused_request_is_tried_again(self):
        for action, title in (("open", "Build failed"), ("close", "Build failed")):
            (self.dir / "state" / "refused").write_text("2")
            self.issue(action, title, "text")
        issue, = self.issues()
        self.assertEqual((issue["open"], issue["assignees"]), (False, ["o"]))

    def test_update_replaces_the_text_and_comments_only_on_new_findings(self):
        self.issue("update", "Review", "<!-- key: a -->\nbuild 1")
        self.issue("update", "Review", "<!-- key: a -->\nbuild 2")
        issue, = self.issues()
        self.assertEqual((issue["body"], issue["comments"]), ("<!-- key: a -->\nbuild 2", []))
        self.issue("update", "Review", "<!-- key: b -->\nbuild 3")
        issue, = self.issues()
        self.assertEqual(issue["body"], "<!-- key: b -->\nbuild 3")
        self.assertEqual(issue["comments"], ["The list above changed: https://github.com/o/r/actions/runs/7"])

    def test_once_stays_quiet_after_the_issue_is_closed(self):
        self.issue("once", "Version 5 is out", "text")
        self.issue("close", "Version 5 is out", "seen")
        self.issue("once", "Version 5 is out", "text")
        self.assertEqual(len(self.issues()), 1)

    def test_long_text_is_cut_to_what_github_accepts(self):
        self.issue("open", "Build failed", "é" * 50000)
        issue, = self.issues()
        self.assertLess(len(issue["body"]), 65536)
        self.assertIn("Cut here. The run has the rest: https://github.com/o/r/actions/runs/7", issue["body"])

    def test_failed_steps_waits_for_the_name(self):
        self.assertEqual(self.bash(ROOT / "scripts" / "issue.sh", "failed-steps", GH_STEP_AFTER="3").stdout.strip(),
                         "Publish")
        (self.dir / "state" / "calls").unlink()
        self.assertEqual(self.bash(ROOT / "scripts" / "issue.sh", "failed-steps", GH_STEP_AFTER="99").stdout.strip(),
                         "unknown")


    def test_a_run_that_lasted_to_its_limit_ran_out_of_time(self):
        script, now = ROOT / "scripts" / "issue.sh", int(time.time())
        for minutes, expected in ((60, 0), (10, 1)):  # stopped by hand after 10
            done = self.bash(script, "out-of-time", "60", check=False, GH_STARTED=str(now - minutes * 60))
            self.assertEqual(done.returncode, expected, done.stderr)
        self.assertEqual(self.bash(script, "out-of-time", "60", check=False, GH_STARTED="").returncode, 1)


class Retry(Case):
    def attempts(self, succeed_on):
        script = self.dir / "flaky.sh"
        script.write_text('echo x >> tries; [ "$(wc -l < tries)" -ge "$1" ] || exit 9\n', newline="\n")
        done = self.bash(ROOT / "scripts" / "retry.sh", "bash", script.as_posix(), succeed_on, check=False)
        return done.returncode, len((self.dir / "tries").read_text().split())

    def test_stops_at_the_first_success(self):
        self.assertEqual(self.attempts(3), (0, 3))

    def test_gives_up_with_the_commands_own_status(self):
        self.assertEqual(self.attempts(99), (9, 4))


@unittest.skipUnless((ROOT / "scripts" / "patches.sh").exists(), "this repository has no patches.sh")
class Fetch(Case):
    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.dir / "o" / "r.git", check=True, capture_output=True,
                              text=True, env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull}).stdout.strip()

    def test_gets_the_commit_and_reports_one_it_cannot_get(self):
        (self.dir / "o" / "r.git").mkdir(parents=True)
        (self.dir / "scripts").mkdir()
        shutil.copy(ROOT / "scripts" / "patches.sh", self.dir / "scripts")
        self.git("init", "-q", "-b", "main")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "x")
        commit = self.git("rev-parse", "HEAD")
        (self.dir / "upstream.json").write_text(json.dumps(
            {"forge": "file:///" + self.dir.as_posix().lstrip("/"), "repository": "o/r"}))
        self.bash("scripts/patches.sh", "fetch", commit, "up")
        self.assertTrue((self.dir / "up" / ".git").is_dir())
        missing = self.bash("scripts/patches.sh", "fetch", "f" * 40, "up", check=False)
        self.assertEqual(missing.returncode, 1)
        self.assertIn("::error::Can't get", missing.stdout)
        self.assertEqual(missing.stderr.count("trying again"), 3)


@unittest.skipUnless((ROOT / "scripts" / "patches.sh").exists(), "this repository has no patches.sh")
class PatchWork(Case):
    """prepare and export on a small upstream: a file with ten lines and two patches."""

    def setUp(self):
        super().setUp()
        self.env["GIT_CONFIG_GLOBAL"] = os.devnull
        self.upstream, self.work = self.dir / "o" / "r.git", self.dir / "work" / "upstream"
        self.upstream.mkdir(parents=True)
        (self.dir / "scripts").mkdir()
        (self.dir / "patches").mkdir()
        shutil.copy(ROOT / "scripts" / "patches.sh", self.dir / "scripts")
        # prepare asks upstream.py which commit to take.
        (self.dir / "scripts" / "upstream.py").write_text(
            "import json, subprocess, sys\n"
            "commit = subprocess.check_output(['git', '-C', 'o/r.git', 'rev-parse', 'HEAD'], text=True).strip()\n"
            "print(json.dumps({'repository': 'o/r', 'ref': sys.argv[-1], 'commit': commit}))\n", encoding="utf-8")
        (self.dir / "upstream.json").write_text(json.dumps(
            {"forge": "file:///" + self.dir.as_posix().lstrip("/"), "repository": "o/r"}), encoding="utf-8")
        self.git(self.upstream, "init", "-q", "-b", "main")
        self.commit(self.upstream, "lines.txt", "".join(f"line {n}\n" for n in range(10)), "Start")
        self.prepare()
        self.commit(self.work, "lines.txt", (self.work / "lines.txt").read_text() + "one\n", "Add one")
        self.commit(self.work, "two.txt", "two\n", "Add two")
        self.export()

    def git(self, where, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                               "-c", "core.autocrlf=false", *args], cwd=where, check=True, capture_output=True,
                              text=True, env=self.env).stdout.strip()

    def commit(self, where, name, text, message):
        (where / name).write_text(text, encoding="utf-8", newline="\n")
        self.git(where, "add", "-A")
        self.git(where, "commit", "-q", "-m", message)

    def prepare(self, **options):
        return self.bash("scripts/patches.sh", "prepare", **options)

    def export(self, **options):
        return self.bash("scripts/patches.sh", "export", **options)

    def patches(self):
        return {file.name: file.read_bytes() for file in (self.dir / "patches").iterdir()}

    def test_export_writes_one_file_per_commit(self):
        self.assertEqual(sorted(self.patches()), ["001-add-one.patch", "002-add-two.patch"])

    def test_prepare_starts_over_once_everything_is_exported(self):
        self.prepare()
        self.assertEqual(self.git(self.work, "log", "--format=%s", "refs/patches/base..HEAD"), "Add two\nAdd one")

    def test_prepare_takes_the_version_the_build_picks(self):
        (self.dir / "scripts" / "ci.py").write_text("print('v1.2.3')\n", encoding="utf-8")
        self.assertIn("Upstream: o/r v1.2.3", self.prepare().stdout)
        self.assertIn("Upstream: o/r v1.0.0", self.bash("scripts/patches.sh", "prepare", "v1.0.0").stdout)

    def test_prepare_keeps_a_commit_that_was_not_exported(self):
        self.commit(self.work, "three.txt", "three\n", "Add three")
        refused = self.prepare(check=False)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("weren't exported", refused.stderr)
        self.assertTrue((self.work / "three.txt").exists())
        self.export()
        self.prepare()
        self.assertTrue((self.work / "three.txt").exists())

    def test_prepare_keeps_a_stash_and_a_commit_on_another_branch(self):
        (self.work / "two.txt").write_text("later\n", encoding="utf-8", newline="\n")
        self.git(self.work, "stash")
        refused = self.prepare(check=False)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("it has a stash", refused.stderr)
        self.git(self.work, "stash", "drop")
        self.git(self.work, "switch", "-q", "-c", "idea")
        self.prepare()  # a branch without anything new is no reason to stop
        self.git(self.work, "switch", "-q", "-c", "idea")
        self.commit(self.work, "idea.txt", "idea\n", "Add an idea")
        self.git(self.work, "switch", "-q", "--detach", "refs/patches/saved")
        for command in (self.prepare, self.export, self.prepare):  # export writes what is checked out
            done = command(check=False)
            self.assertEqual(done.returncode, 0 if command == self.export else 1, done.stderr)
        self.assertIn("weren't exported", done.stderr)
        self.assertEqual(self.git(self.work, "show", "idea:idea.txt"), "idea")

    def test_prepare_stops_when_git_cannot_read_the_work(self):
        self.git(self.dir, "init", "-q", "-b", "main")  # the repository around work/upstream
        (self.dir / ".gitignore").write_text("*\n", encoding="utf-8")
        self.git(self.dir, "commit", "-q", "--allow-empty", "-m", "Outer")
        self.git(self.dir, "update-ref", "refs/remotes/origin/main", "HEAD")
        (self.work / ".git" / "HEAD").write_text("broken\n", encoding="utf-8")
        self.assertNotEqual(self.prepare(check=False).returncode, 0)
        self.assertTrue((self.work / "two.txt").exists())

    def test_prepare_and_export_stop_at_a_change_without_a_commit(self):
        (self.work / "two.txt").write_text("changed\n", encoding="utf-8")
        before = self.patches()
        for command in (self.prepare, self.export):
            refused = command(check=False)
            self.assertEqual(refused.returncode, 1)
            self.assertIn("aren't committed", refused.stderr)
        self.assertEqual((self.work / "two.txt").read_text(encoding="utf-8"), "changed\n")
        self.assertEqual(self.patches(), before)

    def test_a_half_applied_patch_is_not_exported(self):
        self.commit(self.upstream, "lines.txt", "".join(f"line {n}\n" for n in range(9)) + "other\n", "Change the end")
        before = self.patches()
        self.assertEqual(self.prepare(check=False).returncode, 1)
        for command in (self.prepare, self.export):
            refused = command(check=False)
            self.assertEqual(refused.returncode, 1)
            self.assertIn("half applied", refused.stderr)
        self.assertEqual(self.patches(), before)
        # Resolved, it can be exported.
        (self.work / "lines.txt").write_text("resolved\n", encoding="utf-8", newline="\n")
        self.git(self.work, "add", "-A")
        self.git(self.work, "am", "--continue")
        self.export()
        self.assertIn(b"+resolved", self.patches()["001-add-one.patch"])
        self.assertEqual(len(self.patches()), 2)

    def test_export_does_not_bring_older_patches_back(self):
        newer = self.dir / "patches" / "001-add-one.patch"
        newer.write_bytes(newer.read_bytes().replace(b"+one", b"+one and a half"))
        before = self.patches()
        refused = self.export(check=False)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("changed since work/upstream was prepared", refused.stderr)
        self.assertEqual(self.patches(), before)

    def test_export_without_commits_keeps_the_patches(self):
        before = self.patches()
        self.git(self.work, "reset", "-q", "--hard", "refs/patches/base")
        refused = self.export(check=False)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("no commits on top of upstream", refused.stderr)
        self.assertEqual(self.patches(), before)


if __name__ == "__main__":
    unittest.main()
