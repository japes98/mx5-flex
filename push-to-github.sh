#!/usr/bin/env bash
# Create a PRIVATE GitHub repo under your account and push this toolkit.
#
# This is self-contained: it works whether or not the folder is already a git
# repo (the distributed .zip does NOT include .git/, so normally it isn't one).
#
# Prereqs on your Mac:
#   brew install gh git        # if you don't have them
#   gh auth login              # one-time GitHub sign-in
#
# Usage:
#   ./push-to-github.sh [repo-name]      # default repo name: mx5-flex
set -euo pipefail

REPO="${1:-mx5-flex}"
HERE="$(cd "$(dirname "$0")" && pwd)"
cd "$HERE"

# --- preflight -------------------------------------------------------------
for t in git gh; do
  command -v "$t" >/dev/null 2>&1 || { echo "error: '$t' not found. Install: brew install $t" >&2; exit 1; }
done
if ! gh auth status >/dev/null 2>&1; then
  echo "error: not signed in to GitHub. Run: gh auth login" >&2; exit 1
fi
# macOS ships git behind the Xcode CLT shim; make sure it's actually usable.
if ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  git version >/dev/null 2>&1 || { echo "error: git not usable (try: xcode-select --install)" >&2; exit 1; }
fi

# --- ensure a local repo with a commit ------------------------------------
if [ ! -d .git ]; then
  echo "• initializing git repo…"
  git init -q
  git symbolic-ref HEAD refs/heads/main 2>/dev/null || true
fi
# identity (only if unset) so commit won't fail on a fresh machine
git config user.name  >/dev/null 2>&1 || git config user.name  "mx5-flex"
git config user.email >/dev/null 2>&1 || git config user.email "hrflex@users.noreply.github.com"

git add -A
if ! git diff --cached --quiet 2>/dev/null; then
  git commit -q -m "mx5-flex toolkit snapshot"
  echo "• committed working tree"
else
  # nothing staged — make sure at least one commit exists
  git rev-parse HEAD >/dev/null 2>&1 || git commit -q --allow-empty -m "mx5-flex toolkit (initial)"
fi

# --- create (or reuse) the remote, then push ------------------------------
OWNER="$(gh api user -q .login)"
if gh repo view "$OWNER/$REPO" >/dev/null 2>&1; then
  echo "• repo '$OWNER/$REPO' already exists — checking it before pushing"
  # Only push to a repo that YOU own and that is PRIVATE. This prevents
  # accidentally publishing the toolkit to a public or someone-else's repo.
  INFO="$(gh repo view "$OWNER/$REPO" --json isPrivate,viewerPermission,owner 2>/dev/null)"
  IS_PRIVATE="$(printf '%s' "$INFO" | python3 -c 'import sys,json;d=json.load(sys.stdin);print(str(d.get("isPrivate")).lower())' 2>/dev/null || echo unknown)"
  OWNER_LOGIN="$(printf '%s' "$INFO" | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d.get("owner",{}).get("login",""))' 2>/dev/null || echo "")"
  PERM="$(printf '%s' "$INFO" | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d.get("viewerPermission",""))' 2>/dev/null || echo "")"
  if [ "$OWNER_LOGIN" != "$OWNER" ]; then
    echo "error: '$OWNER/$REPO' is owned by '$OWNER_LOGIN', not you. Refusing to push." >&2
    echo "       Pass a different name:  ./push-to-github.sh some-other-name" >&2
    exit 1
  fi
  if [ "$IS_PRIVATE" != "true" ]; then
    echo "error: '$OWNER/$REPO' is NOT private. Refusing to push by default." >&2
    echo "       This script only ever pushes to a PRIVATE repo you own, so you review the" >&2
    echo "       contents before anyone else can. Publishing is a deliberate, separate step:" >&2
    echo "       push privately first, review, then flip the repo to public in GitHub settings." >&2
    echo "       (Or push to a new private name:  ./push-to-github.sh some-other-name)" >&2
    exit 1
  fi
  if [ "$PERM" != "ADMIN" ] && [ "$PERM" != "WRITE" ]; then
    echo "error: you don't have write access to '$OWNER/$REPO' (permission: ${PERM:-none}). Refusing to push." >&2
    exit 1
  fi
  echo "• '$OWNER/$REPO' is private and yours — pushing"
  git remote remove origin 2>/dev/null || true
  git remote add origin "https://github.com/$OWNER/$REPO.git"
  BRANCH="$(git rev-parse --abbrev-ref HEAD)"
  git push -u origin "$BRANCH"
else
  echo "• creating private repo '$REPO' and pushing…"
  gh repo create "$REPO" --private --source=. --remote=origin --push \
    --description "Unofficial macOS/Linux toolkit that builds a HeadRush Flex Prime 5.2.0 hybrid firmware image for the HeadRush MX5 (RK3288) from your own official installers. At your own risk."
fi

echo "Done. View: $(gh repo view "$REPO" --json url -q .url)"
