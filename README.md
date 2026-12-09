# Reorder git rebase -i commits safely

The `htime.py` script can be used on a "git rebase todo list" to edit diffs safely, and to move a commit as far up or down as it can go in the sequence.

* `htime.py update --rebaseline "pick COMMIT" --result "$(htime.py write --rebaseline "pick COMMIT" < patch)" < git-rebase-todo` - update git-rebase-todo, replacing the "pick COMMIT" line with a new line matching the diff in "patch" (which should be a modified version of `git show --full-index --stat -U3 COMMIT --`.
* `htime.py move --lineno N --up-or-down DIR < git-rebase-todo` - update git-rebase-todo, moving the given line (1-indexed) as far up or down as it can go.
* `htime.py swap --lineno N --up-or-down DIR < git-rebase-todo` - update git-rebase-todo, swapping the given line (1-indexed) with the one above/below as much as possible, breaking commits as needed.
* `htime.py cherrypick COMMIT [--onto ONTO]` - cherry-pick COMMIT onto the --onto commit (default: HEAD), splitting hunks so as many hunks of COMMIT as possible apply cleanly: prints (with `--onto`) or runs (without `--onto`) the resulting `git cherry-pick` command(s), first the clean hunks, then any conflicting leftovers whose conflicts can be resolved with regular git tools.

The script's command-line interface is designed to be integrated into Vim, but hopefully the interface is general enough that the Vim-specific plugin can be easily ported to another editor.

To install the Vim plugin, add the following to your `.vimrc`:

```
source ~/path/to/hammertime/vimplugin.vim
```

The Vim plugin binds the following three keys in the `gitrebase` filetype (used for the git rebase todo list):

* `\j` - move current line as far down as possible.
* `\k` - move current line as far up as possible.
* `\J` - swap current line with the one below.
* `\K` - swap current line with the one above.
* Enter - open the current line's diff in a new patch, which can be edited and saved with `:wq`.
