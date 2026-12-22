#!/usr/bin/env bash
# The patch series in patches/ is a set of `git format-patch` files, applied in
# filename order as commits on top of the upstream code (upstream.json). An
# upstream major version can have its own series in patches/v<major>/ (say
# patches/v5/ for Sonarr 5), used instead of patches/ when it holds patches;
# the major version comes from the nearest upstream tag.
#
#   scripts/patches.sh fetch <commit> <dir>  clone upstream at <commit> into <dir>
#   scripts/patches.sh apply <dir>           apply every patch to <dir> as a commit
#   scripts/patches.sh prepare [ref]         fetch upstream (upstream.json, or ref) into
#                                            work/upstream and apply the patches, ready to edit
#   scripts/patches.sh export                write work/upstream's commits back to patches/
#
# Changing a patch: run prepare, then edit work/upstream with ordinary git (amend
# or fix up the commit that owns the change, or add a commit for a new patch),
# run export, review `git diff patches/` and commit. One commit = one patch; the
# commit subject becomes the file name. export writes to patches/v<major>/ when
# that directory exists, so a new major's series starts with mkdir.
#
# prepare stops when work/upstream holds something export hasn't written yet: a
# change without a commit, a commit on any branch, or a stash. export stops when
# patches/ changed after prepare, because it would bring the older patches back,
# and it leaves patches/ alone until the new files exist.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PATCHES="$ROOT/patches"
WORK="$ROOT/work/upstream"
export GIT_CEILING_DIRECTORIES="$ROOT/work"  # a damaged work/upstream isn't this repository
IDENTITY=(-c user.name=Crunch41 -c user.email=70764418+Crunch41@users.noreply.github.com)

py() { if python3 -c '' 2>/dev/null; then python3 "$@"; else python "$@"; fi; }
upstream_url() { (cd "$ROOT" && py -c 'import json; c=json.load(open("upstream.json")); print(c.get("forge","https://github.com").rstrip("/")+"/"+c["repository"]+".git")'); }

# The upstream major version checked out in <dir>, from its nearest tag (v5.0.0.2997 -> 5).
major() { git -C "$1" describe --tags --abbrev=0 refs/patches/base 2>/dev/null | sed -nE 's/^[^0-9]*([0-9]+)\..*/\1/p'; }

# The series for <dir>: patches/v<major>/ when it exists (and, for apply, holds
# patches), otherwise patches/.
series() {
  local dir="$1" need_patches="${2:-}" m
  m="$(major "$dir")"
  if [[ -n "$m" && -d "$PATCHES/v$m" ]] && { [[ -z "$need_patches" ]] || compgen -G "$PATCHES/v$m/*.patch" > /dev/null; }; then
    echo "$PATCHES/v$m"
  else
    echo "$PATCHES"
  fi
}

# The patch files as they are now, as one hash.
patches_hash() { { cd "$ROOT" && find patches -name '*.patch' -exec sha256sum {} + 2>/dev/null || true; } | LC_ALL=C sort | sha256sum; }

# After prepare and export, work/upstream and patches/ hold the same thing.
mark_saved() { git -C "$WORK" update-ref refs/patches/saved HEAD; patches_hash > "$WORK/.git/patches-saved"; }

# Why work/upstream can't be thrown away or exported; nothing when it can.
unfinished() {
  local changes
  changes="$(git -C "$WORK" status --porcelain)" || return 1
  if [[ -d "$WORK/.git/rebase-apply" || -d "$WORK/.git/rebase-merge" ]]; then
    echo "a patch is half applied (git -C work/upstream am --continue, or --abort)"
  elif [[ -n "$changes" ]]; then
    echo "it has changes that aren't committed (git -C work/upstream status)"
  fi
}

# Why work/upstream can't be thrown away although nothing in it is half done:
# export writes the commits that are checked out, not a stash or another branch.
unexported() {
  local stashes commits
  stashes="$(git -C "$WORK" stash list)" || return 1
  # On any branch, and neither upstream's nor in the last export.
  commits="$(git -C "$WORK" rev-list HEAD --branches --not --remotes \
    $(git -C "$WORK" for-each-ref --format='%(refname)' refs/patches))" || return 1
  if [[ -n "$stashes" ]]; then
    echo "it has a stash (git -C work/upstream stash list)"
  elif [[ -n "$commits" ]]; then
    echo "it has commits that weren't exported (git -C work/upstream log --branches HEAD --not --remotes)"
  fi
}

fetch() {
  local commit="$1" dir="$2" url wait
  url="$(upstream_url)"
  # Upstream's server can refuse a request now and then, so try a few times.
  for wait in ${RETRY_WAITS-5 20 60} ""; do
    rm -rf "$dir"
    # A blob-less clone downloads file contents only when needed, which keeps the
    # clone small while still giving `git am -3` the blobs a 3-way merge needs.
    if git clone -q --filter=blob:none --no-checkout "$url" "$dir" \
        && git -C "$dir" -c advice.detachedHead=false checkout -q "$commit"; then
      git -C "$dir" update-ref refs/patches/base HEAD
      return 0
    fi
    [[ -n "$wait" ]] || { echo "::error::Can't get $commit from $url"; return 1; }
    echo "Getting $url failed; trying again in $wait s" >&2
    sleep "$wait"
  done
}

