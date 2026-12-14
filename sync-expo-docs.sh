#!/bin/sh
# Incremental sync of the Expo docs tree into this MCP mirror.
# Only docs/ is materialized; blobless shallow fetch keeps .git small.
# Incremental only: never clones, never deletes, never rsync --delete.
set -e
cd "$(dirname "$0")"

UPSTREAM=https://github.com/expo/expo.git
BRANCH=main

echo "fetching $UPSTREAM ($BRANCH, blobless) ..."
git fetch --depth=1 --filter=blob:none "$UPSTREAM" "$BRANCH"
NEW_COMMIT=$(git rev-parse FETCH_HEAD)

# Tree-level diff: needs no blobs, so nothing is downloaded just to compare.
DIFF=$(git diff-tree -r --name-status "HEAD:docs" "FETCH_HEAD:docs" || true)
if [ -z "$DIFF" ]; then
  echo "docs already up to date at $NEW_COMMIT"
  exit 0
fi

APPLY=$(printf '%s\n' "$DIFF" | grep -vc '^D' || true)
GONE=$(printf '%s\n' "$DIFF" | grep -c '^D' || true)

if [ "$APPLY" = 0 ]; then
  echo "nothing to apply at $NEW_COMMIT: upstream deleted $GONE file(s), kept locally by design"
  exit 0
fi

echo "syncing docs to $NEW_COMMIT ($APPLY added/modified, $GONE deleted upstream) ..."
git checkout FETCH_HEAD -- docs

echo "files: $(find docs -type f | wc -l | tr -d ' ')"
echo "size:  $(du -sh docs | cut -f1)"
echo "done. commit when you want: git add -A docs && git commit -m 'docs: sync expo docs to upstream main ($NEW_COMMIT)'"
