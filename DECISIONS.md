# Decisions

An append-only log of the design choices that had a real trade-off — what was
chosen, what was rejected, and why. Newest last.

## Writes go through AppleScript, not the Photos database directly

**Chose:** Write captions and keywords via the Photos AppleScript interface
(`photoscript` in the CLI, a direct `osascript` bridge in the macOS app).
**Rejected:** Editing the Photos SQLite database (`Photos.sqlite`) in place.

Reads are cheap and safe to do directly (that's what `osxphotos` and PhotoKit
do), but writing to the Photos database out-of-band risks corrupting the library
and does not trigger the iCloud sync machinery — edits would be invisible to
other devices and could be clobbered. AppleScript is the only interface Apple
sanctions for setting `description` and `keywords`, so edits are treated as real
user edits and sync normally. The cost is that AppleScript is slow and
occasionally fails; that's handled by committing after every photo and recording
failures as an `error` status instead of crashing the session.

## Progress lives in SQLite, keyed by photo UUID

**Chose:** A local SQLite table `(uuid, status, caption, keywords, error,
reviewed_at)`. **Rejected:** A JSON/flat-file log, or no persistence (re-scan
each run).

The whole point of the tool is *incremental* review over months, so resumability
is the core feature, not an add-on. Photo UUIDs are stable across launches and
across the CLI/app boundary, which makes them a natural primary key. SQLite gives
per-photo commits (so Ctrl-C never loses work) and cheap set queries
("everything unreviewed, oldest first") without loading the whole library into
memory. A flat file would force a full rewrite per commit and make the "skipped
more than a week ago comes back" query awkward.

## Two front-ends (CLI + native app) share one schema, not one codebase

**Chose:** Keep the Python CLI, and add a SwiftUI/PhotoKit app that reuses the
*same* `photo_review.db` schema so progress migrates between them. Pure logic in
the app lives in a UI-free `AnselCore` Swift package. **Rejected:** Rewriting the
CLI away, or sharing code across the language boundary (e.g. embedding Python).

The CLI was already working and battle-tested against a real library; throwing it
away to chase a GUI would have discarded months of accumulated progress and a
known-good write path. Making the app schema-compatible instead means the app is
an *incremental* rewrite — you can move to it (via "Import progress…") without
losing history, and both front-ends stay useful. Sharing a schema rather than a
binary keeps each side idiomatic (Click + osxphotos on one side, PhotoKit +
Swift on the other) at the cost of porting the pure logic once — which is exactly
what `AnselCore` and its 40-check runner exist to keep honest.

## macOS app builds without Xcode

**Chose:** A `build.sh` that compiles the SwiftUI + PhotoKit app with the Command
Line Tools `swiftc` and ad-hoc code-signs it; XcodeGen and a full Xcode project
are optional. **Rejected:** Requiring Xcode + a checked-in `.xcodeproj`.

A committed `.xcodeproj` is noisy in diffs and easy to let drift; requiring Xcode
raises the barrier to build and review. Compiling with the CLT toolchain keeps
the repo small (the project is generated, not stored) and makes CI able to verify
the pure logic (`swift run ansel-core-check`) without an Xcode setup step. The
trade-off is that `build.sh` reimplements a little of what Xcode does for free
(bundle assembly, signing), which is acceptable for a personal/local app.

## `stats --json`, with progress messages on stderr

**Chose:** `--json` as the flag name, and sending the "Loading Photos library…"
notice to stderr for every command. **Rejected:** the backlog's `--stats-json`
name, and keeping the notice on stdout with a JSON-only special case.

Repeating "stats" in the flag adds nothing, and `--json` is the usual convention.
Machine-readable output is only useful if stdout holds nothing else. Sending
progress messages to stderr everywhere is one simple rule, rather than
branching per command. The cost is a small behavior change: anyone who captured
`ansel review` stdout would no longer see the loading line in it.

## "Invalid photo id" is treated as ambiguous, not as "deleted"

**Chose:** Classify photoscript's `Invalid photo id` as *not found*, with advice
that covers both a deleted photo and an unreachable Photos (no Automation
permission, Photos busy), and always offer `ansel redo`. **Rejected:** Treating
it as "photo deleted, nothing to retry", and adding a separate existence check
before each write to tell the two apart.

photoscript's `photoExists` wraps the lookup in `try … on error return false`,
so every AppleScript failure on the write path — most often a missing
Automation permission on first run — surfaces as `Invalid photo id`. Calling it
"deleted" would hide the one command that recovers the photo. A pre-write
existence check would separate the cases, but it costs an extra bridge round-trip
per photo and adds bridge code, all to make a rare message (a photo deleted
mid-session) slightly more precise.

## Ask to stop after a systemic failure or two failures in a row

**Chose:** After a bridge failure that is clearly systemic (Automation permission,
Photos not running), or after 2 bridge failures in a row of any kind, ask "keep
going?", defaulting to no. **Rejected:** Stopping the session outright, and a
single "N failures in a row" rule that ignores the error type.

A missing permission makes every later write fail, so carrying on just wastes
captions the user types. Stopping outright, though, takes away the option to push
on deliberately (say, while fixing Photos in another window). An "N in a row"
rule on its own would be simpler, but it lets a known-systemic error cost
several captions before it kicks in. The streak rule is still needed because,
on the write path, a missing permission usually shows up as the ambiguous
"Invalid photo id" rather than −1743. Skips don't reset the streak, because a
skip never talks to Photos and so says nothing about whether it's reachable.

