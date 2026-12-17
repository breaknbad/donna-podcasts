#!/bin/bash
# Watch feed: rebuild watch/watch.json and publish it to GitHub Pages.
# Runs twice a day via LaunchAgent com.donna.watch-feed. Only ever commits the watch/ folder.
set -uo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
REPO="/Users/donna/donna-podcasts"
cd "$REPO" || exit 1
echo "=== Watch feed $(date '+%Y-%m-%d %H:%M') ==="

/usr/bin/python3 watch/build_watch.py || { echo "build failed"; exit 1; }

# Wait out any other podcast job that is mid-commit.
for i in $(seq 1 30); do [ -f .git/index.lock ] || break; sleep 10; done

git add watch/
if git diff --cached --quiet -- watch/; then
  echo "No changes to publish"; exit 0
fi
git commit -q -m "Update watch feed $(date '+%Y-%m-%d %H:%M')" -- watch/ || { echo "commit failed"; exit 1; }
if ! git push -q 2>&1; then
  echo "push rejected, rebasing on remote and retrying"
  git pull -q --rebase --autostash && git push -q 2>&1 || { echo "push failed"; exit 1; }
fi
echo "Published"