apply() {
  # One `git am` over the whole series: on a conflict it stops at the failing
  # patch, and `git am --continue` carries on with the rest after a fix.
  local dir="$1" report="${PATCH_REPORT:-}" patches source
  shopt -s nullglob
  git -C "$dir" update-ref refs/patches/base HEAD
  source="$(series "$dir" with-patches)"
  patches=("$source"/*.patch)
  [[ ${#patches[@]} -gt 0 ]] || { echo "No patches."; return 0; }
  local err
  if err="$(git -C "$dir" "${IDENTITY[@]}" am -3 --quiet "${patches[@]}" 2>&1)"; then
    echo "Applied ${#patches[@]} patches from ${source#"$ROOT"/} to upstream $(git -C "$dir" rev-parse --short=10 refs/patches/base)."
    return 0
  fi
  local index name conflicts
  index="$(cat "$(git -C "$dir" rev-parse --absolute-git-dir)/rebase-apply/next" 2>/dev/null || echo 1)"
  name="$(basename "${patches[$((index - 1))]}")"
  conflicts="$(git -C "$dir" diff --name-only --diff-filter=U)"
  name="${source#"$ROOT"/}/$name"
  echo "::error::$name no longer applies to upstream $(git -C "$dir" rev-parse --short=10 refs/patches/base)"
  {
    echo "### \`$name\` no longer applies"
    echo
    echo "Upstream changed code this patch edits. Files with conflicts:"
    echo
    printf -- '- `%s`\n' ${conflicts:-"(none)"}
    echo
    echo "git am said:"
    echo
    echo '```'
    printf '%s\n' "$err" | grep -v '^hint:' | tail -n 20
    echo '```'
    echo
    echo "<details><summary>Conflicts</summary>"
    echo
    echo '```diff'
    git -C "$dir" diff | head -c 60000
    echo '```'
    echo "</details>"
    echo
    echo "To fix: \`scripts/patches.sh prepare\` stops at this patch; resolve it in \`work/upstream\`,"
    echo "run \`git -C work/upstream am --continue\`, then \`scripts/patches.sh export\` and commit."
  } | tee ${report:+"$report"}
  [[ -n "${KEEP_CONFLICT:-}" ]] || git -C "$dir" "${IDENTITY[@]}" am --abort
  return 1
}

prepare() {
  local ref="${1:-}" upstream commit why
  if [[ -d "$WORK/.git" ]]; then
    # Also stops when git can't tell.
    why="$(unfinished)"
    [[ -n "$why" ]] || why="$(unexported)"
    if [[ -n "$why" ]]; then
      echo "prepare would throw away work/upstream, but $why." >&2
      echo "Finish and export it, or delete work/upstream if you don't need it." >&2
      return 1
    fi
  fi
  # Veyra's build picks the newest release that ships the package it needs (ci.py).
  [[ -n "$ref" || ! -f "$ROOT/scripts/ci.py" ]] || ref="$(cd "$ROOT" && py scripts/ci.py pick | tr -d '\r')"
  upstream="$(cd "$ROOT" && py scripts/upstream.py resolve ${ref:+--ref "$ref"})"
  commit="$(printf '%s' "$upstream" | py -c 'import json,sys; print(json.load(sys.stdin)["commit"])')"
  echo "Upstream: $(printf '%s' "$upstream" | py -c 'import json,sys; u=json.load(sys.stdin); print(u["repository"], u["ref"])')"
  fetch "$commit" "$WORK"
  KEEP_CONFLICT=1 apply "$WORK" || { echo "Resolve the conflicts in work/upstream, then: git -C work/upstream am --continue" >&2; patches_hash > "$WORK/.git/patches-saved"; return 1; }
  mark_saved
  echo "Ready: edit work/upstream, then run scripts/patches.sh export"
}

export_patches() {
  [[ -d "$WORK/.git" ]] || { echo "Run scripts/patches.sh prepare first." >&2; exit 1; }
  local tmp n=0 file subject target why
  why="$(unfinished)"
  [[ -z "$why" ]] || { echo "Nothing exported: $why." >&2; exit 1; }
  if [[ "$(cat "$WORK/.git/patches-saved" 2>/dev/null)" != "$(patches_hash)" ]]; then
    echo "Nothing exported: patches/ changed since work/upstream was prepared, so this would undo that change." >&2
    echo "Move work/upstream aside, run scripts/patches.sh prepare, and bring your commits over." >&2
    exit 1
  fi
  target="$(series "$WORK")"
  tmp="$(mktemp -d)"
  git -C "$WORK" format-patch -q --full-index --zero-commit --no-signature --no-numbered \
    -o "$tmp" refs/patches/base..HEAD
  compgen -G "$tmp/*.patch" > /dev/null || { rm -rf "$tmp"; echo "Nothing exported: work/upstream has no commits on top of upstream." >&2; exit 1; }
  mkdir "$tmp/new"
  for file in "$tmp"/*.patch; do
    n=$((n + 1))
    # File name: number plus the commit subject, cut at a word boundary.
    subject="$(sed -n 's/^Subject: \[PATCH\] //p' "$file" | head -1 | tr '[:upper:]' '[:lower:]' \
      | sed -E 's/[^a-z0-9]+/-/g; s/^-+|-+$//g')"
    if (( ${#subject} > 50 )); then subject="${subject:0:50}"; subject="${subject%-*}"; fi
    mv "$file" "$tmp/new/$(printf '%03d' "$n")-$subject.patch"
  done
  mkdir -p "$target"
  rm -f "$target"/*.patch
  mv "$tmp/new"/*.patch "$target/"
  rm -rf "$tmp"
  mark_saved
  echo "Exported $n patches to ${target#"$ROOT"/}. Patch ids in patch-watch.json must match the file names:"
  ls "$target"
}

case "${1:-}" in
  fetch) fetch "$2" "$3" ;;
  apply) apply "$2" ;;
  prepare) prepare "${2:-}" ;;
  export) export_patches ;;
  *) sed -n '2,24p' "$0"; exit 2 ;;
esac
