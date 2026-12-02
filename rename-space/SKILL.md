---
name: rename-space
description: Rename Herdr spaces after the work in them, as "[project] topic". Reads every agent's last 5 prompts and last 5 replies (or a plain terminal's last screen lines) and asks Claude Haiku for a short topic. Renames the current space by default, every space with `all`. Use when the user asks to rename, tidy, retitle or name their Herdr space or spaces, says the sidebar is full of duplicate names like "facepop", "facepop", or invokes /rename-space.
---

# Rename spaces

Run the script; do not gather messages, read panes or call Haiku yourself.
The script pulls the spaces and the pane text itself and passes Haiku only that text, with no tools, so Haiku cannot run anything.

```sh
S=<this skill's dir>/scripts/rename_spaces.py
python3 "$S" --apply                 # the space this terminal is in (the default)
python3 "$S" --all --apply           # every space with an agent
python3 "$S" --space facepop --apply # these spaces, by id or current name (repeatable)
python3 "$S"                         # any of the above without --apply: propose only
python3 "$S" --show-context          # print what Haiku would read, without calling it
```

## Steps

1. Pick the scope from the skill's arguments: `all` means `--all`, a space name or id means `--space <it>`, nothing means the current space.
2. Run with `--apply`, unless the user only asked what the names would be.
3. Show the user the script's table as it is (old name, new name, status), and the undo commands it prints after `--apply`.
4. Stop there.
   Do not rename spaces by hand, re-run for "better" names, or edit a name unless the user asks.
   For a name they dislike, rename it to their choice with `herdr-app do space.rename --id <id> --name "<name>"`.
