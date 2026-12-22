#!/usr/bin/env python3
"""Tests for scripts/patch-watch.py.

Everything runs against small local git repos, so the tests need no network
and don't depend on the machine's git configuration.

Run:  python3 tests/test_patch_watch.py
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile

_SCRIPT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir, "scripts", "patch-watch.py"))
spec = importlib.util.spec_from_file_location("patch_watch", _SCRIPT)
pw = importlib.util.module_from_spec(spec)
# dataclasses resolves annotations through sys.modules, so register first.
sys.modules["patch_watch"] = pw
spec.loader.exec_module(pw)

# Keep the tests independent of the machine's git settings and hooks; this
# environment is inherited by patch-watch's own git calls too.
os.environ.update({
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.invalid",
})

pw.RETRY_WAITS = (0, 0, 0)  # an upstream that can't be read is tried again without a pause

PASS, FAIL = [], []


def read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        PASS.append(name)
        print(f"  PASS  {name}")
    else:
        FAIL.append((name, detail))
        print(f"  FAIL  {name}  {detail}")


def git(args, cwd) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


def commit(repo, path, text, message) -> str:
    full = os.path.join(repo, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as fh:
        fh.write(text)
    git(["add", "-A"], repo)
    git(["commit", "-qm", message], repo)
    return git(["rev-parse", "HEAD"], repo)


def write_manifest(path, manifest):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh)


# ------------------------------------------------------------------- paths

def test_path_matching():
    print("\n[path matching]")
    check("exact file", pw.path_matches("src/net/socket.c", "src/net/socket.c"))
    check("dir prefix", pw.path_matches("src/net/socket.c", "src/net/"))
    check("dir without slash", pw.path_matches("src/net/socket.c", "src/net"))
    check("glob", pw.path_matches("src/Api/Foo.cs", "src/Api/*.cs"))
    check("basename glob", pw.path_matches("a/b/CustomFormat.cs", "CustomFormat.cs"))
    check("no false prefix", not pw.path_matches("src/net/socket_other.c", "src/net/socket.c"))
    check("unrelated", not pw.path_matches("docs/README.md", "src/"))
    check("leading ./ removed", pw.path_matches("./src/x.go", "src/x.go"))
    check("dot directory kept", pw.path_matches(".github/workflows/build.yml", ".github/"))
    check("dot directory not confused", not pw.path_matches("github/x", ".github/"))


# ---------------------------------------------------------------- keywords

def test_keyword_matching():
    print("\n[keyword matching]")
    hits = pw.keyword_hits("Fix upload throughput on slow sockets", ["upload", "throughput", "gui"])
    check("counts distinct hits", sorted(hits) == ["throughput", "upload"], str(hits))
    check("case insensitive", pw.keyword_hits("UPLOAD fixed", ["upload"]) == ["upload"])
    check("word boundary", pw.keyword_hits("preloader changes", ["load"]) == [])
    check("multiword phrase", pw.keyword_hits("the send buffer is pinned", ["send buffer"]) == ["send buffer"])
    check("no match", pw.keyword_hits("update translations", ["socket", "upload"]) == [])


# ---------------------------------------------------------------- evaluate

def test_threshold_behaviour():
    print("\n[threshold]")
    c = pw.Commit("a" * 40, "improve upload speed", "", [])
    two = [{"id": "p", "watch_keywords": ["upload", "socket"], "min_keyword_hits": 2}]
    check("one keyword is below the threshold", pw.evaluate(two, [c]) == [])
    c2 = pw.Commit("b" * 40, "improve upload socket speed", "", [])
    check("two keywords reach it", len(pw.evaluate(two, [c2])) == 1)
    one = [{"id": "p", "watch_keywords": ["upload"], "min_keyword_hits": 1}]
    check("min_keyword_hits=1 honoured", len(pw.evaluate(one, [c])) == 1)
    dropped = [{"id": "p", "disposition": "drop", "watch_keywords": ["upload"], "min_keyword_hits": 1}]
    check("disposition=drop is skipped", pw.evaluate(dropped, [c]) == [])
    pathp = [{"id": "p", "watch_paths": ["src/net/socket.c"]}]
    c3 = pw.Commit("c" * 40, "unrelated subject", "", ["src/net/socket.c"])
    check("a path hit alone is enough", len(pw.evaluate(pathp, [c3])) == 1)
    c4 = pw.Commit("d" * 40, "unrelated subject", "", ["docs/x.md"])
    check("no path hit, no keywords", pw.evaluate(pathp, [c4]) == [])


def test_reviewed_filter():
    print("\n[reviewed commits]")
    pathp = [{"id": "p", "watch_paths": ["src/x.go"]}]
    c = pw.Commit("e" * 40, "change x", "", ["src/x.go"])
    check("nothing left since the review", pw.evaluate(pathp, {"p": []}) == [])
    check("a commit since the review counts", len(pw.evaluate(pathp, {"p": [c]})) == 1)
    check("other patches' commits don't count", pw.evaluate(pathp, {"q": [c]}) == [])
    same, other = pw.Finding("p", c, "why", ["x"]), pw.Finding("q", c, "why", ["x"])
    check("the key ignores order", pw.findings_key([same, other]) == pw.findings_key([other, same]))
    check("the key changes with the findings", pw.findings_key([same]) != pw.findings_key([same, other]))


def test_ignore_paths():
    print("\n[ignore_paths]")
    patch = [{"id": "p", "watch_paths": ["src/i18n/locale/en.json", "src/real.ts"]}]
    noisy = pw.Commit("e" * 40, "chore: translations", "", ["src/i18n/locale/en.json"])
    check("ignored path does not fire", pw.evaluate(patch, [noisy], ["src/i18n/locale/*.json"]) == [])
    check("same commit fires without the ignore list", len(pw.evaluate(patch, [noisy])) == 1)
    mixed = pw.Commit("f" * 40, "feat", "", ["src/i18n/locale/en.json", "src/real.ts"])
    got = pw.evaluate(patch, [mixed], ["src/i18n/locale/*.json"])
    check("real path still fires next to an ignored one", len(got) == 1)
    check("ignored file left out of the evidence", got and "en.json" not in " ".join(got[0].matched))


def test_busy_paths():
    print("\n[busy_paths]")
    patch = [{"id": "p", "watch_paths": ["src/server.cpp", "src/clipboard/"], "busy_paths": ["src/server.cpp"],
              "watch_keywords": ["clipboard", "paste"], "min_keyword_hits": 2}]
    busy = pw.Commit("1" * 40, "add a calibration probe", "", ["src/server.cpp"])
    check("busy path alone does not fire", pw.evaluate(patch, [busy]) == [])
    hinted = pw.Commit("2" * 40, "fix clipboard request limits", "", ["src/server.cpp"])
    check("busy path with one keyword fires", len(pw.evaluate(patch, [hinted])) == 1)
    quiet = pw.Commit("3" * 40, "refactor", "", ["src/clipboard/x.h"])
    check("a quiet watched path still fires alone", len(pw.evaluate(patch, [quiet])) == 1)
    plain = [{k: v for k, v in patch[0].items() if k != "busy_paths"}]
    check("without busy_paths every watched path fires", len(pw.evaluate(plain, [busy])) == 1)


def test_coverage_check():
    print("\n[coverage check]")
    tmp = tempfile.mkdtemp(prefix="pw-cov-")
    try:
        pdir = os.path.join(tmp, "patches")
        os.makedirs(pdir)
        for n in ("001-alpha.patch", "002-beta.patch"):
            open(os.path.join(pdir, n), "w").close()
        check("complete manifest passes",
              pw.check_coverage({"patches": [{"id": "001-alpha"}, {"id": "002-beta"}]}, pdir) == 0)
        check("missing entry fails", pw.check_coverage({"patches": [{"id": "001-alpha"}]}, pdir) == 1)
        orphaned = {"patches": [{"id": "001-alpha"}, {"id": "002-beta"}, {"id": "003-ghost"}]}
        check("orphan entry warns but passes", pw.check_coverage(orphaned, pdir) == 0)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------- local repository

def test_end_to_end():
    print("\n[end to end, local repository]")
    tmp = tempfile.mkdtemp(prefix="pw-test-")
    try:
        up = os.path.join(tmp, "upstream")
        os.makedirs(up)
        git(["init", "-q", "-b", "main"], up)
        base = commit(up, "README.md", "base\n", "initial")
        commit(up, "docs.md", "docs\n", "Tidy the docs wording")
        reviewed = commit(up, "src/net/socket.c", "int a;\n", "Rework socket write notification")
        head = commit(up, "src/net/socket.c", "int b;\n", "Handle partial socket writes")

        mpath = os.path.join(tmp, "patch-watch.json")
        manifest = {
            "upstreams": {"main": {"url": up}},
            "patches": [
                {"id": "socket-patch", "disposition": "retain",
                 "watch_paths": ["src/net/socket.c"], "watch_keywords": []},
                {"id": "unrelated-patch", "disposition": "retain",
                 "watch_paths": ["gui/"], "watch_keywords": ["translation"]},
            ],
        }
        write_manifest(mpath, manifest)

        summary = os.path.join(tmp, "summary.md")
        findings = os.path.join(tmp, "findings.md")
        rc = pw.main(["--manifest", mpath, "--old", base, "--new", head,
                      "--work-dir", os.path.join(tmp, "mirror"),
                      "--summary-out", summary, "--findings-out", findings])
        text = read(summary)
        check("exit 0 in advisory mode", rc == 0, f"rc={rc}")
        check("flags the socket patch", "socket-patch" in text)
        check("does not flag the unrelated patch", "unrelated-patch" not in text.split("Last review per patch")[0])
        check("lists the upstream commits", "Tidy the docs wording" in text and "Handle partial socket writes" in text)
        check("writes the findings file", os.path.getsize(findings) > 0)
        check("report has no emoji", all(ord(ch) < 0x2190 for ch in text), "non-ASCII symbol in the report")

        manifest["patches"][0]["reviewed_against"] = reviewed[:9]
        write_manifest(mpath, manifest)
        s_rev = os.path.join(tmp, "s-reviewed.md")
        pw.main(["--manifest", mpath, "--old", base, "--new", head,
                 "--work-dir", os.path.join(tmp, "mirror"), "--summary-out", s_rev])
        text = read(s_rev).split("Last review per patch")[0]
        check("reviewed commit is not flagged again", "Rework socket write notification" not in text.split("### Patches to review")[-1].split("<details>")[0])
        check("a later commit is still flagged", "socket-patch" in text and "Handle partial socket writes" in text)

        s_later = os.path.join(tmp, "s-later.md")
        output = os.path.join(tmp, "output.txt")
        os.environ["GITHUB_OUTPUT"] = output
        try:
            for name, old in (("an unchanged upstream", head), ("no previous build", "")):
                pw.main(["--manifest", mpath, "--old", old, "--new", head, "--work-dir", os.path.join(tmp, "mirror"),
                         "--summary-out", s_later, "--findings-out", findings])
                check(f"an unreviewed commit stays flagged with {name}", "Handle partial socket writes" in read(findings))
        finally:
            del os.environ["GITHUB_OUTPUT"]
        check("findings output is true", read(output).count("findings=true") == 2, read(output))
        check("the findings start with their key", read(findings).startswith("<!-- key: "))

        manifest["patches"][0]["reviewed_against"] = head
        write_manifest(mpath, manifest)
        s_all = os.path.join(tmp, "s-all.md")
        pw.main(["--manifest", mpath, "--old", base, "--new", head,
                 "--work-dir", os.path.join(tmp, "mirror"), "--summary-out", s_all])
        check("reviewed against the new commit: no findings", "### No findings" in read(s_all))

        del manifest["patches"][0]["reviewed_against"]
        manifest["strict"] = True
        write_manifest(mpath, manifest)
        rc = pw.main(["--manifest", mpath, "--old", base, "--new", head,
                      "--work-dir", os.path.join(tmp, "mirror2"),
                      "--summary-out", os.path.join(tmp, "s2.md")])
        check("strict mode exits 1", rc == 1, f"rc={rc}")

        manifest["strict"] = False
        manifest["patches"] = [{"id": "quiet", "watch_paths": ["nothing/"], "watch_keywords": []}]
        write_manifest(mpath, manifest)
        s3 = os.path.join(tmp, "s3.md")
        rc = pw.main(["--manifest", mpath, "--old", base, "--new", head,
                      "--work-dir", os.path.join(tmp, "mirror3"), "--summary-out", s3])
        check("clean range exits 0", rc == 0)
        check("clean range says no findings", "### No findings" in read(s3))

        s4 = os.path.join(tmp, "s4.md")
        rc = pw.main(["--manifest", mpath, "--old", "f" * 40, "--new", head,
                      "--work-dir", os.path.join(tmp, "mirror4"), "--summary-out", s4])
        check("unknown commit exits 0", rc == 0, f"rc={rc}")
        check("unknown commit is explained", "Could not check this range" in read(s4))
        output = os.path.join(tmp, "output-unknown.txt")
        os.environ["GITHUB_OUTPUT"] = output
        try:
            pw.main(["--manifest", mpath, "--old", "f" * 40, "--new", head, "--work-dir", os.path.join(tmp, "mirror4"),
                     "--summary-out", s4, "--findings-out", findings])
        finally:
            del os.environ["GITHUB_OUTPUT"]
        check("unknown commit doesn't count as reviewed", "findings=unknown" in read(output))

        s5 = os.path.join(tmp, "s5.md")
        rc = pw.main(["--manifest", mpath, "--old", head, "--new", head,
                      "--work-dir", os.path.join(tmp, "mirror5"), "--summary-out", s5])
        check("same commit exits 0", rc == 0)
        check("same commit says unchanged", "unchanged" in read(s5))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_moved_files():
    print("\n[moved and deleted files]")
    tmp = tempfile.mkdtemp(prefix="pw-moved-")
    try:
        up = os.path.join(tmp, "upstream")
        os.makedirs(up)
        git(["init", "-q", "-b", "main"], up)
        for path in ("src/old.c", "src/busy.c", "lib/one.c", "docs/keep.md"):
            commit(up, path, f"int {len(path)};\n" * 20, f"Add {path}")
        reviewed = git(["rev-parse", "HEAD"], up)

        def move(old, new):
            os.makedirs(os.path.dirname(os.path.join(up, new)), exist_ok=True)
            git(["mv", old, new], up)
            git(["commit", "-qm", f"Move {old}"], up)
            return git(["rev-parse", "HEAD"], up)

        moved = move("src/old.c", "src/net/new.c")
        commit(up, "src/net/new.c", "int changed;\n", "Change the moved file")
        move("src/busy.c", "src/net/busy.c")
        head = move("lib/one.c", "src/one.c")
        patches = [
            {"id": "moved", "watch_paths": ["src/old.c", "docs/keep.md"], "reviewed_against": reviewed},
            {"id": "busy", "watch_paths": ["src/busy.c"], "busy_paths": ["src/busy.c"], "reviewed_against": reviewed},
            {"id": "folder", "watch_paths": ["lib/"], "reviewed_against": reviewed},
            {"id": "name-only", "watch_paths": ["one.c"], "reviewed_against": reviewed},
            {"id": "own-file", "watch_paths": ["src/ours.c"], "reviewed_against": reviewed},
            {"id": "dropped", "watch_paths": ["src/old.c"], "disposition": "drop", "reviewed_against": reviewed},
        ]

        def run(name, patches, new, old=reviewed):
            mpath, findings = os.path.join(tmp, "patch-watch.json"), os.path.join(tmp, f"{name}.md")
            write_manifest(mpath, {"upstreams": {"main": {"url": up}}, "patches": patches})
            output = os.environ["GITHUB_OUTPUT"] = os.path.join(tmp, f"{name}.out")
            try:
                pw.main(["--manifest", mpath, "--old", old, "--new", new, "--work-dir", os.path.join(tmp, "mirror"),
                         "--summary-out", os.path.join(tmp, "summary.md"), "--findings-out", findings])
            finally:
                del os.environ["GITHUB_OUTPUT"]
            return read(findings), read(output)

        text, output = run("moved", patches, head)
        gone = text.split("### Patches to review")[0]
        check("the commit that moves a watched file is flagged", f"| `moved` | `{moved[:9]}`" in text, text)
        check("a moved file is listed as gone", "| `moved` | `src/old.c` |" in gone, text)
        check("a file that is still there isn't", "docs/keep.md" not in gone)
        check("an emptied folder is gone", "| `folder` | `lib/` |" in gone)
        check("a bare file name still matches after a move", "`name-only`" not in gone)
        check("a file upstream never had isn't gone", "`own-file`" not in gone)
        check("a dropped patch isn't checked", "`dropped`" not in gone)
        check("both kinds are counted", "findings_count=6" in output, output)  # 3 commits, 3 paths

        text, output = run("busy", patches[1:2], head)
        check("a gone file counts without any other finding", "findings=true" in output and "### No findings" not in text)
        check("the key comes first", text.startswith("<!-- key: "))
        check("the key changes with what is gone", pw.findings_key([], [("p", "a")]) != pw.findings_key([], [("p", "b")]))
        check("the key stays the same when nothing is gone", pw.findings_key([], []) == pw.findings_key([]))

        fixed = [dict(patches[1], watch_paths=["src/net/busy.c"], reviewed_against=head)]
        check("a corrected path clears it", "findings=false" in run("fixed", fixed, head)[1])
        newer = [{"id": "newer", "watch_paths": ["src/net/new.c"], "reviewed_against": head}]
        check("a file from a newer review isn't gone in an older build",
              "findings=false" in run("newer", newer, reviewed)[1])

        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            text, output = run("typo", [dict(patches[0], reviewed_against="abc1234")], head)
        check("an unknown review point is reported and the last build used",
              "'moved' was reviewed against abc1234" in log.getvalue() and "src/old.c" in text)

        git(["checkout", "-q", "--orphan", "elsewhere"], up)
        foreign = commit(up, "src/foreign.c", "int f;\n", "Start somewhere else")
        git(["checkout", "-q", "main"], up)
        text, output = run("foreign", [dict(patches[1], id="foreign", watch_paths=["src/foreign.c", "docs/keep.md"],
                                            reviewed_against=foreign), patches[0]], head)
        check("a review of unrelated history doesn't hide the other patches",
              "| `moved` | `src/old.c` |" in text and f"| `moved` | `{moved[:9]}`" in text, output)
        check("and is compared with the reviewed files themselves",
              "| `foreign` | `src/foreign.c` |" in text and "| `foreign` | `docs/keep.md` |" not in text, text)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_upstream_is_tried_again():
    print("\n[retry]")
    calls, real = [], pw.run_git

    def refused_twice(args, cwd=None):
        calls.append(args[0])
        if len(calls) < 3:
            raise pw.Skip("refused")
        return ""
    pw.run_git = refused_twice
    try:
        pw.ensure_mirror("url", os.path.join(tempfile.gettempdir(), "pw-no-such-folder", "mirror"))
        check("a refused clone is tried again", calls == ["clone"] * 3, str(calls))
    finally:
        pw.run_git = real


def main():
    tests = [test_path_matching, test_keyword_matching, test_threshold_behaviour, test_reviewed_filter,
             test_ignore_paths, test_busy_paths, test_coverage_check, test_end_to_end, test_moved_files,
             test_upstream_is_tried_again]
    for test in tests:
        # patch-watch prints GitHub annotations (::error::, ::warning::) for the
        # cases these tests cause on purpose. Keep them out of the log; show a
        # failing test's output with the annotations defused.
        output, failures = io.StringIO(), len(FAIL)
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            test()
        if len(FAIL) > failures:
            print(output.getvalue().replace("::", ": :"))

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    for name, detail in FAIL:
        print(f"  FAILED: {name} {detail}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
