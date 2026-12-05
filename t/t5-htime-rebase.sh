#!/bin/sh

test_description='rebase a range of commits onto another commit'

TEST_DIRECTORY=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
. "$TEST_DIRECTORY/test-lib.sh"
set -e
# Regression tests for htime_rebase(): the tool rebase-replays ONTO..HEAD on
# top of ONTO using "htime cherrypick" for each commit.
seq 1 20 > f
git add f
git commit -qm root
root=$(git rev-parse HEAD)

# B branch: edits line 2.
git checkout -qb bbranch "$root"
sed -i 's/^2$/2B/' f
git commit -qam B
# A lineage: an unrelated edit to line 6 and an inserted line, then commit A
# edits line 2 (conflicts with B), line 15 (applies cleanly) and adds file g
# (same setup as t3-cherrypick.sh).
git checkout -qb ahead "$root"
sed -i -e '1a\
1U' -e 's/^6$/6U/' f
git commit -qam U
sed -i -e 's/^2$/2A/' -e 's/^15$/15A/' f
echo newg > g
git add g
git commit -qam A

# Commits that do not conflict with the target replay like a regular rebase:
# one content-identical commit each, linearly on top of the target.
git checkout -qb work "$root"
sed -i 's/^19$/19C/' f
git commit -qam C
c=$(git rev-parse HEAD)
sed -i 's/^17$/17D/' f
git commit -qam D
d=$(git rev-parse HEAD)
$HAMMERTIME_DIR/htime.py rebase bbranch
test refs/heads/work = "$(git symbolic-ref HEAD)"
git merge-base --is-ancestor bbranch HEAD
test 2 = "$(git rev-list --count bbranch..HEAD)"
test "" = "$(git rev-list --merges bbranch..HEAD)"
# no commit has more than one parent
! git rev-list --parents bbranch..HEAD | grep -E ' [0-9a-f]{40} [0-9a-f]{40}'
# the rebased commits carry exactly the original diffs (patch-id, so that
# differing blob indices around B's edit do not matter)
test "$(git diff "$c^" "$c" | git patch-id --stable)" = \
	"$(git diff HEAD~2 HEAD~1 | git patch-id --stable)"
test "$(git diff "$d^" "$d" | git patch-id --stable)" = \
	"$(git diff HEAD~1 HEAD | git patch-id --stable)"
grep -q '^2B$' f
grep -q '^19C$' f
grep -q '^17D$' f
test "" = "$(git status --porcelain)"

# Rebase the conflicting lineage: the branch stays checked out under its name,
# the result is linear on top of the target, the final tree reproduces the old
# tip (conflicts are not resolved "towards B", the A-side changes win as in the
# original commits), and no file outside the originals' is touched.
git checkout -q ahead
tip=$(git rev-parse HEAD)
$HAMMERTIME_DIR/htime.py rebase bbranch
test refs/heads/ahead = "$(git symbolic-ref HEAD)"
test "$(git rev-parse ahead)" = "$(git rev-parse HEAD)"
git merge-base --is-ancestor bbranch HEAD
test "" = "$(git rev-list --merges bbranch..HEAD)"
! git rev-list --parents bbranch..HEAD | grep -E ' [0-9a-f]{40} [0-9a-f]{40}'
test "" = "$(git diff "$tip")"
test "" = "$(git status --porcelain)"
test "f g" = "$(git diff --name-only bbranch HEAD | sort | xargs)"

# Refuses to run with staged changes, leaving the branch where it was.
before=$(git rev-parse ahead)
echo x >> f
git add f
! $HAMMERTIME_DIR/htime.py rebase @~1 >/dev/null 2>&1
test "$before" = "$(git rev-parse ahead)"
git checkout -qf ahead

# An empty range simply fast-forwards the branch onto the target.
git checkout -qb emptyroot "$root"
$HAMMERTIME_DIR/htime.py rebase bbranch
test refs/heads/emptyroot = "$(git symbolic-ref HEAD)"
test "$(git rev-parse bbranch)" = "$(git rev-parse emptyroot)"

# From a detached HEAD the result is checked out detached and the branch
# pointed at by the target does not move.
git checkout -q --detach ahead
ahead_sha=$(git rev-parse ahead)
echo extra > e
git add e
git commit -qm E
$HAMMERTIME_DIR/htime.py rebase ahead
! git symbolic-ref -q HEAD
test "$ahead_sha" = "$(git rev-parse ahead)"
git merge-base --is-ancestor ahead HEAD
test 1 = "$(git rev-list --count ahead..HEAD)"
test extra = "$(git show HEAD:e)"
test "" = "$(git status --porcelain)"

test_done
