# ansel

[![CI](https://github.com/EvanWAppel/ansel/actions/workflows/ci.yml/badge.svg)](https://github.com/EvanWAppel/ansel/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Incrementally caption and tag your macOS Photos library — in short sessions
spread over months — without ever losing your place. Progress lives in a local
SQLite database keyed by photo UUID, so you can quit at any time (including
Ctrl-C) and pick up exactly where you left off. It ships as **both a terminal
CLI and a native SwiftUI/PhotoKit macOS app** that share the same progress
database, so months of review carry over between them.

Reads go through [osxphotos](https://github.com/RhetTbull/osxphotos); writes
go through [photoscript](https://github.com/RhetTbull/PhotoScript)'s
AppleScript bridge, so captions and keywords are real Photos edits that sync
with iCloud.

![ansel CLI — a tour of the command surface](docs/cli-demo.gif)

Two front-ends, one schema:

- **CLI** (Python) — this README.
- **Native macOS app** (SwiftUI + PhotoKit) — see [`macapp/README.md`](macapp/README.md).

![Ansel native macOS app — review pane](docs/app-review.png)

Design rationale and the key trade-offs are written up in
[`DECISIONS.md`](DECISIONS.md).

## Setup

Requires macOS, Python 3.12+, and [uv](https://docs.astral.sh/uv/).

```sh
cd ~/Documents/ansel
uv sync
```

**Permissions to expect on first run:**

- **Full Disk Access** — osxphotos reads the Photos library database
  directly. If loading fails with `Operation not permitted`, add your
  terminal app in System Settings → Privacy & Security → Full Disk Access,
  then fully quit and relaunch the terminal.
- **Photos automation** — the first write triggers a prompt asking to let
  your terminal control Photos. Approve it.
- **Codex CLI** (for AI suggestions, on by default) — install
  [Codex](https://github.com/openai/codex) and run `codex login` once. Or
  pass `--no-ai` to `review`/`chunk`/`random` to go without.

Run commands with `uv run ansel …`, or `source .venv/bin/activate` once per
shell and call `ansel …` directly. Either way, by default `config.toml` and
`photo_review.db` are read from the current directory, so run from the project
directory or point at them explicitly:

```sh
ansel --db ~/ansel/family.db --config ~/ansel/family.toml review
```

Each flag has an env var — `ANSEL_DB`, `ANSEL_CONFIG` — and a flag beats its
env var; `~` is expanded, but the directory must already exist.

ansel reads whichever library Photos last opened, and writes go to the library
Photos has open, so the two always agree. To work through a second library,
open it in Photos (hold Option while launching Photos to choose one) and give
it its own `--db` so progress doesn't mix.

## Commands

```sh
ansel review                # everything unreviewed, oldest first (--no-ai: no Codex)
ansel chunk --month 2024-05 # one month only — a natural finish line
ansel random --count 20     # a random batch from any period
ansel stats                 # progress totals + per-month breakdown
ansel stats --json          # the same, as one JSON object (for charting/diffing)
ansel export --csv [PATH]   # dump the progress DB as CSV (stdout if no PATH)
ansel errors                # photos whose Photos write failed, with how to fix each
ansel redo <uuid>           # clear one photo's status to review it again
```

## A review session

For each photo, ansel opens a preview — still images in a floating Quick Look
window, videos autoplaying in QuickTime Player — then returns focus to the
terminal so you can type without clicking back. It prints the filename, date,
albums, and any existing caption/keywords, then prompts twice:

**1. Caption** — your options:

| Input        | Effect                                                  |
| ------------ | ------------------------------------------------------- |
| any text     | becomes the photo's caption; keywords prompt follows    |
| Enter        | accept the AI draft caption (blank skips when there's no draft) |
| `s`          | skip this photo                                         |
| `d`          | mark for deletion (see below)                           |
| `u`          | undo the previous photo's answer and go back to it (repeatable) |
| `q`          | quit the session; everything answered so far is saved   |

**2. Keywords** — comma-separated. Tokens matching a shortcut in
`config.toml` expand to the full keyword; anything else passes through
freeform, and the two mix freely:

```
Keywords (shortcuts + freeform, comma-separated): g, t, beach house
→ guitar, travel, beach house
```

Keywords are merged with any the photo already has, never replaced. Progress
commits after every photo, so interrupting never loses work.

### AI suggestions

By default, Codex drafts a caption and keywords for each still photo, and
they become the prompts' defaults:

```
Caption (Enter=accept, s=skip, d=delete, q=quit) [Two dogs running on a beach]:
Keywords (Enter=accept, +more to add, - for none, or type your own) [dog, beach, travel]: + g
→ dog, beach, travel, guitar
```

Press Enter to accept or type to replace. For keywords, start with `+` to add
to the draft, or enter `-` for none. Codex is asked to reuse your existing
keywords when they fit, so tags stay consistent. Those are your `config.toml`
shortcut keywords, plus the 30 keywords used most across your library.

How it works: ansel converts the photo to a JPEG no larger than 1024px, going
through BMP so that GPS location and camera EXIF data are removed. It then runs
`codex exec` on the JPEG under your own Codex login. The session is ephemeral,
your Codex config, MCP servers and rules are ignored, and the shell, apps,
plugins and browser tools are turned off, so Codex can only look at the image.
**Each still photo, minus its metadata, is sent to OpenAI, along with that
keyword list.** Videos and photos with no local file get no suggestion.
Photos in your **Hidden** album are never sent: they still come up for
review, marked "(hidden — no AI suggestion)", and their keywords are left out
of the list. Keywords containing commas or control characters, or longer than
50 characters, are left out too.

A suggestion takes about 10 seconds, so ansel works two photos ahead while
you review. If you catch up, a spinner shows; press any key to carry on
without the suggestion. If Codex fails, ansel prints the reason and you
caption that photo yourself. After 3 failures in a row (for example, when
you're not logged in), AI turns off for the rest of the session. `--no-ai`
turns it all off.

Photos whose originals aren't on disk (iCloud "Optimize Storage") preview
from a local derivative when one exists; otherwise ansel says so and you can
caption blind or skip. (A video that hasn't been downloaded may only have a
still-image derivative locally, so it previews as an image rather than
playing.)

### Undo

`u` at the caption prompt reverts the previous photo and shows it again.
Press it again to keep stepping back through this session:

- **captioned:** the photo's original caption and keywords are restored in
  Photos. Keywords ansel added are removed, and ones it already had are kept.
- **skipped:** the skip is forgotten.
- **marked for deletion:** the mark is forgotten, but the photo stays in
  "Marked for Deletion". Photos can't remove a photo from an album without
  rebuilding the album, so remove it there by hand.
- **failed write:** the original caption and keywords are restored, in case
  part of the write went through, and the error is cleared.

After the last photo, ansel asks `Done — Enter to finish, u to undo the last
photo`, so the final answer can be undone too. Undo works only within a
session. Afterwards, use `ansel redo <uuid>` to review a photo again.

Two things to know:

- Undo restores the photo as it was when the session loaded. Any edits you
  made to that photo by hand in Photos during the session are overwritten.
- Restoring a photo to no keywords or no caption can take a few seconds,
  because photoscript checks and retries the change.

### Skipping: permanent vs. "ask me later"

In `review` and `chunk`, a skipped photo never comes up again (use
`ansel redo <uuid>` to bring one back). In `random` sessions, skips
resurface after a week — there, a skip just means "not now."

### Deleting photos

Photos' AppleScript interface can't delete media items, so `d` adds the
photo to a **"Marked for Deletion"** album instead. Every so often, open
that album in Photos, select all (⌘A), and delete — they go to Recently
Deleted as usual.

### When a write fails

AppleScript bridge calls occasionally fail. The photo is logged with status
`error` (message included) instead of crashing your session, and it's
excluded from future sessions until you `ansel redo <uuid>` it.

For the common causes, ansel explains how to fix it before showing the raw
message: the Automation permission wasn't granted, Photos isn't running, or
Photos timed out. A "photo not found" failure is ambiguous (photoscript reports
any failure to reach Photos that way), so the advice covers both a deleted photo
and a missing permission. `ansel errors` lists every
failed photo with that advice, and `stats` reminds you when there are any.

If a failure looks like it will hit every photo (missing permission, Photos not
running), or two writes fail in a row, ansel asks whether to keep going, so you
don't type captions that can't be saved. Answer `n` to stop with your progress
saved. A session with any failures ends by counting them instead of 🎉.

## Config

`config.toml` is created with example shortcuts on first run; edit freely.
Keys aren't limited to single letters.

```toml
[shortcuts]
g = "guitar"
f = "food"
t = "travel"
```

## Files

- `photo_review.db` — SQLite progress (UUID, status, caption, keywords,
  error, timestamp). Delete it to start over from scratch.
- `config.toml` — keyword shortcuts.
- `PRD.md` — design notes and product spec.

## Development

```sh
uv run pytest        # pure-logic tests only — they never touch your Photos library
uv run ruff check .
```
