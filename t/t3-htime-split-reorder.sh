#!/bin/sh

test_description='split two commits that insert in the same place'

TEST_DIRECTORY=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
. "$TEST_DIRECTORY/test-lib.sh"
set -e

printf 'AAAA\nBBBB\nCCCC\nDDDD\nEND\n' > foo
git add foo
git commit -qm root
base=$(git rev-parse HEAD)

# First delete 2nd line (BBBB)
sed -i -e '/BBBB/d' foo
git commit -qam rm-BBBB
first=$(git rev-parse HEAD)

# Then delete 3rd line (CCCC)
sed -i -e '/CCCC/d' foo
git commit -qam rm-CCCC
second=$(git rev-parse HEAD)

# Expected: First a commit that deletes CCCC,
# then a commit that deletes BBBB.
$HAMMERTIME_DIR/htime.py split --first "$first" --second "$second" > /dev/null

# Insert CCCC again.
git revert -n $second
git commit -qam add-CCCC

# Then insert BBBB above CCCC.
git revert -n $first
git commit -qam add-BBBB

first=$(git rev-parse HEAD^)
second=$(git rev-parse HEAD)

# Expected: First a commit that inserts BBBB,
# then a commit that inserts CCCC below BBBB.
$HAMMERTIME_DIR/htime.py split --first "$first" --second "$second" > /dev/null

test_done
