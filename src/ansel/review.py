"""The interactive review loop."""

from __future__ import annotations

import contextlib
import itertools
import logging
import os
import select
import sys
import termios
import tty
from collections.abc import Generator
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection
from typing import TYPE_CHECKING, Protocol

import click

from ansel import db, report
from ansel.config import Config, expand_keywords
from ansel.photos import (
    DELETION_ALBUM,
    Preview,
    display_path,
    is_video,
    mark_for_deletion,
    open_preview,
    restore_metadata,
    write_metadata,
)
from ansel.suggest import LOOKAHEAD, Suggestion

log = logging.getLogger(__name__)

# Failures that will hit every remaining photo until the user fixes something.
SYSTEMIC_KINDS = frozenset({"permission", "not-running"})
# Bridge failures in a row (skips don't count either way) before asking to stop;
# catches a systemic cause that surfaced ambiguously (e.g. "Invalid photo id").
FAILURE_STREAK_LIMIT = 2
# AI suggestion failures in a row (e.g. Codex not logged in) before turning AI off.
AI_FAILURE_LIMIT = 3
# Asked after the last photo, so it can still be undone.
FINISH_PROMPT = "Done — Enter to finish, u to undo the last photo"


if TYPE_CHECKING:
    import osxphotos


class Suggester(Protocol):
    """What the loop needs from ``suggest.Prefetcher``."""

    def prefetch(self, uuid: str, path: Path) -> None: ...

    def future(self, uuid: str) -> Future[Suggestion] | None: ...

    def retain(self, uuids: set[str]) -> None: ...


@dataclass(frozen=True)
class Step:
    """One answered photo, with what it looked like before, so `u` can revert it."""

    index: int
    uuid: str
    status: str  # done, skipped, delete, error-write, or error-mark
    caption: str | None
    keywords: list[str]


def describe(photo: osxphotos.PhotoInfo) -> str:
    """Format a photo's filename, date, albums, and existing metadata for display."""
    date = photo.date.strftime("%Y-%m-%d %H:%M") if photo.date else "unknown date"
    albums = ", ".join(photo.albums) if photo.albums else "—"
    caption = photo.description or "—"
    keywords = ", ".join(photo.keywords) if photo.keywords else "—"
    return (
        f"{photo.original_filename} — {date}\n"
        f"  Albums:   {albums}\n"
        f"  Caption:  {caption}\n"
        f"  Keywords: {keywords}"
    )


