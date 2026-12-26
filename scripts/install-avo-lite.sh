#!/bin/sh
set -eu

repo="https://github.com/Git-on-my-level/avo-lite.git"
ref=""
prefix=".tools/avo-lite"

usage() {
  echo "usage: $0 [--prefix DIR] [--ref COMMIT_OR_TAG] [--repo URL]" >&2
  echo "Installs the latest default branch unless --ref pins a revision." >&2
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --prefix) [ "$#" -ge 2 ] || { usage; exit 2; }; prefix=$2; shift 2 ;;
    --ref) [ "$#" -ge 2 ] || { usage; exit 2; }; ref=$2; shift 2 ;;
    --repo) [ "$#" -ge 2 ] || { usage; exit 2; }; repo=$2; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) usage; exit 2 ;;
  esac
done

[ -n "$repo" ] || { usage; exit 2; }
[ -n "$prefix" ] || { usage; exit 2; }
case "$repo" in
  ext::*) echo "invalid --repo: ext:: remotes are forbidden" >&2; exit 2 ;;
esac
case "$ref" in
  "") ;;
  -*) echo "invalid --ref: must not start with '-'" >&2; exit 2 ;;
  *:*|*[[:space:]]*) echo "invalid --ref: must be a commit, tag, or branch name" >&2; exit 2 ;;
esac
while [ "${prefix%/}" != "$prefix" ] && [ "$prefix" != "/" ]; do
  prefix=${prefix%/}
done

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
tmp=$(mktemp -d "$parent/.avo-lite-install.XXXXXX")
cleanup() {
  if [ -d "$tmp" ]; then
    chmod -R u+rwX "$tmp" 2>/dev/null || true
    rm -rf -- "$tmp"
  fi
}
trap cleanup 0 HUP INT TERM

if [ -z "$ref" ]; then
  git -c core.hooksPath=/dev/null -c core.fsmonitor=false -c submodule.recurse=false -c protocol.ext.allow=never \
    clone --depth 1 -- "$repo" "$tmp/repo"
  source_desc="latest default branch ($(git -C "$tmp/repo" rev-parse --abbrev-ref HEAD))"
else
  git -c core.hooksPath=/dev/null -c core.fsmonitor=false -c submodule.recurse=false -c protocol.ext.allow=never \
    clone --filter=blob:none --no-checkout -- "$repo" "$tmp/repo"
  if ! git -C "$tmp/repo" -c core.hooksPath=/dev/null -c core.fsmonitor=false -c submodule.recurse=false -c protocol.ext.allow=never \
    fetch --depth 1 origin -- "$ref"; then
    echo "unable to fetch requested AVO-lite ref: $ref" >&2
    exit 1
  fi
  git -C "$tmp/repo" -c core.hooksPath=/dev/null -c core.fsmonitor=false -c submodule.recurse=false -c protocol.ext.allow=never \
    checkout --detach FETCH_HEAD
  source_desc="requested ref $ref"
fi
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

mv -- "$tmp/repo" "$prefix"
rmdir -- "$tmp"
trap - 0 HUP INT TERM

echo "Installed AVO-lite source at $prefix"
echo "Source: $source_desc"
echo "Revision: $actual"
echo "Record this commit; pass --ref $actual to reproduce this install."
echo "Inspect $prefix/README.md and $prefix/SKILL.md before execution."
echo "Then add $prefix/scripts to PATH explicitly."
