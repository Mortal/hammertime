#!/usr/bin/env python3
"""Safely reorder and hand-edit commits in a git rebase todo list.

See README.md for usage. Designed to be driven by an editor integration
(see vimplugin.py / vimplugin.vim): the todo list is fed on stdin and the
updated list (or a JSON result) is printed on stdout.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from typing import Annotated, Literal, NotRequired, TypedDict

from cliparse import Pos, make_cliparser
from hammertime import (
    git_amend_with_commit_msg,
    git_any_staged_changes,
    git_apply_cached_from_git_show,
    git_apply_cached_recount,
    git_apply_cached_unidiff_zero_from_str,
    git_commit_with_same_authorship,
    git_files_with_staged_changes,
    git_is_same,
    git_ls_tree_mode,
    git_merge_file,
    git_rebase_merge_onto,
    git_rev_parse,
    git_rev_parse_git_common_dir,
    git_rev_parse_head,
    git_rev_parse_show_toplevel,
    git_set_head,
    git_set_head_and_staging,
    git_set_staging,
    git_show_commit_message,
    git_show_commit_subject,
    git_show_numstat,
    git_update_index_blob,
    git_write_empty_blob,
    git_write_tree,
)

# When set, the split/swap code prints a trace
# of which output patch each diff hunk is assigned to.
HTIME_DEBUG = bool(os.environ.get("HTIME_DEBUG"))

# subcommand registers htime_* functions as CLI subcommands; main() dispatches.
subcommand, main = make_cliparser(__doc__, "htime", "htime_")


@subcommand
def htime_write(rebaseline: str) -> None:
    """
    Read hand-edited "git show" on stdin and create new commits to replace `rebaseline`.

    The input on stdin should be a hand-edited version of the output of
    `git show --full-index --stat -U3 abcd123 --`.

    The `rebaseline` must be a git rebase todo line, e.g. "pick abcd123 Edit foo.c",
    and the output of this subcommand is a JSON document that can be passed
    to the "update" subcommand to update the full todo list.
    """
    todo = parse_sequencer_line(rebaseline)
    assert todo is not None
    assert todo.oid
    patchlines = sys.stdin.read()
    res = htime_write_inner(patchlines, len(todo.oid))
    print(json.dumps(res))


@subcommand
def htime_go(lineno: int) -> None:
    lines = sys.stdin.read().splitlines(True)
    todo = [parse_sequencer_line(line) for line in lines[:lineno]]
    unsafe = [t for t in todo if t is not None and t.oid == ""]
    if unsafe:
        raise SystemExit(f"refuse to test: {unsafe[0]}")
    safe = [t for t in todo if t is not None]
    if not safe:
        raise SystemExit("nothing to do")
    todotext = "".join(lines[:lineno])
    toplevel = git_rev_parse_show_toplevel()
    onto = git_rebase_merge_onto()
    git_common_dir = git_rev_parse_git_common_dir()
    new_git_dir = f"{git_common_dir}/htime-{int(time.time())}"
    cmdline = ["git", "clone", "--no-checkout", "--shared", "--quiet", toplevel, new_git_dir]
    if HTIME_DEBUG:
        print("$", shlex.join(cmdline))
    subprocess.check_call(cmdline)

    # Remove GIT_DIR, which is set when invoking htime go from inside the git rebase -i editor.
    # We want git to use the new git dir instead (from cwd).
    os.environ.pop("GIT_DIR", None)

    cmdline = ["git", "-c","advice.detachedHead=false", "checkout", "--quiet", onto]
    if HTIME_DEBUG:
        print("$", shlex.join(cmdline))
    subprocess.check_call(cmdline, cwd=new_git_dir)
    cmdline = [ "git", "-c", "advice.mergeConflict=false", "-c", 'core.editor=bash -c "cat > $1"', "rebase", "-i", "@" ]
    if HTIME_DEBUG:
        print("$", shlex.join(cmdline))
    rr = subprocess.run(
        cmdline,
        check=False,
        input=todotext,
        text=True,
        cwd=new_git_dir,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    rc = rr.returncode
    if HTIME_DEBUG and rc not in (0, 1):
        print(f"git rebase -i failed with {rc}")
    while rc == 1:
        aoid = git_rev_parse("REBASE_HEAD", cwd=new_git_dir)
        boid = git_rev_parse("HEAD", cwd=new_git_dir)
        assert aoid
        assert boid
        afiles = [ns.path for ns in git_show_numstat(aoid, cwd=new_git_dir).numstat]
        r = cherrypick_prepare(aoid, boid, afiles, cwd=new_git_dir)
        cmdline = ["git", "reset", "--quiet", "--hard"]
        if HTIME_DEBUG:
            print("$", shlex.join(cmdline))
        subprocess.check_call(cmdline, cwd=new_git_dir)
        patch1, patch2, patch3 = cherrypick_apply(aoid, boid, r, cwd=new_git_dir)
        thepatch = patch3 or patch2 or patch1
        assert thepatch
        cmdline = ["git", "reset", "--quiet", "--hard", thepatch]
        if HTIME_DEBUG:
            print("$", shlex.join(cmdline))
        subprocess.check_call(
            cmdline, cwd=new_git_dir
        )
        cmdline = ["git", "-c", "advice.mergeConflict=false", "rebase", "--skip"]
        if HTIME_DEBUG:
            print("$", shlex.join(cmdline))
        rc = subprocess.call(
            cmdline,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=new_git_dir,
        )
        if HTIME_DEBUG and rc not in (0, 1):
            print(f"git rebase --skip failed with {rc}")
    if rc:
        shutil.rmtree(new_git_dir)
        raise SystemExit(rc)
    log = subprocess.check_output(
        ("git", "log", "--reverse", "--format=%H %s", f"{onto}..@"),
        cwd=new_git_dir,
        text=True,
    )
    if not log:
        shutil.rmtree(new_git_dir)
        raise SystemExit("no commits after rebase?")
    for line in log.splitlines():
        oid, subject = line.split(" ", 1)
        print(parse_sequencer_line(f"pick {oid} # {subject}", safe[0]))
    subprocess.check_call(
        ("git", "fetch", "--no-write-fetch-head", "--quiet", new_git_dir, oid)
    )
    print("".join(lines[lineno:]).rstrip())
    shutil.rmtree(new_git_dir)


class TodoEdits(TypedDict):
    """Edits to a rebase todo list, as produced by htime_write_inner.

    replace:   line text that replaces the target line
    justbelow: line to insert just below the target line
    movedown:  line to move down until it no longer conflicts
    """

    replace: NotRequired[str]
    justbelow: NotRequired[str]
    movedown: NotRequired[str]


def parse_git_patch(thepatch: str) -> tuple[str, str]:
    """Extract (commit hash, commit message) from hand-edited "git show" output."""
    if "\r" in thepatch:
        # Every \r must be part of a \r\n line ending; strip to plain LF.
        assert thepatch.count("\r\n") == thepatch.count("\r")
        thepatch = thepatch.replace("\r", "")
    mo = re.match(r"^commit\s+([0-9a-fA-F]+)", thepatch)
    if mo is None:
        raise Exception("input does not look like a git patch")
    commit_hash = mo.group(1)
    # Peel off, in order: the commit/author/date header block, the diff body,
    # and the "---" separator, leaving just the commit message.
    _headers, _, mainmatter = thepatch.partition("\n\n")
    commit_message, _, _rest = mainmatter.partition("\ndiff --git ")
    commit_message, _, _rest = commit_message.partition("\n---\n")
    return commit_hash, textwrap.dedent(commit_message.strip("\n"))


def htime_write_inner(patchlines: str, oidlen: int) -> TodoEdits:
    """Turn a hand-edited patch into replacement todo-list lines.

    Rewinds HEAD to the commit's parent, applies the edited patch to the
    index, and builds up to two "hammer" commits on top of the original:
    one containing the hand-edits (squashed into the original commit via a
    fixup line) and a revert of those edits (a plain pick inserted further
    down the todo list) so that later commits still apply cleanly.
    """
    if git_any_staged_changes():
        raise SystemExit("refuse to run when there are staged changes")
    commit_hash_patch, commit_msg = parse_git_patch(patchlines)
    commit_hash = git_rev_parse(commit_hash_patch)
    assert commit_hash
    head_sha = git_rev_parse_head()
    commit_msg_change = (
        commit_msg and git_show_commit_message(commit_hash) != commit_msg
    )
    patchsubject = commit_msg.splitlines()[0] if commit_msg else ""
    toplevel = git_rev_parse_show_toplevel()
    git_set_head_and_staging(f"{commit_hash}^", None)
    try:
        git_apply_cached_recount(patchlines, cwd=toplevel)
        # Edits applied to index. Diff with previous patch to see if anything changed.
        git_set_head(commit_hash)
        edited_files = git_files_with_staged_changes()
        if not commit_msg_change and not edited_files:
            print("No changes")
            return {}
        if commit_msg_change:
            subject = patchsubject
        else:
            subject = (
                f'Changes to "{patchsubject}"'
                if patchsubject
                else f"Changes to {commit_hash[:oidlen]}"
            )
        revertsubject = (
            f'Revert changes to "{patchsubject}"'
            if patchsubject
            else f"Revert changes to {commit_hash[:oidlen]}"
        )
        if not edited_files:
            # Amend existing commit with the updated commit message.
            git_set_head(f"{commit_hash}^")
            git_commit_with_same_authorship(commit_hash)
            git_amend_with_commit_msg(commit_msg)
            newhead = git_rev_parse_head()
            subject = commit_msg.splitlines()[0]
            res: TodoEdits = {"replace": f"pick {newhead} {subject}".rstrip()}
            print("No hand-edited files, just a commit message update")
            return res
        # Edits applied to index, and HEAD is at commit_hash.
        # Create fixup commit with the user's edits to the patch.
        git_commit_with_same_authorship(commit_hash)
        if commit_msg_change:
            git_amend_with_commit_msg(commit_msg)
        hammer1 = git_rev_parse_head()
        if commit_msg_change:
            res = {"justbelow": f"f -C {hammer1} {subject}".rstrip()}
        else:
            res = {"justbelow": f"f {hammer1} {subject}".rstrip()}
        # Second hammer commit: reset the index to the original commit's tree
        # and commit it on top of hammer1, so this commit reverts the hand-edits.
        git_set_staging(commit_hash, cwd=toplevel)
        git_commit_with_same_authorship(commit_hash)
        git_amend_with_commit_msg(revertsubject)
        hammer2 = git_rev_parse_head()
        res["movedown"] = f"pick {hammer2} {revertsubject}".rstrip()
        return res
    finally:
        # Restore the HEAD/index we started from, whatever happened above.
        git_set_head_and_staging(head_sha, None)


@subcommand
def htime_update(rebaseline: str, result: str) -> None:
    """Apply a TodoEdits JSON document (from "write") to the todo list on stdin."""
    lines = sys.stdin.read().splitlines()
    try:
        lineno = lines.index(rebaseline)
    except ValueError:
        raise SystemExit("The given --rebaseline was not found in the input")
    if rebaseline in lines[lineno + 1 :]:
        raise SystemExit("The given --rebaseline occurs several times in the input")
    assert result.startswith("{"), repr(result)
    edits: TodoEdits = json.loads(result)
    assert isinstance(edits, dict)
    targetline = parse_sequencer_line(rebaseline)
    assert targetline is not None
    assert targetline.oid
    if "replace" in edits:
        repl = parse_sequencer_line(edits["replace"], targetline)
        assert repl is not None
        assert repl.oid
        lines[lineno : lineno + 1] = [str(repl)]
    ins = lineno + 1
    if "justbelow" in edits:
        jb = parse_sequencer_line(edits["justbelow"], targetline)
        assert jb is not None
        assert jb.oid
        lines[ins:ins] = [str(jb)]
        ins += 1
    if "movedown" in edits:
        moveline = parse_sequencer_line(edits["movedown"], targetline)
        assert moveline is not None
        assert moveline.oid
        targetnumstat = git_show_numstat(moveline.oid)
        movefiles = sorted(ns.path for ns in targetnumstat.numstat)
        # See how far down we can insert edits["movedown"] without causing conflicts.
        # If we can move it all the way down, insert it commented-out
        # (as it's a revert commit that the user likely doesn't care about).
        while True:
            # Try to see if we can move past the next 'pick' line.
            # First, skip over comments/blanks in the todo list.
            line = parse_sequencer_line(lines[ins]) if ins < len(lines) else None
            skip = 0
            while line is None and ins + skip + 1 < len(lines):
                skip += 1
                line = parse_sequencer_line(lines[ins + skip])
            if line is None:
                # We made it to the end, so we insert it commented-out.
                lines[ins:ins] = [f"# {moveline}"]
                break
            # Skip the identified comments/blanks in the todo list.
            ins += skip
            if not line.oid:
                # Dangerous/foreign line that we cannot check conflicts with.
                # Just emit the 'pick' line here.
                lines[ins:ins] = [f"{moveline}"]
                break
            # Check for conflicts with this next todo line.
            conflictfile = move_conflict("down", moveline.oid, line.oid, movefiles)
            if conflictfile is not None:
                # There was a conflict, so we cannot move past this line.
                lines[ins:ins] = [f"{moveline} # {conflictfile}"]
                break
            # No conflict -> move past this line and keep going.
            ins += 1
    print("\n".join(lines))


@dataclass(frozen=True)
class SequencerLine:
    """One parsed git-rebase-todo line, formatted as verb + oid + optional number sign + suffix."""

    verb: str
    oid: str
    # sep: Whitespace and optional number sign between oid and suffix.
    sep: str
    # suffix: Commit subject without leading whitespace.
    suffix: str

    def update(
        self,
        *,
        verb: str | None = None,
        oid: str | None = None,
        suffix: str | None = None,
    ) -> "SequencerLine":
        """Return a copy with the given fields replaced (oid truncated to the existing abbreviation length)."""
        if verb is None:
            verb = self.verb
        else:
            assert verb.endswith(" ")
            if len(self.verb.rstrip()) == 1:
                # self.verb is abbreviated, so also abbreviate the new verb
                verb = {
                    "exec": "x",
                    "pick": "p",
                    "reword": "r",
                    "squash": "s",
                    "fixup": "f",
                    "edit": "e",
                }[verb.rstrip()] + " "
        if oid is None:
            oid = self.oid
        else:
            oid = oid[: len(self.oid)]
        if suffix is None:
            suffix = self.suffix
        else:
            assert suffix.endswith("\n") == self.suffix.endswith("\n")
        return SequencerLine(verb, oid, self.sep, suffix)

    def __str__(self) -> str:
        return f"{self.verb}{self.oid}{self.sep}{self.suffix}"


def parse_sequencer_line(
    line: str, like: SequencerLine | None = None
) -> SequencerLine | None:
    """Parse one git-rebase-todo line.

    Returns None for comments, blank lines, and commands that are safe to
    move commits past (drop/label/break/update-ref). Returns a line with an
    empty oid for commands that are not safe to move past (exec/reset/merge).
    When `like` is given, match its oid abbreviation length and separator.

    >>> assert parse_sequencer_line('t asd') is not None
    >>> assert parse_sequencer_line('pick 1234567') is not None
    """
    # Two alternatives: (1) an oid-bearing command (pick/reword/edit/squash/
    # fixup, long or abbreviated, optional -C flag) captured as
    # verb/oid/sep/suffix; (2) any other command verb with its raw argument.
    mo = re.fullmatch(
        r"^(?:(\s*(?:p|pick|r|reword|e|edit|s|squash|f|fixup)\s*(?:-[Cc]\s*)?)([0-9a-f]+)(\Z|\s+#?\s*)((?:.*)?)|(\s*[a-z][a-z-]*)(.*))\Z",
        line,
        re.S,
    )
    if mo is None:
        return None
    verb, oid, sep, suffix, otherverb, otherarg = mo.groups()
    if otherverb:
        if otherverb.strip() in (
            "d",
            "drop",
            "l",
            "label",
            "u",
            "update-ref",
        ):
            # These are safe to move past - pretend they don't match
            return None
        # break, exec, reset, merge -> these are dangerous
        return SequencerLine(otherverb, "", "", otherarg)
    if like:
        oid = oid[: len(like.oid)]
        sep = like.sep
    return SequencerLine(verb, oid, sep, suffix)


@dataclass(frozen=True)
class MoveConflict:
    """Why a commit cannot (yet) be moved past another todo line."""

    error_prefix: str
    error: str
    paths: tuple[str, ...]

    def __str__(self) -> str:
        return f"{self.error_prefix}: {self.error} on {', '.join(self.paths)}"


# Special value for MoveConflict.error, matched inside htime_swap().
MERGE_CONFLICT_ERROR = "Merge conflict"


def move_conflict(
    up_or_down: Literal["down", "up"], moveoid: str, lineoid: str, movefiles: list[str]
) -> MoveConflict | None:
    """Check whether `moveoid` can be moved past `lineoid` without changing history.

    Returns None if the move is safe, otherwise a human-readable reason.
    Simulates applying the two commits in the other order (via git
    merge-file on each path they share) and checks the result is identical.
    """
    # Paths touched by the line being moved past.
    touched_paths = {ns.path for ns in git_show_numstat(lineoid).numstat}
    # Paths involved in a merge conflict, making us unable to move the commit.
    conflict_paths: list[str] = []
    if up_or_down == "up":
        error_prefix = f"Cannot move {moveoid} up above {lineoid}"
    else:
        error_prefix = f"Cannot move {moveoid} down below {lineoid}"
    for path in movefiles:
        # Can moveoid's changes to `path` be moved past this line?
        if path not in touched_paths:
            # Trivially yes, since this line doesn't modify `path`
            continue
        if up_or_down == "up":
            # Move B up above A: Try to apply B to A^.
            oid, conflicts = git_merge_file(
                current=f"{lineoid}^:{path}",
                base=f"{moveoid}^:{path}",
                other=f"{moveoid}:{path}",
            )
            if conflicts:
                conflict_paths.append(path)
                continue
            # Then apply A and check that we obtain AB.
            oid, conflicts = git_merge_file(
                current=oid,
                base=f"{lineoid}^:{path}",
                other=f"{lineoid}:{path}",
            )
            if conflicts:
                return MoveConflict(error_prefix, "Commits cancel out", (path,))
            expected, expectedconflicts = git_merge_file(
                current=f"{lineoid}:{path}",
                base=f"{moveoid}^:{path}",
                other=f"{moveoid}:{path}",
            )
            if expectedconflicts:
                return MoveConflict(
                    error_prefix, "Initial state has a conflict", (path,)
                )
            if expected != oid:
                # This means the patches can be applied in either order,
                # but the result differs depending on the order.
                return MoveConflict(
                    error_prefix, "Commits are non-commutative", (path,)
                )
        else:
            # Move A down below B: Try to revert A on B.
            oid, conflicts = git_merge_file(
                current=f"{lineoid}:{path}",
                base=f"{moveoid}:{path}",
                other=f"{moveoid}^:{path}",
            )
            if conflicts:
                conflict_paths.append(path)
                continue
            # Then revert B and check that we obtain the base file.
            oid, conflicts = git_merge_file(
                current=oid,
                base=f"{lineoid}:{path}",
                other=f"{lineoid}^:{path}",
            )
            if conflicts:
                return MoveConflict(error_prefix, "Commits cancel out", (path,))
            expected, expectedconflicts = git_merge_file(
                current=f"{lineoid}^:{path}",
                base=f"{moveoid}:{path}",
                other=f"{moveoid}^:{path}",
            )
            if expectedconflicts:
                return MoveConflict(
                    error_prefix, "Initial state has a conflict", (path,)
                )
            if expected != oid:
                # This means the patches can be applied in either order,
                # but the result differs depending on the order.
                return MoveConflict(
                    error_prefix, "Commits are non-commutative", (path,)
                )
    if conflict_paths:
        return MoveConflict(error_prefix, MERGE_CONFLICT_ERROR, tuple(conflict_paths))
    return None


@subcommand
def htime_move(lineno: int, up_or_down: Literal["down", "up"]) -> None:
    """Print JSON describing how far the given (1-indexed) line can move.

    {"movelines": n} if it can move, or {"message": reason} if it cannot.
    """
    lines = sys.stdin.read().splitlines()
    assert 1 <= lineno <= len(lines)
    targetline = parse_sequencer_line(lines[lineno - 1])
    if targetline is None or not targetline.oid:
        print(json.dumps({"message": "Please put the cursor on a 'pick' line"}))
        return
    moveoid = targetline.oid
    movefiles = [ns.path for ns in git_show_numstat(moveoid).numstat]
    dd = 1 if up_or_down == "down" else -1
    ix = lineno - 1 + dd
    # extra: unparseable lines passed since the last parseable line (they
    # must be jumped over together); mv: total line distance travelled.
    extra = 0
    mv = 0
    conflictmessage: MoveConflict | str | None = None
    while 0 <= ix < len(lines):
        line = parse_sequencer_line(lines[ix])
        if line is None:
            extra += 1
            ix += dd
            continue
        if not line.oid:
            # break, exec, reset, merge -> these are dangerous
            conflictmessage = f"Don't want to move past '{line.verb}' command"
            break
        conflictmessage = move_conflict(up_or_down, moveoid, line.oid, movefiles)
        if conflictmessage is not None:
            break
        # This line and any unparseable lines before it all count toward the distance.
        mv += extra + 1
        extra = 0
        ix += dd
    if mv == 0:
        if conflictmessage:
            print(json.dumps({"message": str(conflictmessage)}))
        else:
            print("{}")
    else:
        print(json.dumps({"movelines": mv}))


@dataclass(frozen=True)
class DiffLine:
    """One line of a unified diff plus its 0-based old/new line numbers.

    For '+' lines, fromline is the gap position in the old file where the
    line is inserted; for '-' lines, toline is the gap position in the new
    file where the removed line would have been.
    """

    diffline: str
    fromline: int
    toline: int


NO_NEWLINE_MARKER = "\\ No newline at end of file\n"


def diff_parser(lines: Iterable[str]) -> Iterator[DiffLine]:
    """Yield a DiffLine for every hunk-body line of a single-file unified diff.

    The input must start with the five header lines ("diff --git", "index",
    "--- a/", "+++ b/") followed by one or more hunks starting with "@@ ".
    """
    it = iter(lines)
    # TODO: At the moment we don't support mode changes, renames,
    # similarity-index, or binary-diff lines.
    diffline: str | None = next(it, None)
    assert diffline is not None and diffline.startswith("diff --git "), diffline
    diffline = next(it, None)
    assert diffline is not None and diffline.startswith("index ")
    diffline = next(it, None)
    assert diffline is not None and diffline.startswith("--- a/"), diffline
    diffline = next(it, None)
    assert diffline is not None and diffline.startswith("+++ b/")
    diffline = next(it, None)
    assert diffline is not None and diffline.startswith("@@ ")
    while diffline is not None:
        mo = re.match(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@.*", diffline)
        if mo is None:
            raise Exception(diffline)
        fromline_str, fromcount_str, toline_str, tocount_str = mo.groups()
        fromline = int(fromline_str)
        # Adjust from 1-based line numbering to 0-based line numbering
        fromline -= 1
        fromcount = int(fromcount_str or "1")
        if fromcount == 0:
            # Zero-length ranges point correctly in between lines
            fromline += 1
        toline = int(toline_str)
        # Adjust from 1-based line numbering to 0-based line numbering
        toline -= 1
        tocount = int(tocount_str or "1")
        if tocount == 0:
            # Zero-length ranges point correctly in between lines
            toline += 1
        fromseen = 0
        toseen = 0
        diffline = next(it, None)
        while fromseen < fromcount or toseen < tocount:
            assert diffline is not None
            # Peek to handle "no newline at end of file"
            nextdiffline = next(it, None)
            if nextdiffline == NO_NEWLINE_MARKER:
                assert diffline.endswith("\n")
                diffline = diffline.removesuffix("\n")
                nextdiffline = next(it, None)
            yield DiffLine(diffline, fromline + fromseen, toline + toseen)
            if diffline.startswith("+"):
                toseen += 1
            elif diffline.startswith("-"):
                fromseen += 1
            elif diffline.startswith(" "):
                fromseen += 1
                toseen += 1
            else:
                raise Exception(diffline)
            diffline = nextdiffline


@dataclass(frozen=True, kw_only=True)
class Edit:
    # old[i1:i2] corresponds to new[j1:j2]
    i1: int
    i2: int | None
    j1: int
    j2: int | None
    # fromlines+tolines contain trailing newlines,
    # except possibly at the end of the file if the file is missing its final newline.
    fromlines: tuple[str, ...] | None = None
    tolines: tuple[str, ...] | None = None

    @property
    def eof(self) -> bool:
        """An eof Edit means that old[i1:] equals new[j1:]. eof implies equal."""
        if self.i2 is None:
            assert self.j2 is None
            assert self.fromlines is None
            assert self.tolines is None
            return True
        assert self.j2 is not None
        return False

    @property
    def equal(self) -> bool:
        """True for an unchanged (context) range; no +/- lines attached."""
        if self.fromlines is None:
            assert self.tolines is None
            return True
        assert self.tolines is not None
        return False

    def offset(self, off: int, offj: int = 0) -> "Edit":
        """Return a copy with the old/new ranges shifted by the given amounts."""
        result = Edit(
            i1=self.i1 + off,
            i2=None if self.i2 is None else self.i2 + off,
            j1=self.j1 + off + offj,
            j2=None if self.j2 is None else self.j2 + off + offj,
            fromlines=self.fromlines,
            tolines=self.tolines,
        )
        return result

    def net_added(self) -> int:
        """Line-count shift this edit introduces (positive = new side is longer)."""
        if self.i2 is None or self.j2 is None:
            assert self.eof
            return 0
        return self.j2 - self.j1 - (self.i2 - self.i1)

    def range_str(self) -> str:
        """Render this edit as a unified-diff `@@ -a,b +c,d @@` range body.

        Inverse of the 0-based conversion done in diff_parser: re-applies the
        1-based numbering and the zero-length-range convention, and emits the
        special EOF / `==` forms for eof and equal edits.
        """
        # Convert back to 1-based line numbering
        i1 = self.i1 + 1
        j1 = self.j1 + 1
        if self.i2 is None or self.j2 is None:
            assert self.eof
            return f"-{i1},EOF +{j1},EOF"
        i2 = self.i2 + 1
        j2 = self.j2 + 1
        # Convert back to weird zero-length range convention
        if i1 == i2:
            i1 -= 1
            i2 -= 1
        if j1 == j2:
            j1 -= 1
            j2 -= 1
        if self.equal:
            return f"-{i1},{i2 - i1}==+{j1},{j2 - j1}"
        return f"-{i1},{i2 - i1} +{j1},{j2 - j1}"

    def patchlines(self) -> str:
        """Render this edit as a hunk body ("@@ ... @@" plus -/+ lines).

        Returns "" for equal/eof edits, which carry no +/- content.
        """
        if self.fromlines is None or self.tolines is None:
            return ""
        fromlines = "".join(
            f"-{maybe_no_newline_marker(line)}" for line in self.fromlines
        )
        tolines = "".join(f"+{maybe_no_newline_marker(line)}" for line in self.tolines)
        return f"@@ {self.range_str()} @@\n{fromlines}{tolines}"


def maybe_no_newline_marker(line: str) -> str:
    "Insert 'No newline at end of file' marker as needed for a given diffline."
    nl = line.find("\n")
    if nl == -1:
        return f"{line}\n{NO_NEWLINE_MARKER}"
    elif nl != len(line) - 1:
        raise Exception("maybe_no_newline_marker: unexpected newline")
    return line


def opcodes_from_difflines(difflines: Iterable[DiffLine]) -> Iterator[Edit]:
    """Group a DiffLine stream into difflib-opcodes-style Edit records.

    Yields one Edit per contiguous equal/change run, ending with a
    zero-length "eof" Edit marking the end position.
    """
    it = iter(difflines)
    diffline: DiffLine | None = next(it, None)
    if diffline is None:
        raise Exception("opcodes_from_difflines got an empty input")
    i1 = j1 = 0
    while diffline is not None:
        if diffline.diffline.startswith(" "):
            diffline = next(it, None)
            continue
        skipi = diffline.fromline - i1
        skipj = diffline.toline - j1
        assert skipi == skipj, (skipi, skipj, diffline)
        if skipi > 0:
            yield Edit(i1=i1, j1=j1, i2=diffline.fromline, j2=diffline.toline)
        i1 = diffline.fromline
        j1 = diffline.toline
        fromlines: list[str] = []
        tolines: list[str] = []
        while (
            diffline is not None
            and not diffline.diffline.startswith(" ")
            and diffline.fromline == i1 + len(fromlines)
            and diffline.toline == j1 + len(tolines)
        ):
            if diffline.diffline.startswith("-"):
                fromlines.append(diffline.diffline[1:])
            else:
                assert diffline.diffline.startswith("+")
                tolines.append(diffline.diffline[1:])
            diffline = next(it, None)
        yield Edit(
            i1=i1,
            j1=j1,
            i2=i1 + len(fromlines),
            j2=j1 + len(tolines),
            fromlines=tuple(fromlines),
            tolines=tuple(tolines),
        )
        i1 += len(fromlines)
        j1 += len(tolines)
    # Yield special "eof" Edit (two empty ranges old[i1:] to new[j1:])
    yield Edit(i1=i1, j1=j1, i2=None, j2=None)


TESTS = [
    # Test only modifying lines, not adding/removing lines,
    # with different combinations of overlap and near-overlap.
    (
        "-A---A--A-AA-AA-A---A--",
        "---B--B-B-B---B-BB-BB-B",
    ),
    # Common case: Only near-overlap, no actual overlap.
    (
        "-A---A----A---A-",
        "---B--B--B--B---",
    ),
    # The next tests all start with four B,A,B,A insertions
    # that set the counters to sum1=1, sum2=2, sum3=4, sum4=8,
    # followed by different cases that test that the offsets
    # are applied correctly.
    (
        " -AA    ---AAAAAAAA-A---",
        "B-  BBBB---AAAAAAAA---B-",
    ),
    (
        " -AA    ---AAAAAAAA---A-",
        "B-  BBBB---AAAAAAAA-B---",
    ),
    (
        " -AA    ---AAAAAAAA-A-",
        "B-  BBBB---AAAAAAAA---",
    ),
    (
        " -AA    ---AAAAAAAA---",
        "B-  BBBB---AAAAAAAA-B-",
    ),
    (
        " -AA    ---AAAAAAAA-AA--A-",
        "B-  BBBB---AAAAAAAA--BB-B-",
    ),
]


def run_tests() -> None:
    """Self-test: split two synthetic overlapping diffs and re-apply them.

    Builds three versions (v0, v1=A-applied, v2=B-applied) from the terse
    TESTS tables, computes diffs A (v0->v1) and B (v1->v2), splits them via
    split_diff() into four reordered patches, applies those in order, and
    asserts the result equals v2. Run via `htime.py --test`.
    """
    import difflib

    def apply_patch(lines: Iterable[str], edits: Iterable[Edit]) -> Iterator[str]:
        "Only used for tests: Apply a patch to a file's lines."
        it = iter(lines)
        for edit in edits:
            if edit.i2 is None:
                assert edit.eof
                yield from it
                return
            if edit.equal:
                for _ in range(edit.i1, edit.i2):
                    try:
                        next_line = next(it)
                    except StopIteration:
                        raise Exception("lines ended before edits finish")
                    yield next_line
            else:
                assert edit.fromlines is not None
                assert edit.tolines is not None
                for expected in edit.fromlines:
                    try:
                        next_line = next(it)
                    except StopIteration:
                        raise Exception("lines ended before edits finish")
                    if next_line != expected:
                        raise Exception("patch does not apply")
                yield from edit.tolines

    for line_a, line_b in TESTS:
        # Expand the two shorthand lines into initial file (v0),
        # file after A (v1), file after B (v2).
        v0: list[str] = []
        v1: list[str] = []
        v2: list[str] = []
        for pair in zip(line_a, line_b, strict=True):
            if pair == ("-", "-"):
                # Unchanged context line
                line = f"initial {len(v0)}"
                v0.append(f"{line}\n")
                v1.append(f"{line}\n")
                v2.append(f"{line}\n")
            elif pair == ("A", "-"):
                # Modified by A, not modified by B
                line = f"initial {len(v0)}"
                edit = f"{line} AAAA"
                v0.append(f"{line}\n")
                v1.append(f"{edit}\n")
                v2.append(f"{edit}\n")
            elif pair == ("-", "B"):
                # Modified by B, not modified by A
                line = f"initial {len(v0)}"
                edit = f"{line} BBBB"
                v0.append(f"{line}\n")
                v1.append(f"{line}\n")
                v2.append(f"{edit}\n")
            elif pair == ("A", "A"):
                # Inserted in A, not modified in B
                line = f"INSERT A {len(v1)}"
                v1.append(f"{line}\n")
                v2.append(f"{line}\n")
            elif pair == ("A", " "):
                # Inserted in A, deleted in B
                v1.append(f"INSERT A {len(v1)}\n")
            elif pair == (" ", "B"):
                # Inserted in B
                v2.append(f"INSERT B {len(v2)}\n")
            elif pair == ("A", "B"):
                # Modified by A, then modified by B
                v1.append(f"INSERT A {len(v1)}\n")
                v2.append(f"INSERT B {len(v2)}\n")
            else:
                raise Exception(pair)
        # Compute the two unified diffs A (v0->v1) and B (v1->v2).
        diff_a = "".join(difflib.unified_diff(v0, v1, "a/", "b/"))
        diff_b = "".join(difflib.unified_diff(v1, v2, "a/", "b/"))
        dummy_header = "diff --git dummy\nindex dummy\n"
        # Apply the diff-splitter to obtain four patches.
        a_lines = f"{dummy_header}{diff_a}".splitlines(True)
        b_lines = f"{dummy_header}{diff_b}".splitlines(True)
        splitres = split_diff(a_lines, b_lines)
        head = f"{dummy_header}--- a/\n+++ b/\n"
        # Apply the patches in order.
        result = v0
        print("=" * 50)
        print(line_a)
        print(line_b)
        # print(diff_a)
        # print(diff_b)
        a_edits = list(opcodes_from_difflines(diff_parser(a_lines)))
        b_edits = list(opcodes_from_difflines(diff_parser(b_lines)))
        print("A:", "  ".join(e.range_str() for e in a_edits if not e.equal))
        print("B:", "  ".join(e.range_str() for e in b_edits if not e.equal))
        if splitres.patch1:
            p1difflines = list(diff_parser(f"{head}{splitres.patch1}".splitlines(True)))
            p1edits = list(opcodes_from_difflines(p1difflines))
            print("p1:", "  ".join(e.range_str() for e in p1edits if not e.equal))
            result = "".join(apply_patch(result, p1edits)).splitlines(True)
        if splitres.patch2:
            p2difflines = list(diff_parser(f"{head}{splitres.patch2}".splitlines(True)))
            p2edits = list(opcodes_from_difflines(p2difflines))
            print("p2:", "  ".join(e.range_str() for e in p2edits if not e.equal))
            result = "".join(apply_patch(result, p2edits)).splitlines(True)
        if splitres.patch3:
            p3difflines = list(diff_parser(f"{head}{splitres.patch3}".splitlines(True)))
            p3edits = list(opcodes_from_difflines(p3difflines))
            print("p3:", "  ".join(e.range_str() for e in p3edits if not e.equal))
            result = "".join(apply_patch(result, p3edits)).splitlines(True)
        if splitres.patch4:
            p4difflines = list(diff_parser(f"{head}{splitres.patch4}".splitlines(True)))
            p4edits = list(opcodes_from_difflines(p4difflines))
            print("p4:", "  ".join(e.range_str() for e in p4edits if not e.equal))
            result = "".join(apply_patch(result, p4edits)).splitlines(True)
        # Ensure that the four patches result in the expected final file.
        assert result == v2


@dataclass(frozen=True)
class SplitDiffResult:
    """Result of split_diff(): the four re-appliable patches, plus raw hunks.

    patch1,patch2,patch3,patch4: The four output patches, to be applied in order.
    """

    patch1: str
    patch2: str
    patch3: str
    patch4: str


def split_diff(diff_a: Iterable[str], diff_b: Iterable[str]) -> SplitDiffResult:
    """Reorder two sequential diffs (A then B) into four patches for a swap.

    Walks the two opcode streams in lockstep and assigns each non-equal hunk to
    one of four output patches so that applying patch1..patch4 reproduces the
    same end state while moving as much of B up above A (and A down below B) as
    safely possible. Returns (patch1, patch2, patch3, patch4):

      patch1: B hunks that move cleanly above A
      patch2: A hunks that conflict (stay, before B's conflicting hunks)
      patch3: B hunks that conflict (stay, after A's conflicting hunks)
      patch4: A hunks that move cleanly below B

    Each hunk's line numbers are offset (via the running sum1..sum4 net_added
    totals) so they remain valid once the hunks are emitted in the new order.
    """
    it_a = opcodes_from_difflines(diff_parser(diff_a))
    it_b = opcodes_from_difflines(diff_parser(diff_b))
    edit_a = next(it_a)
    edit_b = next(it_b)
    # We create 4 output patches that should be applied in order.
    out1: list[Edit] = []  # Edits from B that do not conflict with A
    out2: list[Edit] = []  # Edits from A that have a conflict with B
    out3: list[Edit] = []  # Edits from B that have a conflict with A
    out4: list[Edit] = []  # Edits from A that do not conflict with B
    # The edits are originally applied in the order of first A, then B.
    # When we split edits into the four patches, we need to apply an offset
    # to the line numbers in the hunk headers to take into account that
    # the hunks are now applied in a different order than before.
    # Each sum_i is the sum(edit.net_added() for edit in out_i).
    sum1 = 0
    sum2 = 0
    sum3 = 0
    sum4 = 0
    while not edit_a.eof or not edit_b.eof:
        # Check if non-equal edit_a's "new range" (j1..j2) fits into equal edit_b's "old range" (i1..i2).
        # Note that if edit_b is at eof, we treat it as a half-open interval (i1..END).
        if (
            edit_b.equal
            and not edit_a.equal
            and edit_b.i1 <= edit_a.j1
            and (
                edit_b.i2 is None or (edit_a.j2 is not None and edit_a.j2 <= edit_b.i2)
            )
        ):
            if HTIME_DEBUG:
                print(
                    f"out4 {edit_b.i1} <= {edit_a.j1} < {edit_a.j2} <= {edit_b.i2} {repr(edit_a.patchlines()[:60])} {sum1} {sum2} {sum3} {sum4}",
                    file=sys.stderr,
                )
            # Put edit_a in the 4th list (moved down below).
            out4.append(edit_a.offset(sum1 + sum2 + sum3, -sum2))
            sum4 += edit_a.net_added()
            edit_a = next(it_a)
        # Check if non-equal edit_b's "old range" (i1..i2) fits into equal edit_a's "new range" (j1..j2).
        # Note that if edit_a is at eof, we treat it as a half-open interval (j1..END).
        elif (
            edit_a.equal
            and not edit_b.equal
            and edit_a.j1 <= edit_b.i1
            and (
                edit_a.j2 is None or (edit_b.i2 is not None and edit_b.i2 <= edit_a.j2)
            )
        ):
            if HTIME_DEBUG:
                print(
                    f"out1 {repr(edit_b.patchlines()[:60])} {sum1} {sum2} {sum3} {sum4}",
                    file=sys.stderr,
                )
            # Put edit_b in the 1st list (moved up above).
            # This hunk is now applied BEFORE all hunks in out2,3,4,
            # so subtract those hunks from this hunk.
            out1.append(edit_b.offset(-sum2 - sum4, -sum3))
            sum1 += edit_b.net_added()
            edit_b = next(it_b)
        # Check if both edit_a and edit_b are non-equal, but edit_a's "new
        # range" (j1..j2) ends before edit_b's "old range" (i1..i2) starts.
        # Both ranges are in the same shared numbering, so these hunks do
        # not overlap and edit_a can move down below edit_b (out4).
        # (Non-equal edits always have i2 and j2 set; eof is equal.)
        elif (
            not edit_a.equal
            and not edit_b.equal
            and edit_a.j2 is not None
            and edit_a.j2 <= edit_b.i1
        ):
            if HTIME_DEBUG:
                print(
                    f"out4 {edit_b.i1} <= {edit_a.j2} {repr(edit_a.patchlines()[:60])} {sum1} {sum2} {sum3} {sum4}",
                    file=sys.stderr,
                )
            out4.append(edit_a.offset(sum1 + sum2 + sum3, -sum2))
            sum4 += edit_a.net_added()
            edit_a = next(it_a)
        # Same as above, but edit_b's "old range" ends first: edit_b can
        # move up above edit_a (out1).
        # Note that we only move the one hunk that is entirely above the
        # other: the lower hunk stays for the next iteration, because it
        # may still overlap a following hunk of the other diff.
        elif (
            not edit_a.equal
            and not edit_b.equal
            and edit_b.i2 is not None
            and edit_b.i2 <= edit_a.j1
        ):
            if HTIME_DEBUG:
                print(
                    f"out1 {edit_a.j1} <= {edit_b.i2} {repr(edit_b.patchlines()[:60])} {sum1} {sum2} {sum3} {sum4}",
                    file=sys.stderr,
                )
            out1.append(edit_b.offset(-sum2 - sum4, -sum3))
            sum1 += edit_b.net_added()
            edit_b = next(it_b)
        # Check if edit_a's "new range" (j1..j2) ends before edit_b's "old range" (i1..i2)
        elif edit_b.i2 is None or (edit_a.j2 is not None and edit_a.j2 < edit_b.i2):
            if not edit_a.equal:
                if HTIME_DEBUG:
                    print(
                        f"out2 {repr(edit_a.patchlines()[:60])} {sum1} {sum2} {sum3} {sum4}",
                        file=sys.stderr,
                    )
                # Put edit_a in the 2nd list (could not move down).
                # This hunk is now applied AFTER all hunks in out1,
                # so add those hunks to this hunk;
                # also, the hunks moved from this hunk's patch to out4
                # no longer affect the "new" offset, so subtract those from this hunk's "new" offsets.
                out2.append(edit_a.offset(sum1, -sum4))
                sum2 += edit_a.net_added()
            else:
                if HTIME_DEBUG:
                    print(f"plain {edit_a} {edit_b}", file=sys.stderr)
            assert not edit_a.eof
            edit_a = next(it_a)
        # Check if edit_b's "old range" (i1..i2) ends before edit_a's "new range" (j1..j2)
        elif edit_a.j2 is None or (edit_b.i2 is not None and edit_b.i2 < edit_a.j2):
            if not edit_b.equal:
                if HTIME_DEBUG:
                    print(
                        f"out3 {repr(edit_b.patchlines()[:60])} {sum1} {sum2} {sum3} {sum4}",
                        file=sys.stderr,
                    )
                # Put edit_b in the 3rd list (could not move up).
                # This hunk is now applied BEFORE all hunks in out4,
                # so subtract those hunks from this hunk.
                out3.append(edit_b.offset(sum1 - sum4, -sum1))
                sum3 += edit_b.net_added()
            edit_b = next(it_b)
        else:
            # Advance both
            assert not edit_a.eof and not edit_b.eof
            assert edit_a.j2 is not None
            assert edit_b.i2 is not None
            # Ensure that edit_a's "new range" (j1..j2) ends at the same place as edit_b's "old range" (i1..i2)
            assert edit_a.j2 == edit_b.i2
            if HTIME_DEBUG:
                print(
                    f"both {repr(edit_a.patchlines()[:60])} {repr(edit_b.patchlines()[:60])} {sum1} {sum2} {sum3} {sum4}",
                    file=sys.stderr,
                )
            if not edit_a.equal:
                # Put edit_a in the 2nd list (could not move down).
                out2.append(edit_a.offset(sum1, -sum4))
                sum2 += edit_a.net_added()
            if not edit_b.equal:
                # Put edit_b in the 3rd list (could not move up).
                out3.append(edit_b.offset(sum1 - sum4, -sum1))
                sum3 += edit_b.net_added()
            edit_a = next(it_a)
            edit_b = next(it_b)
    # Either out2 and out3 are both empty (everything moved),
    # or both out2 and out3 are non-empty (two hunks overlap).
    assert (out2 and out3) or (not out2 and not out3), (len(out2), len(out3))
    patch1 = "".join(e.patchlines() for e in out1)
    patch2 = "".join(e.patchlines() for e in out2)
    patch3 = "".join(e.patchlines() for e in out3)
    patch4 = "".join(e.patchlines() for e in out4)
    return SplitDiffResult(patch1, patch2, patch3, patch4)


def htime_split_inner(
    firstoid: str,
    secondoid: str,
    firstfiles: list[str] | tuple[str, ...],
    secondfiles: list[str] | tuple[str, ...],
    bothfiles: list[str] | tuple[str, ...],
    conflictpaths: list[str] | tuple[str, ...],
    firstsubj: str,
    secondsubj: str,
) -> tuple[
    tuple[str, str] | None,
    tuple[str, str] | None,
    tuple[str, str] | None,
    tuple[str, str] | None,
]:
    """Split two commits so they can be swapped; return up to 4 (oid, msg) pairs.

    For paths touched by both commits that would merge-conflict when reordered,
    runs split_diff() to separate cleanly-movable hunks from conflicting ones,
    then builds up to four commits representing (B-clean, A-conflict, B-conflict,
    A-clean). The caller (htime_split / htime_swap) turns the returned
    (commit_hash, subject) tuples into new todo lines; a slot is None if it had
    no content. HEAD/index are restored before returning.
    """
    onlyfirst = [path for path in firstfiles if path not in secondfiles]
    onlysecond = [path for path in secondfiles if path not in firstfiles]
    moveboth = [path for path in bothfiles if path not in conflictpaths]
    if git_any_staged_changes():
        raise SystemExit("refuse to run when there are staged changes")
    head_sha = git_rev_parse_head()
    try:
        # If the two lines are not adjacent commits, replay `second`
        # on top of `first` to obtain `second_treespec`, the tree
        # "as if second followed first", used for the hunk-splitting diff.
        if not git_is_same(f"{secondoid}^", firstoid):
            git_set_head_and_staging(firstoid, None)
            if git_apply_cached_from_git_show(secondoid):
                raise SystemExit(
                    f"Cannot apply {secondoid} directly on top of {firstoid}"
                )
            second_treespec = git_write_tree()
        else:
            second_treespec = secondoid
        patch1 = patch2 = patch3 = patch4 = ""
        # fullfile: Paths with add/delete conflicts (where all edits on the file conflict).
        fullfile = []
        for path in conflictpaths:
            first_parent_blob = git_rev_parse(f"{firstoid}^:{path}")
            first_blob = git_rev_parse(f"{firstoid}:{path}")
            second_blob = git_rev_parse(f"{second_treespec}:{path}")
            if not first_parent_blob or not first_blob or not second_blob:
                if HTIME_DEBUG:
                    print(
                        f"fullfile {bool(first_parent_blob)} {bool(first_blob)} {bool(second_blob)} {path}",
                        file=sys.stderr,
                    )
                # not first_parent_blob: Added, then edited -> everything conflicts, nothing can be swapped.
                # not first_blob: Deleted, then added -> everything conflicts, nothing can be swapped.
                # not second_blob: Edited, then deleted -> everything conflicts, nothing can be swapped.
                fullfile.append(path)
            else:
                if HTIME_DEBUG:
                    print(f"split {firstoid} {second_treespec} {path}", file=sys.stderr)
                with (
                    subprocess.Popen(
                        ("git", "diff", first_parent_blob, first_blob),
                        text=True,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                    ) as first_diff,
                    subprocess.Popen(
                        ("git", "diff", first_blob, second_blob),
                        text=True,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                    ) as second_diff,
                ):
                    assert first_diff.stdout
                    assert second_diff.stdout
                    splitres = split_diff(first_diff.stdout, second_diff.stdout)
                patchhead = (
                    f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
                )
                if splitres.patch1:
                    patch1 += f"{patchhead}{splitres.patch1}"
                if splitres.patch2:
                    patch2 += f"{patchhead}{splitres.patch2}"
                if splitres.patch3:
                    patch3 += f"{patchhead}{splitres.patch3}"
                if splitres.patch4:
                    patch4 += f"{patchhead}{splitres.patch4}"
        # Now create up to four commits, in sequence:
        # - Changes from second that do not have a conflict.
        # - Changes from first that have a conflict.
        # - Changes from second that have a conflict.
        # - Changes from first that do not have a conflict.
        git_set_head_and_staging(f"{firstoid}^", None)
        result1: tuple[str, str] | None = None
        result2: tuple[str, str] | None = None
        result3: tuple[str, str] | None = None
        result4: tuple[str, str] | None = None
        toplevel = git_rev_parse_show_toplevel()
        if patch1 or onlysecond or moveboth:
            if patch1:
                git_apply_cached_unidiff_zero_from_str(patch1, cwd=toplevel)
            if onlysecond:
                git_set_staging(second_treespec, file_list=onlysecond, cwd=toplevel)
            if moveboth:
                if git_apply_cached_from_git_show(
                    secondoid, file_list=moveboth, cwd=toplevel
                ):
                    raise Exception("unexpected merge conflict (moveboth a)")
            git_commit_with_same_authorship(secondoid)
            result1 = (git_rev_parse_head(), secondsubj)
        if patch2 or fullfile:
            if patch2:
                git_apply_cached_unidiff_zero_from_str(patch2, cwd=toplevel)
            if fullfile:
                git_apply_cached_from_git_show(
                    firstoid, file_list=fullfile, cwd=toplevel
                )
            git_commit_with_same_authorship(firstoid)
            commitmsg = f"Conflicts from: {firstsubj}"
            git_amend_with_commit_msg(commitmsg)
            result2 = (git_rev_parse_head(), commitmsg)
        if patch3 or fullfile:
            if patch3:
                git_apply_cached_unidiff_zero_from_str(patch3, cwd=toplevel)
            if fullfile:
                git_apply_cached_from_git_show(
                    secondoid, file_list=fullfile, cwd=toplevel
                )
            git_commit_with_same_authorship(secondoid)
            commitmsg = f"Conflicts from: {secondsubj}"
            git_amend_with_commit_msg(commitmsg)
            result3 = (git_rev_parse_head(), commitmsg)
        if patch4 or onlyfirst or moveboth:
            if patch4:
                git_apply_cached_unidiff_zero_from_str(patch4, cwd=toplevel)
            if onlyfirst:
                git_set_staging(firstoid, file_list=onlyfirst, cwd=toplevel)
            if moveboth:
                if git_apply_cached_from_git_show(
                    firstoid, file_list=moveboth, cwd=toplevel
                ):
                    raise Exception("unexpected merge conflict (moveboth b)")
            git_commit_with_same_authorship(firstoid)
            result4 = (git_rev_parse_head(), firstsubj)
        # The resulting file after the new four commits
        # should be equal to the file after the original two commits.
        assert git_is_same("@", second_treespec)
    finally:
        git_set_head_and_staging(head_sha, None)
    return result1, result2, result3, result4


@subcommand
def htime_split(first: str, second: str) -> None:
    """Print replacement todo lines swapping two commits (first, then second).

    If the commits can be reordered safely, emits a trivial swap; otherwise
    splits conflicting hunks via htime_split_inner and prints the resulting
    (commented where empty) pick lines.
    """
    if not re.match(r"^[0-9a-f]{4,}$", first):
        first = git_rev_parse(first) or first
    if not re.match(r"^[0-9a-f]{4,}$", second):
        second = git_rev_parse(second) or second
    firstfiles = [ns.path for ns in git_show_numstat(first).numstat]
    secondfiles = [ns.path for ns in git_show_numstat(second).numstat]
    bothfiles = [path for path in secondfiles if path in firstfiles]
    conflictmessage = move_conflict("down", first, second, bothfiles)
    if conflictmessage is None:
        print(f"# Commits can be trivially swapped\npick {second}\npick {first}")
        return
    if conflictmessage.error != MERGE_CONFLICT_ERROR:
        raise SystemExit(str(conflictmessage))
    firstsubj = git_show_commit_subject(first)
    secondsubj = git_show_commit_subject(second)
    result1, result2, result3, result4 = htime_split_inner(
        first,
        second,
        firstfiles,
        secondfiles,
        bothfiles,
        conflictpaths=conflictmessage.paths,
        firstsubj=firstsubj,
        secondsubj=secondsubj,
    )
    if result1 is None:
        print("# (nothing from 2nd commit can move up)")
    else:
        print(f"pick {result1[0][:12]} # {result1[1]}")
    if result2 is None:
        print("# (nothing from 1st commit has a conflict)")
    else:
        print(f"pick {result2[0][:12]} # {result2[1]}")
    if result3 is None:
        print("# (nothing from 2nd commit has a conflict)")
    else:
        print(f"pick {result3[0][:12]} # {result3[1]}")
    if result4 is None:
        print("# (nothing from 1st commit can move down)")
    else:
        print(f"pick {result4[0][:12]} # {result4[1]}")


@dataclass(frozen=True)
class CherryPickResult:
    # Paths from A that can be `git checkout`'ed on top of B
    cleanpaths: list[str] | tuple[str, ...]
    # (path,blob,mode) of paths from A that were merged by git merge-file
    mergedpaths: Sequence[tuple[str, str, str]]
    # unidiff-zero patches that should be applied on top of B
    patch1: str
    patch2: str
    patch3: str


def cherrypick_prepare(
    aoid: str, boid: str, afiles: list[str] | tuple[str, ...], *, cwd: str | None = None
) -> CherryPickResult:
    "Cherry-pick commit A on top of commit B"
    empty_blob = git_write_empty_blob(cwd=cwd)
    if cwd is None:
        cwd = git_rev_parse_show_toplevel(cwd=cwd)
    cleanpaths: list[str] = []
    # (path, merged blob oid, mode) for merge-ok and conflicting paths.
    mergedpaths: list[tuple[str, str, str]] = []
    patch1 = ""  # A's hunks that can be applied directly on B
    patch2 = ""  # Unrelated changes in B..A^ that conflict with A's hunks
    patch3 = ""  # A's hunks that could not apply, relative to A^
    for path in afiles:
        b_blob = git_rev_parse(f"{boid}:{path}", cwd=cwd)
        base_blob = git_rev_parse(f"{aoid}^:{path}", cwd=cwd)
        if b_blob == base_blob:
            # B has the same file content as A^, so A's diff applies verbatim.
            cleanpaths.append(path)
            continue
        a_blob = git_rev_parse(f"{aoid}:{path}", cwd=cwd)
        if a_blob is None and b_blob is None:
            # A deletes the file and B already deleted it too.
            continue
        merged, nconflicts = git_merge_file(
            current=f"{boid}:{path}",
            base=f"{aoid}^:{path}",
            other=f"{aoid}:{path}",
            cwd=cwd,
        )
        mode = git_ls_tree_mode(aoid, path, cwd=cwd) or git_ls_tree_mode(
            boid, path, cwd=cwd
        )
        assert mode, f"{path} not found in {aoid} nor in {boid}"
        if not nconflicts:
            mergedpaths.append((path, merged, mode))
            continue
        # Try to reorder the "unrelated" diff B..A^ (diff_a) and A's
        # actual diff A^..A (diff_b), so that the shifted hunks of A^..A
        # apply directly on top of B, like htime_split_inner() does for
        # swapping two commits.
        if HTIME_DEBUG:
            print(f"cherrypick split {path}", file=sys.stderr)
        with (
            subprocess.Popen(
                ("git", "diff", b_blob or empty_blob, base_blob or empty_blob),
                text=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                cwd=cwd,
            ) as unrelated_diff,
            subprocess.Popen(
                ("git", "diff", base_blob or empty_blob, a_blob or empty_blob),
                text=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                cwd=cwd,
            ) as actual_diff,
        ):
            assert unrelated_diff.stdout
            assert actual_diff.stdout
            splitres = split_diff(unrelated_diff.stdout, actual_diff.stdout)
        patchhead = f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        if splitres.patch1:
            patch1 += f"{patchhead}{splitres.patch1}"
        if splitres.patch2:
            patch2 += f"{patchhead}{splitres.patch2}"
        if splitres.patch3:
            patch3 += f"{patchhead}{splitres.patch3}"
    return CherryPickResult(cleanpaths, mergedpaths, patch1, patch2, patch3)


def cherrypick_apply(
    aoid: str, boid: str, r: CherryPickResult, *, cwd: str | None = None
) -> tuple[str | None, str | None, str | None]:
    if cwd is None:
        cwd = git_rev_parse_show_toplevel()
    assert aoid
    assert boid
    patch1: str | None = None
    patch2: str | None = None
    patch3: str | None = None
    git_set_head_and_staging(boid, None, cwd=cwd)
    if r.patch1 or r.cleanpaths or r.mergedpaths:
        if r.cleanpaths:
            git_set_staging(aoid, file_list=r.cleanpaths, cwd=cwd)
        if r.patch1:
            git_apply_cached_unidiff_zero_from_str(r.patch1, cwd=cwd)
        for path, oid, mode in r.mergedpaths:
            git_update_index_blob(path, oid, mode, cwd=cwd)
        git_commit_with_same_authorship(aoid, cwd=cwd)
        patch1 = git_rev_parse_head(cwd=cwd)
        if git_is_same(f"{patch1}^{{tree}}", f"{aoid}^{{tree}}", cwd=cwd):
            # The cherry-pick reproduces commit A exactly; reuse it.
            patch1 = aoid
    footer = f"Created by htime.py while applying {aoid} on top of {boid}"
    if r.patch2:
        git_apply_cached_unidiff_zero_from_str(r.patch2, cwd=cwd)
        git_commit_with_same_authorship(aoid, cwd=cwd)
        git_amend_with_commit_msg(f"Revert unrelated changes\n\n{footer}", cwd=cwd)
        patch2 = git_rev_parse_head(cwd=cwd)
    if r.patch3:
        git_apply_cached_unidiff_zero_from_str(r.patch3, cwd=cwd)
        git_commit_with_same_authorship(aoid, cwd=cwd)
        git_amend_with_commit_msg(f"Conflicts\n\n{footer}", cwd=cwd)
        patch3 = git_rev_parse_head(cwd=cwd)
    return patch1, patch2, patch3


@subcommand
def htime_cherrypick(
    commit: Annotated[str, Pos("COMMIT")],
    onto: str | None = None,
) -> None:
    """Cherry-pick COMMIT onto --onto (default: HEAD), splitting hunks.

    Reorders the "unrelated" diff between --onto and COMMIT^ against the
    actual COMMIT^..COMMIT changes, so as many hunks of COMMIT as possible
    apply cleanly on top of --onto, and creates two new commits: one with
    the hunks that apply cleanly (on top of --onto), and one with the
    conflicting leftover hunks of COMMIT relative to COMMIT^ (cherry-picking
    that one will conflict, to be resolved with regular git tools).

    With --onto, prints the "git cherry-pick" command that applies them,
    instead of running anything. Without --onto, runs it on the current
    branch, leaving any conflicts from the second cherry-pick for the user
    to resolve. If nothing conflicts only the clean commit is used, and if
    nothing can be applied at all "Nothing to apply" is printed instead.
    """
    aoid = git_rev_parse(commit)
    assert aoid
    boid = git_rev_parse(onto or "HEAD")
    assert boid
    afiles = [ns.path for ns in git_show_numstat(aoid).numstat]
    r = cherrypick_prepare(aoid, boid, afiles)
    if git_any_staged_changes():
        raise SystemExit("refuse to run when there are staged changes")
    head_sha = git_rev_parse_head()
    try:
        patch1, patch2, patch3 = cherrypick_apply(aoid, boid, r)
    except BaseException:
        # Restore the HEAD/index we started from.
        git_set_head_and_staging(head_sha, None)
        raise
    if onto is not None:
        git_set_head_and_staging(head_sha, None)
    commits = [c for c in (patch1, patch2, patch3) if c]
    if not commits:
        print("Nothing to apply")
        return
    elif onto is not None:
        cmdline = ["git", "cherry-pick", *commits]
        print(shlex.join(cmdline))
    else:
        print("cherry-picked as:", *commits)


@subcommand
def htime_rebase(
    onto: str | None = None,
    keep_base: bool = False,
    upstream: Annotated[str | None, Pos("UPSTREAM")] = None,
) -> None:
    """Rebase, using "htime cherrypick" to handle all conflicts."""
    cmdline = ["git", "-c", "advice.mergeConflict=false", "rebase"]
    if keep_base:
        cmdline.append("--keep-base")
    if onto is not None:
        cmdline += ["--onto", onto]
    if upstream is not None:
        cmdline += ["--end-of-options", upstream]
    rc = subprocess.call(cmdline, stdout=subprocess.DEVNULL)
    while rc == 1:
        aoid = git_rev_parse("REBASE_HEAD")
        boid = git_rev_parse("HEAD")
        assert aoid
        assert boid
        afiles = [ns.path for ns in git_show_numstat(aoid).numstat]
        r = cherrypick_prepare(aoid, boid, afiles)
        subprocess.check_call(("git", "reset", "--quiet", "--hard"))
        try:
            patch1, patch2, patch3 = cherrypick_apply(aoid, boid, r)
        except BaseException:
            subprocess.check_call(("git", "reset", "--quiet", "--hard", boid))
            raise
        commits = [c[:12] for c in (patch1, patch2, patch3) if c]
        thepatch = patch3 or patch2 or patch1
        assert thepatch
        subprocess.check_call(("git", "reset", "--quiet", "--hard", thepatch))
        if len(commits) == 1:
            print(f"htime: Rebased on {boid[:12]} as {commits[0]} (near-conflict)")
        else:
            print(
                f"htime: Rebased on {boid[:12]} as {' '.join(commits)} (conflicts from other commits reverted)"
            )
        rc = subprocess.call(
            ("git", "-c", "advice.mergeConflict=false", "rebase", "--skip"),
            stdout=subprocess.DEVNULL,
        )
    if rc:
        raise SystemExit(rc)


@subcommand
def htime_swap(lineno: int, up_or_down: Literal["down", "up"]) -> None:
    """Swap the given (1-indexed) line with the neighboring commit line.

    If the two commits touch the same files with merge conflicts, split each
    commit's changes to the shared files into conflicting/clean hunks and
    emit replacement todo lines so the swap can still proceed.

    If the two commits don't make overlapping edits, but simply adjacent edits
    (e.g. commit A modifies line 10 and commit B modifies line 11),
    then this function can be used to swap the two commits
    without actually identifying any conflicting hunks.
    """
    lines = sys.stdin.read().splitlines()
    assert 1 <= lineno <= len(lines)
    targetline = parse_sequencer_line(lines[lineno - 1])
    if targetline is None or not targetline.oid:
        print(json.dumps({"message": "Please put the cursor on a 'pick' line"}))
        return
    dd = 1 if up_or_down == "down" else -1
    ix = lineno - 1 + dd
    extra = 0
    while 0 <= ix < len(lines):
        line = parse_sequencer_line(lines[ix])
        if line is None:
            extra += 1
            ix += dd
            continue
        if not line.oid:
            # exec, reset, merge -> these are dangerous
            errmsg = f"Don't want to move past '{line.verb}' command"
            print(json.dumps({"message": errmsg}))
            return
        break
    else:
        print(json.dumps({"message": "Nothing to swap with"}))
        return
    if up_or_down == "down":
        first, second = targetline, line
        first_lineno, second_lineno = lineno, ix + 1
    else:
        assert up_or_down == "up"
        first, second = line, targetline
        first_lineno, second_lineno = ix + 1, lineno
    firstfiles = [ns.path for ns in git_show_numstat(first.oid).numstat]
    secondfiles = [ns.path for ns in git_show_numstat(second.oid).numstat]
    bothfiles = [path for path in secondfiles if path in firstfiles]
    conflictmessage = move_conflict(up_or_down, targetline.oid, line.oid, bothfiles)
    if HTIME_DEBUG:
        print(
            "move",
            up_or_down,
            targetline.oid,
            line.oid,
            bothfiles,
            conflictmessage,
            file=sys.stderr,
        )
    if conflictmessage is None:
        print(json.dumps({"movelines": 1}))
        return
    if conflictmessage.error != MERGE_CONFLICT_ERROR:
        # Only a plain merge conflict can be worked around by splitting hunks;
        # other reasons (non-commutative, cancelling, ...) abort with a message.
        print(json.dumps({"message": str(conflictmessage)}))
        return
    result1, result2, result3, result4 = htime_split_inner(
        first.oid,
        second.oid,
        firstfiles,
        secondfiles,
        bothfiles,
        conflictpaths=conflictmessage.paths,
        firstsubj=first.suffix,
        secondsubj=second.suffix,
    )
    replace_first: list[SequencerLine] = []
    replace_second: list[SequencerLine] = []
    if result1 is not None:
        replace_first.append(
            targetline.update(verb="pick ", oid=result1[0], suffix=result1[1])
        )
    if result2 is not None:
        replace_first.append(
            targetline.update(verb="pick ", oid=result2[0], suffix=result2[1])
        )
    if result3 is not None:
        replace_second.append(
            targetline.update(verb="pick ", oid=result3[0], suffix=result3[1])
        )
    if result4 is not None:
        replace_second.append(
            targetline.update(verb="pick ", oid=result4[0], suffix=result4[1])
        )
    # Emit a Vim command to move the cursor without updating the jump list.
    cursormove = len(replace_first) + len(replace_second) + extra - 1
    if up_or_down == "down":
        movement = f"norm {cursormove}j"
    else:
        movement = f"norm {cursormove}k"
    replace_second_line = {
        "lineno": second_lineno,
        "s": "\n".join(map(str, replace_second)),
    }
    replace_first_line = {
        "lineno": first_lineno,
        "s": "\n".join(map(str, replace_first)),
    }
    # Emit replacements in the order they should be applied, namely
    # second before first, as the line numbers below the replacements
    # may shift around.
    replacements = [replace_second_line, replace_first_line]
    print(json.dumps({"replacements": replacements, "command": movement}))


if __name__ == "__main__":
    if sys.argv[1:] == ["--test"]:
        run_tests()
    else:
        main()
