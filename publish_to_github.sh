#!/usr/bin/env bash
#
# publish_to_github.sh  --  upload the Cloudera sizing toolkit to GitHub
#
# Run from inside the unzipped cloudera-cluster-sizing folder:
#     ./publish_to_github.sh              (public repo)
#     ./publish_to_github.sh --private    (private repo)
#
set -e

REPO="Cloudera-Cluster-Sizing-Public-Private-Cloud"
VIS="--public"
[ "$1" = "--private" ] && VIS="--private"

echo "Step 1/5: Checking required tools..."
if ! command -v git >/dev/null; then
    echo "  git is not installed. Install it, then re-run:"
    echo "    macOS: brew install git | Ubuntu: sudo apt install git | Windows: winget install Git.Git"
    exit 1
fi
if ! command -v gh >/dev/null; then
    echo "  GitHub CLI (gh) is not installed. Install it, then re-run:"
    echo "    macOS: brew install gh | Ubuntu: sudo apt install gh | Windows: winget install GitHub.cli"
    exit 1
fi
echo "  OK"

echo "Step 2/5: Checking the three scripts are here..."
for f in cdp_private_cloud_audit.py cdp_public_cloud_audit.py cm_capacity_planner.py; do
    if [ ! -f "$f" ]; then
        echo "  $f not found. cd into the unzipped cloudera-cluster-sizing folder and re-run."
        exit 1
    fi
    echo "  found: $f"
done

echo "Step 3/5: Logging in to GitHub (browser window may open)..."
gh auth status >/dev/null 2>&1 || gh auth login
USER=$(gh api user --jq .login)
echo "  logged in as: $USER"

echo "Step 4/5: Committing files locally..."
[ -d .git ] || git init -q
git config user.name  >/dev/null 2>&1 || git config user.name  "$USER"
git config user.email >/dev/null 2>&1 || git config user.email "$USER@users.noreply.github.com"
git add -A
git commit -q -m "Cloudera cluster sizing toolkit" || echo "  (nothing new to commit)"
git branch -M main
echo "  files staged:"
git ls-files | sed 's/^/    /'

echo "Step 5/5: Creating repo and uploading..."
if gh repo view "$USER/$REPO" >/dev/null 2>&1; then
    echo "  repo already exists -- pushing updates"
    git remote get-url origin >/dev/null 2>&1 || git remote add origin "https://github.com/$USER/$REPO.git"
    git push -u origin main
else
    gh repo create "$REPO" $VIS --source=. --push \
        --description "Cloudera cluster sizing: private + public cloud audits and capacity planner"
fi

echo
echo "DONE. Verifying upload..."
gh api "repos/$USER/$REPO/contents" --jq '.[].name' | sed 's/^/    /'
echo
echo "Your repo: https://github.com/$USER/$REPO"
