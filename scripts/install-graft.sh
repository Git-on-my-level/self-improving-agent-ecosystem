#!/bin/sh
set -eu

# Fetch a graft pack without executing any of it. Unlike install-avo-lite.sh,
# --ref is required: imports must be reproducible, so a pack is always pinned.

repo=""
ref=""
prefix=""
subdir="."

usage() {
  echo "usage: $0 --repo URL --ref COMMIT_OR_TAG --prefix DIR [--subdir PATH]" >&2
  echo "Fetches the pack source at a pinned ref into DIR. Never executes pack content." >&2
  echo "After fetching, run scripts/graft-intake.py to validate and digest the pack." >&2
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --repo) [ "$#" -ge 2 ] || { usage; exit 2; }; repo=$2; shift 2 ;;
    --ref) [ "$#" -ge 2 ] || { usage; exit 2; }; ref=$2; shift 2 ;;
    --prefix) [ "$#" -ge 2 ] || { usage; exit 2; }; prefix=$2; shift 2 ;;
    --subdir) [ "$#" -ge 2 ] || { usage; exit 2; }; subdir=$2; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) usage; exit 2 ;;
  esac
done

[ -n "$repo" ] || { usage; exit 2; }
[ -n "$ref" ] || { echo "refusing to install without --ref: pack imports must be pinned" >&2; exit 2; }
[ -n "$prefix" ] || { usage; exit 2; }
case "$repo" in
  ext::*) echo "invalid --repo: ext:: remotes are forbidden" >&2; exit 2 ;;
esac
case "$ref" in
  -*) echo "invalid --ref: must not start with '-'" >&2; exit 2 ;;
  *:*|*[[:space:]]*) echo "invalid --ref: must be a commit, tag, or branch name" >&2; exit 2 ;;
esac
while [ "${prefix%/}" != "$prefix" ] && [ "$prefix" != "/" ]; do
  prefix=${prefix%/}
done
while [ "${subdir%/}" != "$subdir" ] && [ "$subdir" != "/" ]; do
  subdir=${subdir%/}
done
case "$subdir" in
  ""|/*|..|*/..|../*|*/../*|*\\*)
    echo "invalid --subdir: must be a relative path inside the repository" >&2
    exit 2
    ;;
esac

command -v git >/dev/null 2>&1 || { echo "git is required" >&2; exit 2; }
if [ -e "$prefix" ] || [ -L "$prefix" ]; then
  echo "refusing to overwrite existing path: $prefix" >&2
  exit 1
fi

parent=$(dirname -- "$prefix")
case "$parent" in
  -*) parent="./$parent" ;;
esac
mkdir -p -- "$parent"
tmp=$(mktemp -d "$parent/.graft-install.XXXXXX")
cleanup() {
  if [ -d "$tmp" ]; then
    chmod -R u+rwX "$tmp" 2>/dev/null || true
    rm -rf -- "$tmp"
  fi
}
trap cleanup 0 HUP INT TERM

git -c core.hooksPath=/dev/null -c core.fsmonitor=false -c submodule.recurse=false -c protocol.ext.allow=never \
  clone --filter=blob:none --no-checkout -- "$repo" "$tmp/repo"
if ! git -C "$tmp/repo" -c core.hooksPath=/dev/null -c core.fsmonitor=false -c submodule.recurse=false -c protocol.ext.allow=never \
  fetch --depth 1 origin -- "$ref"; then
  echo "unable to fetch requested graft ref: $ref" >&2
  exit 1
fi
git -C "$tmp/repo" -c core.hooksPath=/dev/null -c core.fsmonitor=false -c submodule.recurse=false -c protocol.ext.allow=never \
  checkout --detach FETCH_HEAD
actual=$(git -C "$tmp/repo" rev-parse HEAD)

case "$ref" in
  *[!0-9a-fA-F]*) ;;
  [0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F]*)
    ref_lc=$(printf '%s' "$ref" | tr 'A-F' 'a-f')
    case "$actual" in
      "$ref_lc"*) ;;
      *) echo "fetched commit $actual does not match requested $ref" >&2; exit 1 ;;
    esac
    ;;
esac

rm -rf -- "$tmp/repo/.git"

if [ -L "$tmp/repo/$subdir" ] || [ ! -d "$tmp/repo/$subdir" ] || [ ! -f "$tmp/repo/$subdir/graft.json" ] || [ -L "$tmp/repo/$subdir/graft.json" ]; then
  echo "no regular graft.json found under $subdir at revision $actual" >&2
  exit 1
fi

repo_real=$(CDPATH='' cd -- "$tmp/repo" && pwd -P)
subdir_real=$(CDPATH='' cd -- "$tmp/repo/$subdir" && pwd -P)
case "$subdir_real" in
  "$repo_real"|"$repo_real"/*) ;;
  *) echo "subdir escapes repository root: $subdir" >&2; exit 1 ;;
esac

mkdir -- "$tmp/stage"
# Copy declared pack content only: data files, never permissions, never hooks.
cp -RP -- "$tmp/repo/$subdir/." "$tmp/stage/"
find "$tmp/stage" -type f -exec chmod 644 {} +
find "$tmp/stage" -type d -exec chmod 755 {} +

mv -- "$tmp/stage" "$prefix"
rm -rf -- "$tmp"
trap - 0 HUP INT TERM

echo "Fetched graft pack source at $prefix"
echo "Source: $repo"
echo "Revision: $actual"
echo "Record this commit and the pack digest printed by scripts/graft-intake.py:"
echo "  python3 scripts/graft-intake.py --pack $prefix --out candidate.json"
echo "Inspect the artifacts before intake; nothing here has been executed."
