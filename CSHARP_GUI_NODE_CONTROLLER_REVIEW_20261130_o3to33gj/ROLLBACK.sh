#!/bin/sh
set -eu
if [ "$#" -ne 1 ]; then printf 'Usage: %s TARGET_COPY\n' "$0" >&2; exit 2; fi
DIR=$(CDPATH= cd "$(dirname "$0")" && pwd)
BASE="$DIR/BASELINE.md"
[ -f "$BASE" ] || { printf 'Missing sibling BASELINE.md\n' >&2; exit 3; }
[ -f "$1" ] || { printf 'Target copy must already exist\n' >&2; exit 4; }
if [ "$BASE" -ef "$1" ]; then printf 'Refusing to overwrite baseline\n' >&2; exit 5; fi
cp "$BASE" "$1"
cmp "$BASE" "$1"
printf 'Restored pristine bytes\n'
