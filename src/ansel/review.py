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
    write_metadata,
)
from ansel.suggest import LOOKAHEAD, Suggestion

log = logging.getLogger(__name__)

# Failures that will hit every remaining photo until the user fixes something.
SYSTEMIC_KINDS = frozenset({"permission", "not-running"})
# Bridge failures in a row (skips don't count either way) before asking to stop;
# catches a systemic cause that surfaced ambiguously (e.g. "Invalid photo id").
FAILURE_STREAK_LIMIT = 2


if TYPE_CHECKING:
    import osxphotos


class Suggester(Protocol):
    """What the loop needs from ``suggest.Prefetcher``."""

    def prefetch(self, uuid: str, path: Path) -> None: ...

    def future(self, uuid: str) -> Future[Suggestion] | None: ...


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
    for a caption ('s' or blank skips, 'd' marks for deletion, 'q' quits
    cleanly) and keywords (shortcuts and freeform mixed), then write via
    photoscript. With a ``suggester``, an AI-drafted caption and keywords are
    the prompts' defaults (Enter accepts; a leading '+' adds to the drafted
    keywords), worked on a couple of photos ahead of the current one.
    AppleScript failures are logged with status 'error' instead of crashing
    the session; after one that looks systemic (or several in a row) the user
    is asked whether to keep going, unless it was the last photo anyway.
    Ctrl-C exits cleanly; everything already answered is committed.
    """
    total = len(photos)
    viewer: Preview | None = None
    streak = 0  # consecutive bridge failures
    failures = 0
    try:
        for i, photo in enumerate(photos, start=1):
            click.echo(f"\n[{i}/{total}] {describe(photo)}")

            if viewer is not None:
                viewer.close()
                viewer = None
            if suggester is not None:
                for upcoming in photos[i - 1 : i + LOOKAHEAD]:
                    _prefetch(suggester, upcoming)
            path = display_path(photo)
            if path is None:
                click.echo(
                    "  (preview unavailable — original not on disk; download it in Photos or skip)"
                )
            else:
                viewer = open_preview(path)

            suggestion = _suggestion_for(suggester, photo.uuid)
            if suggestion is not None and suggestion.caption:
                caption = click.prompt(
                    "Caption (Enter=accept, s=skip, d=delete, q=quit)",
                    default=suggestion.caption,
                ).strip()
            else:
                caption = click.prompt(
                    "Caption (blank=skip, d=delete, q=quit)", default="", show_default=False
                ).strip()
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
                    if i < total and should_ask_to_stop(advice, streak):
                        if not _keep_going():
                            return
                        streak = 0
                    continue
                streak = 0
                db.record(conn, photo.uuid, "delete")
                click.echo(f"  ✗ added to “{DELETION_ALBUM}” album — batch-delete it in Photos")
                continue
            if not caption or caption.lower() == "s":
                db.record(conn, photo.uuid, "skipped")
                click.echo("  · skipped")
                continue

            drafted = ", ".join(suggestion.keywords) if suggestion is not None else ""
            if drafted:
                raw = click.prompt(
                    "Keywords (Enter=accept, +more to add, or type your own)", default=drafted
                )
                if raw.lstrip().startswith("+"):
                    raw = f"{drafted}, {raw.lstrip()[1:]}"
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
                if i < total and should_ask_to_stop(advice, streak):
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


def _prefetch(suggester: Suggester, photo: osxphotos.PhotoInfo) -> None:
    """Start an AI suggestion for a still photo whose file is on disk."""
    path = display_path(photo)
    if path is not None and not is_video(path):
        suggester.prefetch(photo.uuid, path)


def _suggestion_for(suggester: Suggester | None, uuid: str) -> Suggestion | None:
    """Wait for the photo's AI suggestion; any key gives up on it. Failures are shown."""
    future = suggester.future(uuid) if suggester is not None else None
    if future is None:
        return None
    if not future.done():
        frames = itertools.cycle("⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏")
        with _cbreak_stdin():
            while not future.done():
                click.echo(
                    f"\r  {next(frames)} asking Codex… (any key to go on without it)", nl=False
                )
                if _key_pressed(0.1):
                    click.echo("\r\033[K  · going on without the AI suggestion")
                    return None
        click.echo("\r\033[K", nl=False)
    try:
        return future.result()
    except Exception as exc:  # a broken suggestion must never end the session
        log.warning("suggestion for %s failed", uuid, exc_info=exc)
        click.echo(f"  ! AI suggestion failed ({exc}) — caption this one yourself")
        return None


@contextlib.contextmanager
def _cbreak_stdin() -> Generator[None]:
    """Deliver single keypresses (not whole lines) while waiting, then restore the tty."""
    if not sys.stdin.isatty():
        yield
        return
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        yield
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)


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
