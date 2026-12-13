#!/usr/bin/env bash
# Publish a release for PRO: tag the newest commit on main and create the GitHub release.
# The nightly Deploy run then puts it on PRO, or right away with --now.
#
#   scripts/release.sh                 next minor version (v1.2.0 -> v1.3.0)
#   scripts/release.sh patch           v1.2.0 -> v1.2.1 (only fixes)
#   scripts/release.sh major           v1.2.0 -> v2.0.0
#   scripts/release.sh v1.4.0          this exact version
#
# Options:
#   --now        deploy to PRO right away instead of tonight
#   --dry-run    run the checks and show what would happen, change nothing
#   --yes        do not ask for confirmation
#   --skip-dev-check   release even if DEV does not run this commit (not recommended)
#
# Needs git and the GitHub CLI (gh), logged in. DEV's host is read from SIGNA_DEV_HOST
# (default signa-dev.arnedb.be).
set -euo pipefail

bump=minor now=false dry=false yes=false dev_check=true
for arg in "$@"; do
  case "$arg" in
    major|minor|patch) bump="$arg" ;;
    v[0-9]*.[0-9]*.[0-9]*) bump="$arg" ;;
    --now) now=true ;;
    --dry-run) dry=true ;;
    --yes|-y) yes=true ;;
    --skip-dev-check) dev_check=false ;;
    -h|--help) sed -n '2,19p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "Unknown argument: $arg (see --help)" >&2; exit 2 ;;
  esac
done

fail() { echo "✗ $*" >&2; exit 1; }
ok() { echo "✓ $*"; }

command -v gh >/dev/null || fail "Install the GitHub CLI (gh) and run 'gh auth login'."
cd "$(git rev-parse --show-toplevel)"

# 1. The commit: the newest main on GitHub, not whatever is checked out here.
git fetch --quiet origin main --tags
sha="$(git rev-parse origin/main)"
short="${sha:0:7}"

# 2. The version.
last="$(git tag -l 'v[0-9]*.[0-9]*.[0-9]*' --sort=-v:refname | head -1)"
last="${last:-v0.0.0}"
IFS=. read -r major minor patch <<<"${last#v}"
case "$bump" in
  major) version="v$((major + 1)).0.0" ;;
  minor) version="v$major.$((minor + 1)).0" ;;
  patch) version="v$major.$minor.$((patch + 1))" ;;
  *) version="$bump" ;;
esac
[[ "$version" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "Version must look like v1.2.3, not $version."
git rev-parse -q --verify "refs/tags/$version" >/dev/null && fail "$version already exists."
newest="$(printf '%s\n%s\n' "$last" "$version" | sort -V | tail -1)"
[ "$newest" = "$version" ] || fail "$version is older than the last release $last."

if [ "$last" != v0.0.0 ] && [ "$(git rev-parse "$last^{commit}")" = "$sha" ]; then
  fail "main ($short) is already released as $last. Nothing new to release."
fi

# 3. CI passed for this commit (the Deploy workflow checks this too, but fail early).
passed="$(gh api "repos/{owner}/{repo}/actions/workflows/ci.yml/runs?head_sha=$sha&status=success" \
  --jq .total_count)"
[ "$passed" != 0 ] || fail "CI has not passed for $short yet. Wait for it, or fix it first."
ok "CI passed for $short"

# 4. DEV runs this commit, so it was tried before it reaches students.
if $dev_check; then
  dev_host="${SIGNA_DEV_HOST:-signa-dev.arnedb.be}"
  health="$(curl -fsS --max-time 10 "https://$dev_host/api/v1/health" 2>/dev/null || true)"
  dev_sha="$(printf '%s' "$health" | sed -n 's/.*"release":"\([^"]*\)".*/\1/p')"
  if [ "$dev_sha" != "$sha" ]; then
    echo "✗ DEV ($dev_host) runs ${dev_sha:-nothing reachable}, not $short." >&2
    echo "  Wait for the DEV deploy of $short (approve it under Actions → Deploy if needed)," >&2
    echo "  try it on DEV, then run this again." >&2
    exit 1
  fi
  ok "DEV runs $short"
fi

# 5. Show what goes out and ask.
echo
echo "Release $version (last: $last) from main at $short"
if [ "$last" != v0.0.0 ]; then
  echo "Changes since $last:"
  git log --oneline --no-merges "$last..$sha" | sed 's/^/  /'
fi
echo
if $now; then
  echo "Then: deploy to PRO right away."
else
  echo "Then: PRO gets it tonight (01:30 UTC), or run: make deploy-pro REF=$version"
fi

if $dry; then
  echo; echo "Dry run: nothing was changed."; exit 0
fi
if ! $yes; then
  read -r -p "Publish $version? [y/N] " answer
  [[ "$answer" =~ ^[yY]$ ]] || { echo "Stopped. Nothing was changed."; exit 1; }
fi

# 6. Publish. GitHub creates the tag on the commit and writes the notes from merged PRs.
gh api "repos/{owner}/{repo}/releases" \
  -f tag_name="$version" -f target_commitish="$sha" -f name="$version" \
  -F generate_release_notes=true --jq .html_url
ok "Published $version"

if $now; then
  gh workflow run deploy.yml -f environment=pro -f ref="$version"
  ok "PRO deploy started. Follow it under Actions → Deploy (approve it if pro needs a reviewer)."
fi
