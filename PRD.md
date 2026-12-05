# ansel

A CLI for incrementally captioning and tagging a macOS Photos library, designed
for short sessions spread over months. Progress is tracked in a local SQLite
database keyed by photo UUID (stable across launches), so you can quit at any
time — including Ctrl-C — and pick up exactly where you left off.

Reads go through [osxphotos](https://github.com/RhetTbull/osxphotos); writes go
through [photoscript](https://github.com/RhetTbull/PhotoScript)'s AppleScript
bridge, so captions and keywords are treated as real edits and sync with iCloud.

## Setup

Requires macOS, Python 3.12+, and [uv](https://docs.astral.sh/uv/).

```sh
uv sync
```

### macOS permissions on first run

- **Photos automation access** — the first time a caption is written, macOS
  asks to allow your terminal to control Photos. Approve it, or every write
  fails. (Manage later in System Settings → Privacy & Security → Automation.)
- **Full Disk Access** — osxphotos reads the Photos library database directly;
  if loading fails with a permissions error, grant your terminal app Full Disk
  Access in System Settings → Privacy & Security → Full Disk Access.
- Photos should be open (photoscript will launch it otherwise), and the first
  library load on a big library can take a minute.

## Usage

```sh
uv run ansel review                # review all unreviewed photos, oldest first
uv run ansel chunk --month 2024-05 # review just one month — a natural finish line
uv run ansel random [--count 20]   # a random batch from any period (see below)
uv run ansel stats [--json]        # progress totals + per-month breakdown
uv run ansel export --csv [PATH]   # dump the progress DB as CSV (stdout if no PATH)
uv run ansel errors               # failed writes, each with a fix + `redo` hint
uv run ansel redo <uuid>           # clear a photo's status to review it again
```

### The review loop

For each photo, ansel opens a preview and shows the filename, date, albums, and
any existing caption/keywords, then prompts. Still images open in a floating
Quick Look window (`qlmanage -p`); videos autoplay in QuickTime Player. In both
cases focus is handed back to whichever app was frontmost (the terminal) once
the preview window appears, so captions and keywords can be typed without
clicking back.

- **Caption** — type one, or leave blank to skip the photo, `d` to mark it for
  deletion, or `q` to quit cleanly. Progress is committed after every photo,
  so quitting (or Ctrl-C) never loses work. (A caption that is literally just
  `d` or `q` isn't possible — anything longer works.)
- **Keywords** — comma-separated; single-letter shortcuts from `config.toml`
  mix freely with freeform entries. With the default config, `g, beach day, t`
  becomes `guitar, beach day, travel`. Keywords are merged with any the photo
  already has.

Photos whose originals aren't on disk (iCloud "Optimize Storage") fall back to
a local derivative for preview; if nothing is available locally, ansel says so
and you can caption blind or skip.

### Random sessions

`ansel random` pulls a random batch (default 20, `--count` to change) from the
whole library — no month-picking required. Eligibility differs from
`review`/`chunk` in one way: photos **skipped more than a week ago come back**,
so in a random session a skip means "not now, ask me again later" rather than
"never". Captioned (`done`), marked-for-deletion, and errored photos never
resurface. `review` and `chunk` still treat skips as permanent.

### Deleting photos

Photos' AppleScript interface can't delete media items, so `d` instead adds
the photo to a **"Marked for Deletion"** album (created automatically) and
records status `delete`. Every so often, open that album in Photos, select
all (⌘A), and delete — that's the only step macOS allows ansel to hand you.
Deleting photos from the album in Photos sends them to Recently Deleted as
usual.

If an AppleScript write fails, the photo is logged with status `error` (with
the message) instead of crashing the session; retry it later with
`ansel redo <uuid>`. Photos with status `error` are excluded from future
sessions until you `redo` them.

## Config

`config.toml` is created with example shortcuts on first run:

```toml
[shortcuts]
g = "guitar"
f = "food"
t = "travel"
```

Edit freely; keys aren't limited to single letters.

## Files

- `photo_review.db` — SQLite progress database (UUID, status, caption,
  keywords, error, timestamp). Delete it to start over.
- `config.toml` — keyword shortcuts.

## Development

```sh
uv run pytest        # pure-logic tests only — they never touch your Photos library
uv run ruff check .
```

## Requirements: AI suggestions (2026-11-28)

Goal: tagging is the slow part of a session, so let AI do the first draft and
keep the human as the reviewer.

- **Engine:** the Codex CLI (`codex exec -i`), on the user's existing Codex
  login. No API key for ansel to manage.
- **Workflow:** pre-fill during review. The AI's caption and keywords are the
  prompt defaults. Nothing reaches Photos without the user seeing the photo and
  pressing Enter (or editing).
- **Output:** a draft caption plus keywords. Keywords are freeform, but Codex
  is asked to reuse `config.toml` shortcut expansions when they fit.
- **Caption prompt:** Enter accepts the draft and `s` skips. With no draft
  (AI off, failed, or skipped), blank still skips as before.
- **Keywords prompt:** Enter accepts, typing replaces, a leading `+` adds to
  the draft, and `-` means none. Only typed text goes through shortcut
  expansion.
- **Latency:** prefetch the current photo and the next 2 in background
  workers. Drop jobs for photos already passed. If one isn't ready, show a
  spinner; any key moves on without it, and keys typed while waiting are
  discarded. Quitting kills in-flight Codex calls.
- **Failures:** show the reason and continue by hand. After 3 failures in a
  row, AI turns off for the rest of the session.
- **Default:** on. `--no-ai` on `review`/`chunk`/`random` turns it off. If AI
  is on and `codex` isn't installed, fail before loading the library.
- **Privacy:** only still images are sent, as a ≤1024px JPEG made with `sips`
  (which also covers HEIC). The conversion goes through BMP, so no EXIF, GPS or
  camera metadata is sent. Codex runs ephemeral, with user config, rules and
  tools (shell, apps, plugins, browser) off, so it sees only the image.
  Videos and photos with no local file get no suggestion.
- **Out of scope:** the macOS app, batch/unattended tagging, recording in the
  DB whether a caption came from the AI (it would change the shared schema).

## Requirements: undo (2026-11-28)

- `u` at the caption prompt, in session only, steps back one photo per press.
  After the last photo, a finish prompt (`Enter` to finish, `u` to undo) lets
  the final answer be undone too.
- Captioned photo: write back its original caption and keywords exactly, then
  clear its DB row.
- Failed write: restore the original as well, in case part of it landed.
- Skipped, deleted or failed-delete photo: clear the DB row only. A deleted
  photo stays in "Marked for Deletion", and the user is told to remove it by
  hand.
- Revisiting a photo reuses its AI outcome, so a failure is never counted
  twice. Undoing an error also rolls back the failure streak.
- If the restore fails, nothing changes, the reason is shown, and the session
  stays on the current photo.
- Out of scope: an `ansel undo` command after the session, rebuilding the
  deletion album, and any DB schema change.

## Requirements: keyword vocabulary (2026-11-29)

- Codex's "prefer these keywords" list is the `config.toml` shortcut
  expansions first, then the library's 30 most-used keywords (most frequent
  first, ties alphabetical, no duplicates).
- Counted over the whole loaded library, including in `chunk --month`.
- The keyword list goes to OpenAI with each photo, and the "AI suggestions
  on" notice says so.
- Hidden photos are left out of the count. Keywords containing commas or
  control characters, or over 50 characters, are dropped from the prompt.
  Vocabulary keywords may keep their case.
- **Hidden photos (all AI):** never sent to OpenAI. They still come up for
  review, with no draft and a "(hidden — no AI suggestion)" note.
- Out of scope: showing keywords at the prompt.

