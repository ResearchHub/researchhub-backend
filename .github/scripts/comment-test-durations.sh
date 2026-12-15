#!/usr/bin/env bash
# Post the test durations comment on a pull request, or update the one this
# script posted before. The comment compares the run with the durations
# artifact of the newest push to main that has one, and is posted only when
# there is something to act on (see render_comment in
# src/utils/test_durations.py). An earlier comment is always brought up to date.
#
#   GH_TOKEN=... GITHUB_REPOSITORY=owner/name \
#     .github/scripts/comment-test-durations.sh PR_NUMBER DURATIONS_FILE
#
# The token needs actions: read (to find and download the artifact) and
# pull-requests: write (to comment).
set -euo pipefail

pr="$1"
durations="$2"
repo="${GITHUB_REPOSITORY:?}"
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
work="$(mktemp -d)"

if [ ! -f "$durations" ]; then
  echo "No durations at $durations (the tests did not finish); leaving the comment as it is."
  exit 0
fi

baseline=()
while read -r run sha; do
  if gh run download "$run" --repo "$repo" --name test-durations \
    --dir "$work/baseline" 2>/dev/null; then
    baseline=(--baseline "$work/baseline/test-durations.json" --baseline-ref "$sha")
    echo "Baseline: run $run on main at $sha"
    break
  fi
done < <(gh run list --repo "$repo" --workflow tests.yml --branch main \
  --event push --status completed --limit 10 --json databaseId,headSha \
  --jq '.[] | "\(.databaseId) \(.headSha)"')

# The marker is COMMENT_MARKER in src/utils/test_durations.py.
comment="$(gh api "repos/$repo/issues/$pr/comments" --paginate --jq '.[]
  | select(.user.login == "github-actions[bot]")
  | select(.body | startswith("<!-- test-durations -->"))
  | .id' | head -n 1)"
existing=()
[ -z "$comment" ] || existing=(--existing)

python3 "$root/src/utils/test_durations.py" comment "$durations" \
  ${baseline[@]+"${baseline[@]}"} ${existing[@]+"${existing[@]}"} \
  > "$work/comment.md"

if [ ! -s "$work/comment.md" ]; then
  echo "Nothing to report; not commenting."
elif [ -n "$comment" ]; then
  gh api --method PATCH "repos/$repo/issues/comments/$comment" \
    -F "body=@$work/comment.md" --jq .html_url
else
  gh api "repos/$repo/issues/$pr/comments" -F "body=@$work/comment.md" --jq .html_url
fi
