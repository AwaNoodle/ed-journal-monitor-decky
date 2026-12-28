#!/usr/bin/env bash
# Compare the recorded EDDN audit baseline with the upstream live branch.
# Writes a Markdown report and, when relevant files changed, an empty marker
# file. With --publish, creates or updates one GitHub tracking issue.
#
# Usage: check-eddn-schema-updates.sh [--publish] [schema-versions-path] [report-path] [changes-marker]
set -euo pipefail

PUBLISH=0
if [ "${1:-}" = "--publish" ]; then
  PUBLISH=1
  shift
fi

if [ "$#" -gt 3 ]; then
  echo "usage: $0 [--publish] [schema-versions-path] [report-path] [changes-marker]" >&2
  exit 2
fi

SCHEMA_VERSIONS=${1:-schema-versions.md}
REPORT=${2:-eddn-schema-audit.md}
CHANGES_MARKER=${3:-eddn-schema-changes.txt}
REPOSITORY=${EDDN_REPOSITORY:-https://github.com/EDCD/EDDN.git}
BRANCH=${EDDN_BRANCH:-live}
CLONE_DEPTH=${EDDN_CLONE_DEPTH:-50}
ISSUE_TITLE='EDDN schema updates detected'

if [ ! -f "$SCHEMA_VERSIONS" ]; then
  echo "error: schema versions file not found: $SCHEMA_VERSIONS" >&2
  exit 2
fi

BASELINE=$(awk -F'`' 'index($0, "- **Last audited commit**: `") == 1 { print $2; exit }' "$SCHEMA_VERSIONS")
if ! printf '%s' "$BASELINE" | grep -Eq '^[0-9a-fA-F]{7,40}$'; then
  echo "error: no valid last audited commit in $SCHEMA_VERSIONS" >&2
  exit 2
fi

case $CLONE_DEPTH in
  ''|0|*[!0-9]*)
    echo "error: EDDN_CLONE_DEPTH must be a positive integer" >&2
    exit 2
    ;;
esac

rm -f "$CHANGES_MARKER"
TMP_DIR=$(mktemp -d)
trap 'rm -rf "$TMP_DIR"' EXIT
UPSTREAM="$TMP_DIR/upstream"

git clone --quiet --depth "$CLONE_DEPTH" --branch "$BRANCH" --single-branch -- "$REPOSITORY" "$UPSTREAM"

baseline_is_ancestor() {
  git -C "$UPSTREAM" cat-file -e "${BASELINE}^{commit}" 2>/dev/null &&
    git -C "$UPSTREAM" merge-base --is-ancestor "$BASELINE" HEAD 2>/dev/null
}

# A shallow clone can omit the recorded baseline. Fetch the full branch before
# deciding that the baseline is invalid or unrelated to upstream HEAD.
if ! baseline_is_ancestor; then
  if [ "$(git -C "$UPSTREAM" rev-parse --is-shallow-repository)" = "true" ]; then
    git -C "$UPSTREAM" fetch --quiet --unshallow
  fi
fi

if ! baseline_is_ancestor; then
  echo "error: last audited commit $BASELINE is not an ancestor of $BRANCH HEAD" >&2
  exit 1
fi

HEAD_SHA=$(git -C "$UPSTREAM" rev-parse HEAD)
HEAD_SUBJECT=$(git -C "$UPSTREAM" log -1 --format=%s HEAD)
COMMITS=$(git -C "$UPSTREAM" log --format='%h %s' "${BASELINE}..HEAD" -- schemas/ docs/Developers.md)
CHANGED_FILES=$(git -C "$UPSTREAM" diff --no-renames --name-only "${BASELINE}..HEAD" -- schemas/ docs/Developers.md)

write_header() {
  {
    printf '<!-- eddn-schema-audit -->\n'
    printf '# EDDN schema audit\n\n'
    printf -- '- Baseline: `%s`\n' "$BASELINE"
    printf -- '- Upstream: `%s` - %s\n' "$HEAD_SHA" "$HEAD_SUBJECT"
    printf -- '- Branch: `%s`\n\n' "$BRANCH"
  } > "$REPORT"
}

emit_report() {
  cat "$REPORT"
  if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
    cat "$REPORT" >> "$GITHUB_STEP_SUMMARY"
  fi
}

publish_report() {
  if [ -z "${GH_TOKEN:-}" ] || [ -z "${GITHUB_REPOSITORY:-}" ]; then
    echo "error: --publish requires GH_TOKEN and GITHUB_REPOSITORY" >&2
    exit 2
  fi
  if ! command -v gh >/dev/null 2>&1; then
    echo "error: --publish requires the GitHub CLI (gh)" >&2
    exit 2
  fi

  existing=$(gh issue list \
    --repo "$GITHUB_REPOSITORY" \
    --state open \
    --limit 100 \
    --search "in:title \"$ISSUE_TITLE\"" \
    --json number,title \
    --jq ".[] | select(.title == \"$ISSUE_TITLE\") | .number" | sed -n '1p')

  if [ -n "$existing" ]; then
    gh issue edit "$existing" --repo "$GITHUB_REPOSITORY" --body-file "$REPORT"
    echo "Updated GitHub issue #$existing with the latest audit report"
  else
    gh issue create --repo "$GITHUB_REPOSITORY" --title "$ISSUE_TITLE" --body-file "$REPORT"
  fi
}

write_header
if [ -z "$COMMITS" ]; then
  printf 'No relevant changes to `schemas/` or `docs/Developers.md` since the baseline.\n' >> "$REPORT"
  emit_report
  exit 0
fi

{
  printf '## Commits\n\n```text\n%s\n```\n\n' "$COMMITS"
  printf '## Changed files\n\n```text\n%s\n```\n\n' "$CHANGED_FILES"
  printf '## Diffs\n\n'
} >> "$REPORT"

while IFS= read -r path; do
  [ -n "$path" ] || continue
  {
    printf '### `%s`\n\n```diff\n' "$path"
    git -C "$UPSTREAM" diff --no-renames "${BASELINE}..HEAD" -- "$path"
    printf '\n```\n\n'
  } >> "$REPORT"
done <<< "$CHANGED_FILES"

printf 'Review each changed JSON and README with the `checking-schema-updates` skill. Refresh the pinned fixtures and `schema-versions.md` after review.\n' >> "$REPORT"
: > "$CHANGES_MARKER"
emit_report

if [ "$PUBLISH" -eq 1 ]; then
  publish_report
fi
