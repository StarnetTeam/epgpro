#!/usr/bin/env bash
set -e
git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
for p in output data; do if [ -d "$p" ]; then git add "$p"; fi; done
if git diff --cached --quiet; then exit 0; fi
git commit -m "$1 $(date -u +%F)"
git pull --rebase
git push
