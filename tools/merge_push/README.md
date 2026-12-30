# No push to main without the merge slot (kittrial-k5jl)

`pre-push` is a git hook. It lets a push to the protected branch through only while **you hold the merge slot for
exactly the commit you push**. It is the net below the typed command: when a `merge-acquire` was refused and the command
line went on all the same, the push stops here.

A push to the protected branch passes only if all of this holds:

- the holder of the slot is the configured actor;
- the slot was taken with a `head`, and that head is the commit that is pushed;
- the push is a fast-forward of what the remote has (a branch the remote doesn't have yet needs only the first two).

It also refuses to delete the branch, and to push while the remote's commit isn't known here ("fetch first"). In doubt it
refuses: a missing setting, no Python, an error of the client, no answer in 30 seconds or an answer it doesn't expect.
When one ref of a push is refused, git sends none of them. Pushes of other branches and of tags don't ask the kit at all.
Each refusal is one line that starts with `pre-push: refused:` and says what to do next.

## Settings

They are git's own, set in the clone you push from. Use whole paths; on Windows, forward slashes or backslashes both work.

| setting | what it is |
|---|---|
| `orchestra.mergeKit` | the folder of a kit that has `tools/merge_push/`; its `coordination.py` asks for the slot |
| `orchestra.mergeConfig` | the client configuration, one for `ssh` or `local`; with one for HTTP every push to the protected branch is refused. The hook passes on its path and doesn't read it |
| `orchestra.mergeProject` | the project whose merge slot counts |
| `orchestra.mergeActor` | the actor you take the slot as |
| `orchestra.mergePython` | a Python 3.10 or newer |
| `orchestra.mergeBranch` | the protected branch, by its full name; `refs/heads/main` if not set |

```sh
git config orchestra.mergeKit "/path/to/kit"
git config orchestra.mergeConfig "/path/to/client.local.json"
git config orchestra.mergeProject example
git config orchestra.mergeActor alex/session1
git config orchestra.mergePython python3
```

On Windows, give the whole path of the Python:

```sh
git config orchestra.mergePython "C:/Program Files/Python312/python.exe"
```

The hook hasn't been used on Windows yet: try one push of each kind before you rely on it.

`mergeKit` must not be the tree you push from, nor lie in it: take an installed release or a separate clone. Otherwise the
pushed tree answers for itself. This holds above all for whoever pushes the kit's own repository.

No program is taken from the pushed tree either: with `python3` as setting the system's Python is meant, even while an
environment inside the tree is active; if you want that one, give its whole path.

`mergeBranch` decides for every push whether the kit is asked. If it isn't the full name of a branch, every push is
refused until it is.

## Installing it

Run this in the clone, after the settings (on Windows in Git Bash). It copies the hook to the place where git looks for it,
and never over a `pre-push` that is there already:

```sh
hook=$(git rev-parse --git-path hooks/pre-push)
if [ -n "$(git config --get core.hooksPath)" ]; then
    echo "Nothing copied: core.hooksPath is set, see the README."
elif [ -e "$hook" ] || [ -L "$hook" ]; then
    echo "Nothing copied: there is a pre-push already, see the README."
else
    mkdir -p "$(dirname "$hook")" &&
        cp "$(git config --get orchestra.mergeKit)/tools/merge_push/pre-push" "$hook" && chmod +x "$hook"
fi
```

It is a copy, so copy it again when the kit's hook changes.

**Then see that it is in force.** This asks git to delete the protected branch of this same clone, as a dry run: it changes
nothing and needs no network. Keep the `--dry-run`.

```sh
git push --dry-run . :refs/heads/main
```

It must end with `pre-push: refused: this push would delete refs/heads/main`. If git prints `[deleted]` instead, no hook
ran. (Put your own branch there if you set `mergeBranch`; it must exist in the clone.) Run it again whenever a tool
has set up hooks of its own.

**`core.hooksPath`.** Don't point it at a folder of the working tree, such as this one: when you check out a commit that
doesn't have the folder yet, git finds no hook, says nothing and pushes. If it is set already, ask whoever set it. Where it
names a folder outside every working tree, copy the hook there by hand; it then counts for each repository with that setting.

**You have a `pre-push` of your own.** Keep it: rename it to `pre-push-own`, copy the kit's hook beside it as
`pre-push-merge-slot`, and write a `pre-push` that gives both the same lines (all three executable):

```sh
#!/bin/sh
lines=$(cat)
[ -n "$lines" ] || exit 0
here=$(dirname "$0")
printf '%s\n' "$lines" | "$here/pre-push-own" "$@" || exit 1
printf '%s\n' "$lines" | "$here/pre-push-merge-slot" "$@"
```

## What it does not do

- `git push --no-verify` goes past it, and so does another value for a setting on the command line (`git -c`). That is
  then a decision, not a slip.
- Another clone isn't guarded until the hook is installed there, and a merge on the forge's own page never comes by here.
- Between the look and the push the slot can be given back by the same actor, or released by a project owner or
  administrator.
- It compares holder and head, not the `target` the slot was taken for.
- It doesn't look at the approval again: a hold, or an approval withdrawn after the slot was taken, isn't seen.
- Names are compared as text: a second name for the protected branch at the remote isn't guarded.
- A folder of the tree that `PATH` names by another whole path isn't recognised: through a link, with `..` or a doubled `/`
  in it, or by its real name when you entered the tree through a link.
- Whatever calls this hook must hand on git's lines unchanged. With no lines there is nothing to judge, and it passes. Run
  the command that shows the hook again after every change to such a caller.
- On Windows a client that is stopped after 30 seconds can leave its `ssh` running for a while.
