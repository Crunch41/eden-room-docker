#!/usr/bin/env bash
# CI issues, one open issue per title.
#   scripts/issue.sh open <title> <body-file>    open the issue, or comment on the open one
#   scripts/issue.sh update <title> <body-file>  open the issue, or replace the open one's text;
#                                                a changed "<!-- key: ... -->" line also adds a
#                                                one-line comment, so new content gets noticed
#   scripts/issue.sh once <title> <body-file>    open the issue, unless this title was ever used
#   scripts/issue.sh close <title> <comment>     close the open issue with a comment
#   scripts/issue.sh failed-steps                print the names of this run's failed steps, and of a
#                                                step it was stopped in
#   scripts/issue.sh out-of-time <minutes>       succeed when this run lasted that long. A run that
#                                                reaches its time limit counts as cancelled on GitHub,
#                                                like one that somebody stops
# A new issue is assigned to the repository's owner, so GitHub notifies them.
set -euo pipefail
action="${1:-}" title="${2:-}"
repo="${GITHUB_REPOSITORY:?}"
jobs="repos/$repo/actions/runs/${GITHUB_RUN_ID:-}/attempts/${GITHUB_RUN_ATTEMPT:-1}/jobs?per_page=100"

usage() { sed -n '3,13p' "$0" >&2; exit 2; }
gh() { bash "$(dirname "${BASH_SOURCE[0]}")/retry.sh" gh "$@"; }
run_url() { echo "${GITHUB_SERVER_URL:-https://github.com}/$repo/actions/runs/${GITHUB_RUN_ID:-}"; }

# The number of the newest issue with exactly this title, or nothing.
find_issue() {
  gh issue list --repo "$repo" --state "$1" --search "\"$title\" in:title" \
    --json number,title --jq "map(select(.title == \"$title\")) | .[0].number // empty"
}

# GitHub refuses issue text over 65536 characters.
fit() {
  local file="$1" cut
  if [ "$(wc -c < "$file")" -gt 60000 ]; then
    cut="$(mktemp)"
    { head -c 60000 "$file" | iconv -c -f utf-8 -t utf-8 || true; printf '\n```\n\nCut here. The run has the rest: %s\n' "$(run_url)"; } > "$cut"
    file="$cut"
  fi
  echo "$file"
}

key() { sed -n 's/^<!-- key: \(.*\) -->\r\{0,1\}$/\1/p' | head -n 1; }

case "$action" in
  open|update|once)
    [ $# -eq 3 ] || usage
    body="$(fit "$3")"
    if [ "$action" = once ]; then number="$(find_issue all)"; else number="$(find_issue open)"; fi
    if [ -z "$number" ]; then
      url="$(gh issue create --repo "$repo" --title "$title" --body-file "$body")"
      echo "$url"
      # A call of its own: a refused assignment must not repeat the issue or fail the run.
      gh api --silent --method POST "repos/$repo/issues/${url##*/}/assignees" -f "assignees[]=${repo%%/*}" \
        || echo "::warning::$url has no assignee, so GitHub notifies nobody"
    elif [ "$action" = open ]; then
      gh issue comment "$number" --repo "$repo" --body-file "$body"
    elif [ "$action" = update ]; then
      before="$(gh issue view "$number" --repo "$repo" --json body --jq .body | key)"
      gh issue edit "$number" --repo "$repo" --body-file "$body"
      if [ "$before" != "$(key < "$body")" ]; then
        gh issue comment "$number" --repo "$repo" --body "The list above changed: $(run_url)"
      fi
    fi ;;
  close)
    [ $# -eq 3 ] || usage
    number="$(find_issue open)"
    [ -z "$number" ] || gh issue close "$number" --repo "$repo" --comment "$3" ;;
  failed-steps)
    # A step that has just failed can take a few seconds to show up in the API.
    for wait in ${ISSUE_WAITS-2 5 10} ""; do
      names="$(command gh api "$jobs" --jq '[.jobs[].steps[]? | if .conclusion == "failure" then .name
        elif .conclusion == "cancelled" then .name + " (stopped)" else empty end] | join(", ")' 2>/dev/null || true)"
      if [ -n "$names" ] || [ -z "$wait" ]; then break; fi
      sleep "$wait"
    done
    echo "${names:-unknown}" ;;
  out-of-time)
    [ $# -eq 2 ] || usage
    started="$(gh api "$jobs" --jq '[.jobs[] | select(.status != "completed" and .started_at != null)
      | .started_at | fromdate] | min // empty')"
    # A minute less, because GitHub's clock and this one can differ.
    [ -n "$started" ] && [ $(($(date +%s) - started)) -ge $((($2 - 1) * 60)) ] ;;
  *) usage ;;
esac
