#!/bin/sh

test_description='cherry-pick one commit on top of another with hunk splitting'

TEST_DIRECTORY=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
. "$TEST_DIRECTORY/test-lib.sh"
set -e
# Regression tests for cherrypick_prepare()/cherrypick_apply(): cherry-pick A
# on top of B where the two lineages edit the same file, so some hunks of A
# apply cleanly on top of B and others conflict.
seq 1 20 > f
git add f
git commit -qm root
root=$(git rev-parse HEAD)

# B branch: edits line 2.
git checkout -qb bbranch "$root"
sed -i 's/^2$/2B/' f
git commit -qam B
# A lineage: an unrelated edit to line 6 and an inserted line (the "unrelated"
# diff B..A^), then commit A edits line 2 (conflicts with B), line 15
# (applies cleanly) and adds file g (applies cleanly).
git checkout -qb ahead "$root"
sed -i -e '1a\
1U' -e 's/^6$/6U/' f
git commit -qam U
sed -i -e 's/^2$/2A/' -e 's/^15$/15A/' f
echo newg > g
git add g
git commit -qam A
# The output is a single "git cherry-pick" command line naming up to three new
# commits, stacked on top of B: the clean commit (the part of A that applies on
# top of B), a "Revert unrelated changes" commit (the unrelated B..A^ hunks
# that collide with A, undone so A's hunks can land) and a "Conflicts" commit
# (A's leftover hunks, applied on top of the previous two -- so cherry-picking
# it is what produces a conflict to resolve).
out=$($HAMMERTIME_DIR/htime.py cherrypick @ --onto bbranch)
printf '%s\n' "$out" | grep -q '^git cherry-pick [0-9a-f]\{40\} [0-9a-f]\{40\} [0-9a-f]\{40\}$'
pickclean=$(printf '%s\n' "$out" | awk '{print $3}')
pickrevert=$(printf '%s\n' "$out" | awk '{print $4}')
pickconflict=$(printf '%s\n' "$out" | awk '{print $5}')
# The clean commit sits directly on top of B and holds B's edit and A's clean hunks,
# but neither A's conflicting edit nor any of the unrelated B..A^ changes.
test "$(git rev-parse "$pickclean^")" = "$(git rev-parse bbranch)"
git cat-file -p "$pickclean:f" > cleanfile
grep -q '^2B$' cleanfile
grep -q '^15A$' cleanfile
! grep -q '^2A$' cleanfile
! grep -q '^1U$' cleanfile
! grep -q '^6U$' cleanfile
test newg = "$(git cat-file -p "$pickclean:g")"
# The "Revert unrelated changes" commit undoes B's conflicting line-2 edit
# (so the unrelated 1U insertion, which is glued to it, is restored),
# keeps A's clean hunks, and still does not carry the independent 6U change
# nor A's conflicting edit.
test 'Revert unrelated changes' = "$(git log -1 --format=%s "$pickrevert")"
git cat-file -p "$pickrevert:f" > revertfile
grep -q '^1U$' revertfile
grep -q '^15A$' revertfile
! grep -q '^2B$' revertfile
! grep -q '^2A$' revertfile
! grep -q '^6U$' revertfile
# The "Conflicts" commit finally applies A's conflicting edit on top.
test Conflicts = "$(git log -1 --format=%s "$pickconflict")"
git cat-file -p "$pickconflict:f" > confile
grep -q '^2A$' confile
grep -q '^1U$' confile
grep -q '^15A$' confile
! grep -q '^2B$' confile
! grep -q '^6U$' confile

# The same from a subdirectory (patches must apply repo-root-relatively).
mkdir sub
out=$(cd sub && $HAMMERTIME_DIR/htime.py cherrypick @ --onto bbranch)
printf '%s\n' "$out" | grep -q '^git cherry-pick [0-9a-f]\{40\} [0-9a-f]\{40\} [0-9a-f]\{40\}$'
pickclean=$(printf '%s\n' "$out" | awk '{print $3}')
git cat-file -p "$pickclean:f" | grep -q '^15A$'
rmdir sub

# A commit whose hunks all apply cleanly gets only the clean commit.
git checkout -q ahead
sed -i 's/^19$/19C/' f
git commit -qam C
out=$($HAMMERTIME_DIR/htime.py cherrypick @ --onto bbranch)
printf '%s\n' "$out" | grep -q '^git cherry-pick [0-9a-f]\{40\}$'
pickclean=$(printf '%s\n' "$out" | awk '{print $3}')
git cat-file -p "$pickclean:f" | grep -q '^19C$'
git cat-file -p "$pickclean:f" | grep -q '^2B$'

# A deletes a file that B modified: the deletion cannot be applied cleanly,
# so there is no clean commit; instead the "Revert unrelated changes" commit
# brings the file up to A^'s state and the "Conflicts" commit (last) deletes it.
git checkout -q ahead
git rm -q f
git commit -qm Deletion
out=$($HAMMERTIME_DIR/htime.py cherrypick @ --onto bbranch)
printf '%s\n' "$out" | grep -q '^git cherry-pick [0-9a-f]\{40\} [0-9a-f]\{40\}$'
pickconflict=$(printf '%s\n' "$out" | awk '{print $4}')
! git cat-file -e "$pickconflict:f" 2>/dev/null
# B also deletes the file: the deletion is already in B, nothing to apply, so
# the tool prints "Nothing to apply" instead of a command line.
git checkout -qb bbranch2 bbranch
git rm -q f
git commit -qm Bdeletes
out=$($HAMMERTIME_DIR/htime.py cherrypick ahead --onto bbranch2)
printf '%s\n' "$out" | grep -q '^Nothing to apply$'
# An empty commit has nothing to cherry-pick either.
git commit -q --allow-empty -m Empty
out=$($HAMMERTIME_DIR/htime.py cherrypick @ --onto @^)
printf '%s\n' "$out" | grep -q '^Nothing to apply$'

test_done
