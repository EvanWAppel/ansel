"""AI caption and keyword suggestions via the Codex CLI.

Each photo is converted with ``sips`` (which also handles HEIC) to BMP, which
can't hold EXIF, so GPS and camera metadata are dropped, then to a downsized
JPEG for ``codex exec`` with a JSON output schema. Codex runs on the user's own
Codex login, ephemeral, in a throwaway directory, with user config, rules and
every tool (shell, apps, plugins, browser) off: it can only look at the image.

Suggestions are slow (seconds per photo), so ``Prefetcher`` works a couple of
photos ahead of the review loop in background threads.
"""

from __future__ import annotations

import json
import logging
import subprocess
import tempfile
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Any, Protocol

log = logging.getLogger(__name__)

# Longest edge of the JPEG sent to Codex; plenty for tagging, and keeps uploads small.
MAX_EDGE = 1024
# A hung Codex call must not hold a worker forever.
CODEX_TIMEOUT = 180
# How many photos ahead of the current one to work on.
LOOKAHEAD = 2
# Codex features that would let the model reach beyond the attached image.
DISABLED_FEATURES = (
    "shell_tool",
    "unified_exec",
    "apps",
    "plugins",
    "browser_use",
    "browser_use_external",
)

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


# Longer vocabulary keywords are left out of the prompt.
MAX_KEYWORD_LENGTH = 50


def usable_keyword(keyword: str) -> bool:
    """Whether a library keyword can go in the prompt's comma-separated list.

    A comma would read as two keywords; control characters (e.g. newlines)
    would break the instruction text.
    """
    return 0 < len(keyword) <= MAX_KEYWORD_LENGTH and "," not in keyword and keyword.isprintable()


def build_prompt(vocabulary: Sequence[str]) -> str:
    """Instructions for Codex, preferring the user's existing keywords (in order)."""
    vocabulary = [k for k in vocabulary if usable_keyword(k)]
    lines = [
        "Look at the attached photo from a personal photo library.",
        "Do not run any commands or read any files; just look at the image.",
        "Reply with a short, plain caption (one sentence, no hashtags) and 3-8",
        "lowercase keywords describing its subject, setting, and activity.",
    ]
    if vocabulary:
        lines.append(
            "Prefer these existing keywords whenever they fit, reusing them exactly as"
            " written (even if not lowercase): " + ", ".join(vocabulary) + "."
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
    # Split on commas so "paris, france" can't masquerade as one keyword.
    for keyword in (part for k in keywords for part in k.split(",")):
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
        "--ignore-user-config",
        "--ignore-rules",
        *(arg for feature in DISABLED_FEATURES for arg in ("--disable", feature)),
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


class Cancelled(Exception):
    """A suggestion job was cancelled before it could start a command."""


class Processes:
    """The subprocesses of one suggestion job, so it can be killed mid-flight.

    Once cancelled, it kills whatever is running and refuses to start anything
    new, so a job caught between ``sips`` and ``codex`` can't start Codex.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._live: set[subprocess.Popen[str]] = set()
        self.cancelled = False

    @property
    def running(self) -> int:
        with self._lock:
            return len(self._live)

    def run(self, cmd: list[str]) -> None:
        """Run a command, raising with the last line of its output on failure."""
        with self._lock:
            if self.cancelled:
                raise Cancelled(cmd[0])
            log.debug("running %s", cmd[:2])
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self._live.add(proc)
        try:
            stdout, stderr = proc.communicate(timeout=CODEX_TIMEOUT)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            # The default message repeats the whole command, prompt included.
            raise RuntimeError(f"{cmd[0]} timed out after {CODEX_TIMEOUT}s") from None
        finally:
            with self._lock:
                self._live.discard(proc)
        if proc.returncode != 0:
            detail = (stderr or stdout).strip().splitlines()
            tail = detail[-1] if detail else "no output"
            raise RuntimeError(f"{cmd[0]} exited {proc.returncode}: {tail}")

    def cancel(self) -> None:
        """Kill running commands and refuse new ones; the job's ``run`` raises."""
        with self._lock:
            self.cancelled = True
            procs = list(self._live)
        for proc in procs:
            log.debug("terminating pid %s", proc.pid)
            proc.terminate()


class CommandRunner(Protocol):
    def run(self, cmd: list[str]) -> None: ...


def suggest(path: Path, procs: CommandRunner, vocabulary: Sequence[str]) -> Suggestion:
    """Ask Codex for a caption and keywords for the still image at ``path``."""
    with tempfile.TemporaryDirectory(prefix="ansel-ai-") as tmp:
        workdir = Path(tmp)
        bare = workdir / "photo.bmp"  # BMP has no EXIF: drops GPS, serials, etc.
        procs.run(["sips", "-s", "format", "bmp", str(path), "--out", str(bare)])
        image = workdir / "photo.jpg"
        procs.run(
            ["sips", "-s", "format", "jpeg", "-Z", str(MAX_EDGE), str(bare), "--out", str(image)]
        )
        schema = workdir / "schema.json"
        schema.write_text(json.dumps(SCHEMA))
        output = workdir / "answer.json"
        procs.run(
            codex_command(
                image=image,
                schema=schema,
                output=output,
                workdir=workdir,
                prompt=build_prompt(vocabulary),
            )
        )
        suggestion = parse_suggestion(output.read_text())
    log.info("suggestion for %s: %s", path.name, suggestion)
    return suggestion


class Prefetcher:
    """Runs suggestions in background threads, keyed by photo UUID.

    ``retain`` drops jobs for photos the session has moved past, and ``close``
    drops them all, killing running Codex calls so quitting never waits.
    """

    def __init__(
        self, runner: Callable[[Path, Processes], Suggestion], workers: int = LOOKAHEAD
    ) -> None:
        self._runner = runner
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ansel-ai")
        self._jobs: dict[str, tuple[Future[Suggestion], Processes]] = {}
        self._lock = threading.Lock()

    def prefetch(self, uuid: str, path: Path) -> None:
        """Start a suggestion for ``uuid`` unless one is already running or done."""
        with self._lock:
            if uuid not in self._jobs:
                procs = Processes()
                self._jobs[uuid] = (self._pool.submit(self._runner, path, procs), procs)

    def future(self, uuid: str) -> Future[Suggestion] | None:
        """The pending or finished suggestion for ``uuid``, if one was started."""
        with self._lock:
            job = self._jobs.get(uuid)
        return job[0] if job is not None else None

    def retain(self, uuids: set[str]) -> None:
        """Cancel (and kill) every job whose UUID isn't in ``uuids``."""
        with self._lock:
            dropped = [self._jobs.pop(u) for u in list(self._jobs) if u not in uuids]
        for future, procs in dropped:
            future.cancel()
            procs.cancel()

    def close(self) -> None:
        self.retain(set())
        self._pool.shutdown(wait=False, cancel_futures=True)

    def __enter__(self) -> Prefetcher:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()