def run_session(
    photos: list[osxphotos.PhotoInfo],
    conn: Connection,
    config: Config,
    suggester: Suggester | None = None,
) -> None:
    """Review photos one at a time, committing progress to SQLite after each.

    For every photo: open a Quick Look preview, show existing metadata, prompt
    for a caption ('s' or blank skips, 'd' marks for deletion, 'u' undoes the
    previous answer and goes back to it, 'q' quits cleanly) and keywords
    (shortcuts and freeform mixed), then write via photoscript. With a
    ``suggester``, an AI-drafted caption and keywords are the prompts'
    defaults (Enter accepts; a leading '+' adds to the drafted keywords, '-'
    clears them), worked on a couple of photos ahead of the current one.
    Repeated suggestion failures turn AI off for the session.
    AppleScript failures are logged with status 'error' instead of crashing
    the session; after one that looks systemic (or several in a row) the user
    is asked whether to keep going, unless it was the last photo anyway.
    Ctrl-C exits cleanly; everything already answered is committed.
    """
    total = len(photos)
    viewer: Preview | None = None
    streak = 0  # consecutive bridge failures
    failures = 0
    ai_failures = 0  # consecutive suggestion failures
    # Each photo's final suggestion outcome, so revisiting via `u` neither waits
    # nor counts a failure twice.
    outcomes: dict[str, tuple[Suggestion | None, bool]] = {}
    history: list[Step] = []
    i = 0  # index of the current photo

    def answered(status: str) -> None:
        """Remember the current photo's answer for undo and move to the next photo."""
        nonlocal i
        history.append(Step(i, photo.uuid, status, photo.description, list(photo.keywords)))
        i += 1

    def undo_last() -> bool:
        """Revert the most recent answer and go back to it; False if Photos refused."""
        nonlocal i, failures, streak
        step = history[-1]
        if not _undo(conn, step):
            return False
        history.pop()
        if step.status.startswith("error"):
            failures -= 1
            streak = max(streak - 1, 0)
        i = step.index
        return True

    try:
        while True:
            if i == total:
                # Last chance to undo the final photo before the session ends.
                if not history:
                    break
                choice = click.prompt(FINISH_PROMPT, default="", show_default=False)
                if choice.strip().lower() == "u":
                    undo_last()
                    continue
                break

            photo = photos[i]
            n = i + 1  # 1-based, for display
            click.echo(f"\n[{n}/{total}] {describe(photo)}")

            if viewer is not None:
                viewer.close()
                viewer = None
            if suggester is not None:
                # The previous photo stays too, so stepping back with `u` reuses its draft.
                window = photos[max(i - 1, 0) : n + LOOKAHEAD]
                suggester.retain({p.uuid for p in window})
                for upcoming in window:
                    _prefetch(suggester, upcoming)
            path = display_path(photo)
            if path is None:
                click.echo(
                    "  (preview unavailable — original not on disk; download it in Photos or skip)"
                )
            else:
                viewer = open_preview(path)

            if suggester is not None and photo.hidden:
                click.echo("  (hidden — no AI suggestion)")
            if photo.uuid in outcomes:
                suggestion, _ = outcomes[photo.uuid]
            else:
                suggestion, failed = _suggestion_for(suggester, photo.uuid)
                if suggestion is not None or failed:
                    outcomes[photo.uuid] = (suggestion, failed)
                if suggestion is not None:
                    ai_failures = 0
                elif failed:
                    ai_failures += 1
                    if suggester is not None and ai_failures >= AI_FAILURE_LIMIT:
                        click.echo(
                            f"  ! {ai_failures} AI suggestions failed in a row —"
                            " AI suggestions off for the rest of this session"
                        )
                        suggester.retain(set())
                        suggester = None

            went_back = False
            while True:
                if suggestion is not None and suggestion.caption:
                    caption = click.prompt(
                        "Caption (Enter=accept, s=skip, d=delete, u=undo, q=quit)",
                        default=suggestion.caption,
                    ).strip()
                else:
                    caption = click.prompt(
                        "Caption (blank=skip, d=delete, u=undo, q=quit)",
                        default="",
                        show_default=False,
                    ).strip()
                if caption.lower() != "u":
                    break
                if not history:
                    click.echo("  (nothing to undo yet)")
                elif undo_last():
                    went_back = True
                    break
                # Nothing to undo, or Photos refused: ask again for this photo.
            if went_back:
                continue
            if caption.lower() == "q":
                click.echo("Quitting — progress saved.")
                return
            if caption.lower() == "d":
                try:
                    mark_for_deletion(photo.uuid)
                except Exception as exc:  # AppleScript bridge calls can fail in many ways
                    db.record(conn, photo.uuid, "error", error=str(exc))
                    streak += 1
                    failures += 1
                    advice = _report_bridge_failure("marking", photo.uuid, exc)
                    answered("error-mark")
                    if n < total and should_ask_to_stop(advice, streak):
                        if not _keep_going():
                            return
                        streak = 0
                    continue
                streak = 0
                db.record(conn, photo.uuid, "delete")
                click.echo(f"  ✗ added to “{DELETION_ALBUM}” album — batch-delete it in Photos")
                answered("delete")
                continue
            if not caption or caption.lower() == "s":
                db.record(conn, photo.uuid, "skipped")
                click.echo("  · skipped")
                answered("skipped")
                continue

            if suggestion is not None and suggestion.keywords:
                keywords = _keywords_with_draft(suggestion.keywords, config)
            else:
                raw = click.prompt(
                    "Keywords (shortcuts + freeform, comma-separated)",
                    default="",
                    show_default=False,
                )
                keywords = expand_keywords(raw, config.shortcuts)

            try:
                write_metadata(photo.uuid, caption, keywords)
            except Exception as exc:  # AppleScript bridge calls can fail in many ways
                db.record(
                    conn, photo.uuid, "error", caption=caption, keywords=keywords, error=str(exc)
                )
                streak += 1
                failures += 1
                advice = _report_bridge_failure("write", photo.uuid, exc)
                answered("error-write")
                if n < total and should_ask_to_stop(advice, streak):
                    if not _keep_going():
                        return
                    streak = 0
                continue

            streak = 0
            db.record(conn, photo.uuid, "done", caption=caption, keywords=keywords)
            if keywords:
                click.echo(f"  ✓ saved ({', '.join(keywords)})")
            else:
                click.echo("  ✓ saved")
            answered("done")
        if failures:
            click.echo(
                f"\nSession finished — {failures} photo(s) failed to save;"
                " run `ansel errors` to see what to redo."
            )
        else:
            click.echo("\nAll photos in this session reviewed 🎉")
    except (KeyboardInterrupt, click.exceptions.Abort):
        click.echo("\nInterrupted — progress saved.")
    finally:
        if viewer is not None:
            viewer.close()


