#!/usr/bin/env bash
# Every non-merge commit in BASE..HEAD must carry "Signed-off-by: <author name> <author email>"
# (Developer Certificate of Origin, CONTRIBUTING.md). Bot commits are exempt.
# Usage: check_dco.sh <base sha> <head sha>
set -euo pipefail
base="$1"
head="$2"
missing=0
for sha in $(git rev-list --no-merges "${base}..${head}"); do
  email="$(git log -1 --format='%ae' "$sha")"
  case "$email" in *"[bot]@users.noreply.github.com") continue ;; esac
  author="$(git log -1 --format='%an <%ae>' "$sha")"
  if ! git log -1 --format='%(trailers:key=Signed-off-by,valueonly)' "$sha" \
      | sed 's/[[:space:]]*$//' | grep -qxF "$author"; then
    echo "::error::Commit ${sha:0:7} has no 'Signed-off-by: ${author}'. Sign off with 'git commit -s' (CONTRIBUTING.md)."
    missing=1
  fi
done
if [ "$missing" -eq 0 ]; then
  echo "Every commit is signed off."
fi
exit "$missing"