## Multiple libraries: separate `--db`, no `--library` flag

**Chose:** Configurable `--db`/`--config` (+ `ANSEL_DB`/`ANSEL_CONFIG`) only; to
work on another library, open it in Photos and use its own `--db`.
**Rejected:** A `--library` flag that points osxphotos reads at a given
`.photoslibrary`.

With no path, osxphotos reads the library Photos *last opened* — not a fixed
system library — so switching libraries in Photos already moves reads, and
AppleScript writes always go to the library Photos has open. A `--library` flag
would add exactly one new state: reading one library while writing to another.
photoscript can't target a library by path, so that mismatch can't be prevented,
only warned about, and it isn't harmless — the first `d` creates a stray
"Marked for Deletion" album in the wrong library, and every failed write is
recorded as `error` until cleared with `ansel redo`.

## AI suggestions: Codex CLI, pre-filled prompts, on by default

**Chose:** Shell out to `codex exec` (read-only sandbox, ephemeral, throwaway
cwd, JSON output schema), with the draft as the prompt defaults during review,
prefetched 2 photos ahead, on by default with `--no-ai`. **Rejected:** the
OpenAI API through the `openai` SDK; an unattended `ansel autotag` batch that
writes straight to Photos; a batch-then-approve queue stored in the DB; waiting
for each suggestion inline.

The Codex CLI runs on the user's existing login, so there is no API key to
store, scope or cap. The cost is about 10 seconds per photo and a dependency on
an installed, logged-in CLI. Prefetching hides most of the latency without the
DB changes a batch queue would need, and those changes would break schema
parity with the mac app. Pre-filling keeps the human looking at every photo
before anything syncs to iCloud. An unattended batch would be faster, but its
mistakes would land straight in the library. On-by-default sends every
reviewed still photo to OpenAI; the user accepted that explicitly, and
`--no-ai` is the opt-out.

To keep what is sent down to the pixels, the image goes through BMP, which
drops EXIF. A direct `sips` JPEG conversion was tested and kept the GPS
coordinates. Codex also runs with `--ignore-user-config`, so the model can't
reach the user's MCP servers, and with its shell and other tools disabled. The
cost is that ansel can't use Codex config such as a preferred model.

## Load with osxphotos' private `_skip_searchinfo`, failing loudly

**Chose:** `PhotosDB(_skip_searchinfo=True)`, with no fallback, and a lower
bound of `osxphotos>=0.75.9`. **Rejected:** staying on the public API; catching
a `TypeError` and falling back to the normal load; a date-bounded query for
`chunk --month`.

Profiling a 5.4k-photo library (fresh processes, alternating, 3 rounds) showed
that building `PhotosDB()` was the only real cost, at 2.1s. Most of that was
search info (Photos' ML labels), which ansel never reads. Skipping it took
0.8s, cut peak memory from 300 MB to 175 MB, and gave a byte-identical
fingerprint of every field ansel reads. The flag is private, so an osxphotos
upgrade could remove it. A fallback would hide that and quietly bring back the
slow load, so ansel raises instead, and the version floor marks the version
tested. The date-bounded query was measured too, and it saved nothing (0.02s
either way), because filtering in memory is already nearly free.

## Undo: in-session only, and the deletion album is never rebuilt

**Chose:** a `u` key that steps back through the current session, using the
"before" caption and keywords osxphotos already holds in memory. Undoing a
delete leaves the photo in "Marked for Deletion" and says so. **Rejected:** an
`ansel undo` command that works after the session; using photoscript's
`Album.remove()` to take the photo out of the album automatically.

An undo after the session would need the "before" values stored, which means
new schema in a DB the mac app shares, to cover a case `ansel redo` mostly
handles already. To cover the last photo, the session ends with a finish
prompt, which costs every session one extra Enter. `Album.remove()` doesn't remove anything:
Photos' AppleScript can't do that, so photoscript deletes the album and builds
a new one without the photo. That is slow on a big album, changes the album's
identity, and could leave it broken if the bridge fails partway. Asking the
user to remove one photo by hand is cheap and safe.

## Keyword suggestions go into the AI prompt, not onto the screen

**Chose:** add the library's 30 most-used keywords to the vocabulary Codex is
asked to prefer, after the shortcut keywords. **Rejected:** printing the top
keywords above the Keywords prompt (the original backlog item); doing both;
dropping the idea.

With AI drafting on by default, the keyword the user is most likely to accept
is the one in the draft. So the most useful place for "what you usually call
things" is the model's instructions, which keeps tags consistent without
adding text to every prompt. The cost is that the keyword list now goes to
OpenAI with every photo. The notice says so, and `--no-ai` still sends
nothing. Counting over the whole library rather than the session's month
means `chunk` now loads everything and filters by month afterwards, which
profiling showed costs well under 0.1s.

**Follow-up (review):** photos in the Hidden album are never sent to AI.
osxphotos' `photos()` only leaves out trashed photos, so since AI suggestions
went in, hidden photos had been sent to Codex like any other. **Chose:** still
review hidden photos, with no draft and their keywords left out of the
vocabulary. **Rejected:** dropping hidden photos from ansel entirely (the
simplest privacy story, but then they can't be captioned at all); and leaving
them as they were.

