"""AI caption and keyword suggestions via the Codex CLI.

Each photo is converted to a downsized JPEG with ``sips`` (which also handles
HEIC) and handed to ``codex exec`` with a JSON output schema. Codex runs on
the user's own Codex login, read-only, ephemeral, in a throwaway directory.

Suggestions are slow (seconds per photo), so ``Prefetcher`` works a couple of
photos ahead of the review loop in background threads.
"""

from __future__ import annotations

import json
import logging
import subprocess
import tempfile
import threading
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Any

log = logging.getLogger(__name__)

# Longest edge of the JPEG sent to Codex; plenty for tagging, and keeps uploads small.
MAX_EDGE = 1024
# A hung Codex call must not hold a worker forever.
CODEX_TIMEOUT = 180
# How many photos ahead of the current one to work on.
LOOKAHEAD = 2

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "caption": {"type": "string"},
        "keywords": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["caption", "keywords"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class Suggestion:
    """An AI-drafted caption and keywords for one photo."""

    caption: str
    keywords: list[str]


def build_prompt(shortcuts: Mapping[str, str]) -> str:
    """Instructions for Codex, preferring the user's existing keyword vocabulary."""
    lines = [
        "Look at the attached photo from a personal photo library.",
        "Do not run any commands or read any files; just look at the image.",
        "Reply with a short, plain caption (one sentence, no hashtags) and 3-8",
        "lowercase keywords describing its subject, setting, and activity.",
    ]
    vocabulary = sorted(set(shortcuts.values()))
    if vocabulary:
        lines.append(
            "Prefer these existing keywords, spelled exactly, whenever they fit: "
            + ", ".join(vocabulary)
            + "."
        )
    return "\n".join(lines)


def parse_suggestion(text: str) -> Suggestion:
    """Parse Codex's final message into a Suggestion, trimming and deduping keywords."""
    data = json.loads(text)
    caption = data.get("caption")
    keywords = data.get("keywords")
    if not isinstance(caption, str):
        raise ValueError(f"caption is not a string: {caption!r}")
    if not isinstance(keywords, list) or not all(isinstance(k, str) for k in keywords):
        raise ValueError(f"keywords is not a list of strings: {keywords!r}")
    cleaned: list[str] = []
    for keyword in keywords:
        keyword = keyword.strip()
        if keyword and keyword not in cleaned:
            cleaned.append(keyword)
    return Suggestion(caption.strip(), cleaned)


def codex_command(
    *, image: Path, schema: Path, output: Path, workdir: Path, prompt: str
) -> list[str]:
    """The ``codex exec`` invocation for one photo."""
    return [
        "codex",
        "exec",
        "--sandbox",
        "read-only",
        "--ephemeral",
        "--skip-git-repo-check",
        "--color",
        "never",
        "--cd",
        str(workdir),
        "--image",
        str(image),
        "--output-schema",
        str(schema),
        "--output-last-message",
        str(output),
        prompt,
    ]


# Subprocesses currently running, so quitting can kill them instead of waiting.
_live: set[subprocess.Popen[str]] = set()
_live_lock = threading.Lock()


def _run(cmd: list[str]) -> None:
    """Run a command, raising with its stderr on failure. Patched in tests."""
    log.debug("running %s", cmd[:2])
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    with _live_lock:
        _live.add(proc)
    try:
        stdout, stderr = proc.communicate(timeout=CODEX_TIMEOUT)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise
    finally:
        with _live_lock:
            _live.discard(proc)
    if proc.returncode != 0:
        detail = (stderr or stdout).strip().splitlines()
        tail = detail[-1] if detail else "no output"
        raise RuntimeError(f"{cmd[0]} exited {proc.returncode}: {tail}")


def terminate_running() -> None:
    """Kill every in-flight sips/codex subprocess; their callers raise."""
    with _live_lock:
        procs = list(_live)
    for proc in procs:
        log.debug("terminating pid %s", proc.pid)
        proc.terminate()


def suggest(path: Path, shortcuts: Mapping[str, str]) -> Suggestion:
    """Ask Codex for a caption and keywords for the still image at ``path``."""
    with tempfile.TemporaryDirectory(prefix="ansel-ai-") as tmp:
        workdir = Path(tmp)
        image = workdir / "photo.jpg"
        _run(
            [
                "sips",
                "-s",
                "format",
                "jpeg",
                "-Z",
                str(MAX_EDGE),
                str(path),
                "--out",
                str(image),
            ]
        )
        schema = workdir / "schema.json"
        schema.write_text(json.dumps(SCHEMA))
        output = workdir / "answer.json"
        _run(
            codex_command(
                image=image,
                schema=schema,
                output=output,
                workdir=workdir,
                prompt=build_prompt(shortcuts),
            )
        )
        suggestion = parse_suggestion(output.read_text())
    log.info("suggestion for %s: %s", path.name, suggestion)
    return suggestion


class Prefetcher:
    """Runs suggestions in background threads, keyed by photo UUID.

    ``close`` cancels queued work and kills calls already running, so quitting
    never waits on Codex.
    """

    def __init__(self, runner: Callable[[Path], Suggestion], workers: int = LOOKAHEAD) -> None:
        self._runner = runner
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ansel-ai")
        self._futures: dict[str, Future[Suggestion]] = {}
        self._lock = threading.Lock()

    def prefetch(self, uuid: str, path: Path) -> None:
        """Start a suggestion for ``uuid`` unless one is already running or done."""
        with self._lock:
            if uuid not in self._futures:
                self._futures[uuid] = self._pool.submit(self._runner, path)

    def future(self, uuid: str) -> Future[Suggestion] | None:
        """The pending or finished suggestion for ``uuid``, if one was started."""
        with self._lock:
            return self._futures.get(uuid)

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)
        terminate_running()

    def __enter__(self) -> Prefetcher:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()