def _undo(conn: Connection, step: Step) -> bool:
    """Revert one answered photo; returns False (and says why) if Photos refused.

    A saved caption, and a failed write that may have partly landed, are both
    restored to the photo's original caption and keywords.
    """
    if step.status in ("done", "error-write"):
        try:
            restore_metadata(step.uuid, step.caption, step.keywords)
        except Exception as exc:  # AppleScript bridge calls can fail in many ways
            advice = report.classify_bridge_error(str(exc))
            fix = f" — {advice.fix}" if advice is not None else ""
            click.echo(f"  ! undo failed ({exc}){fix}; nothing was undone")
            return False
    db.clear(conn, step.uuid)
    note = {
        "done": " — original caption and keywords restored in Photos",
        "error-write": " — original caption and keywords restored in Photos",
        "delete": f" — it's still in “{DELETION_ALBUM}”; remove it there by hand",
        "error-mark": f" — check whether it reached “{DELETION_ALBUM}”",
    }.get(step.status, "")
    click.echo(f"  ↶ undone{note}")
    return True


def _keywords_with_draft(drafted: list[str], config: Config) -> list[str]:
    """Prompt with AI keywords as the default; Enter keeps, '+' adds, '-' clears.

    Only what the user types goes through shortcut expansion, so an AI keyword
    that happens to match a shortcut key is kept as-is.
    """
    shown = ", ".join(drafted)
    raw = click.prompt(
        "Keywords (Enter=accept, +more to add, - for none, or type your own)", default=shown
    ).strip()
    if raw == shown:
        return list(drafted)
    if raw == "-":
        return []
    if raw.startswith("+"):
        added = expand_keywords(raw[1:], config.shortcuts)
        return drafted + [k for k in added if k not in drafted]
    return expand_keywords(raw, config.shortcuts)


def _prefetch(suggester: Suggester, photo: osxphotos.PhotoInfo) -> None:
    """Start an AI suggestion for a still, non-hidden photo whose file is on disk."""
    if photo.hidden:
        return  # never send a photo from the Hidden album to OpenAI
    path = display_path(photo)
    if path is not None and not is_video(path):
        suggester.prefetch(photo.uuid, path)


def _suggestion_for(suggester: Suggester | None, uuid: str) -> tuple[Suggestion | None, bool]:
    """Wait for the photo's AI suggestion; any key gives up on it.

    Returns the suggestion (or None) and whether it failed. Failures are shown.
    """
    future = suggester.future(uuid) if suggester is not None else None
    if future is None:
        return None, False
    if not future.done():
        frames = itertools.cycle("⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏")
        with _cbreak_stdin():
            while not future.done():
                click.echo(
                    f"\r  {next(frames)} asking Codex… (any key to go on without it)", nl=False
                )
                if _key_pressed(0.1):
                    click.echo("\r\033[K  · going on without the AI suggestion")
                    return None, False
        click.echo("\r\033[K", nl=False)
    try:
        return future.result(), False
    except Exception as exc:  # a broken suggestion must never end the session
        log.warning("suggestion for %s failed", uuid, exc_info=exc)
        click.echo(f"  ! AI suggestion failed ({exc}) — caption this one yourself")
        return None, True


@contextlib.contextmanager
def _cbreak_stdin() -> Generator[None]:
    """Deliver single keypresses (not whole lines) while waiting, then restore the tty.

    Restoring with TCSAFLUSH discards keys typed while waiting, so a stray Enter
    can't silently accept the caption prompt that follows.
    """
    if not sys.stdin.isatty():
        yield
        return
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        yield
    finally:
        termios.tcsetattr(fd, termios.TCSAFLUSH, saved)


def _key_pressed(timeout: float) -> bool:
    """Whether a key was pressed within ``timeout`` seconds; consumes the keypress."""
    if not sys.stdin.isatty():
        select.select([], [], [], timeout)
        return False
    fd = sys.stdin.fileno()
    ready, _, _ = select.select([fd], [], [], timeout)
    if ready:
        os.read(fd, 1024)
        return True
    return False


def should_ask_to_stop(advice: report.BridgeAdvice | None, streak: int) -> bool:
    """Whether a bridge failure suggests the rest of the session will fail too."""
    systemic = advice is not None and advice.kind in SYSTEMIC_KINDS
    return systemic or streak >= FAILURE_STREAK_LIMIT


def _keep_going() -> bool:
    """Ask whether to continue after repeated/systemic failures; say so if stopping."""
    if click.confirm("  Photos isn't accepting changes — keep going?", default=False):
        return True
    click.echo(
        "Stopping — progress saved. Fix the cause above, then run `ansel errors`"
        " to see what to redo."
    )
    return False


def _report_bridge_failure(action: str, uuid: str, exc: Exception) -> report.BridgeAdvice | None:
    """Tell the user a bridge call failed, leading with the fix when it's recognised."""
    redo = f"run 'ansel redo {uuid}' to retry later"
    advice = report.classify_bridge_error(str(exc))
    if advice is None:
        click.echo(f"  ! {action} failed ({exc}) — logged as error; {redo}")
        return None
    click.echo(f"  ! {action} failed — {advice.fix}")
    click.echo(f"    original error: {exc}")
    click.echo(f"    logged as error; {redo}")
    return advice
