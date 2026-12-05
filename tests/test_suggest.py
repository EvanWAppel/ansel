"""Tests for AI suggestions. Codex and sips are never actually run."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path

import pytest

from ansel import suggest
from ansel.suggest import Prefetcher, Suggestion


def test_prompt_lists_shortcut_keywords_to_prefer() -> None:
    prompt = suggest.build_prompt(["guitar", "travel"])

    assert "guitar" in prompt
    assert "travel" in prompt
    assert "caption" in prompt.lower()


def test_prompt_keeps_vocabulary_order() -> None:
    prompt = suggest.build_prompt(["travel", "dog", "beach"])

    assert "travel, dog, beach" in prompt


def test_prompt_drops_unusable_vocabulary() -> None:
    long = "x" * 51
    prompt = suggest.build_prompt(["dog", "paris, france", "two\nlines", long, "NYC"])

    assert "dog, NYC." in prompt
    assert "paris" not in prompt
    assert "two" not in prompt
    assert long not in prompt


def test_prompt_lets_vocabulary_keep_its_case() -> None:
    prompt = suggest.build_prompt(["NYC"])

    assert "exactly as written" in prompt


def test_prompt_without_vocabulary_has_no_empty_list() -> None:
    prompt = suggest.build_prompt([])

    assert "Prefer these" not in prompt


def test_parse_suggestion_trims_and_dedupes() -> None:
    text = json.dumps(
        {"caption": "  Two dogs on a beach  ", "keywords": ["dog", " beach ", "dog", ""]}
    )

    assert suggest.parse_suggestion(text) == Suggestion("Two dogs on a beach", ["dog", "beach"])


def test_parse_suggestion_splits_keywords_containing_commas() -> None:
    text = json.dumps({"caption": "c", "keywords": ["paris, france", "paris"]})

    assert suggest.parse_suggestion(text).keywords == ["paris", "france"]


def test_parse_suggestion_rejects_wrong_shape() -> None:
    with pytest.raises(ValueError, match="keywords"):
        suggest.parse_suggestion(json.dumps({"caption": "x", "keywords": "dog"}))


def test_parse_suggestion_rejects_non_json() -> None:
    with pytest.raises(json.JSONDecodeError):
        suggest.parse_suggestion("Sure! Here are some tags: dog, beach")


def test_codex_command_is_read_only_and_ephemeral(tmp_path: Path) -> None:
    cmd = suggest.codex_command(
        image=tmp_path / "p.jpg",
        schema=tmp_path / "s.json",
        output=tmp_path / "o.json",
        workdir=tmp_path,
        prompt="describe",
    )

    assert cmd[:2] == ["codex", "exec"]
    assert cmd[cmd.index("--sandbox") + 1] == "read-only"
    assert "--ephemeral" in cmd
    assert "--skip-git-repo-check" in cmd
    assert cmd[cmd.index("--image") + 1] == str(tmp_path / "p.jpg")
    assert cmd[cmd.index("--output-schema") + 1] == str(tmp_path / "s.json")
    assert cmd[cmd.index("--output-last-message") + 1] == str(tmp_path / "o.json")
    assert cmd[cmd.index("--cd") + 1] == str(tmp_path)
    assert cmd[-1] == "describe"


def test_codex_command_ignores_user_config_and_disables_tools(tmp_path: Path) -> None:
    # Only the prompt keeps the model from reading files, so take the tools away:
    # no user config (MCP servers), no rules, no shell, apps, plugins, or browser.
    cmd = suggest.codex_command(
        image=tmp_path / "p.jpg",
        schema=tmp_path / "s.json",
        output=tmp_path / "o.json",
        workdir=tmp_path,
        prompt="describe",
    )

    assert "--ignore-user-config" in cmd
    assert "--ignore-rules" in cmd
    disabled = {cmd[i + 1] for i, arg in enumerate(cmd) if arg == "--disable"}
    assert {"shell_tool", "unified_exec", "apps", "plugins", "browser_use"} <= disabled


def test_schema_is_strict() -> None:
    # OpenAI structured output needs every property required and no extras.
    assert suggest.SCHEMA["additionalProperties"] is False
    assert set(suggest.SCHEMA["required"]) == set(suggest.SCHEMA["properties"])


class FakeRunner:
    """Stands in for ``suggest.suggest``: blocks until released, records calls."""

    def __init__(self) -> None:
        self.calls: list[Path] = []
        self.procs: dict[Path, suggest.Processes] = {}
        self.release = threading.Event()
        self.error: Exception | None = None

    def __call__(self, path: Path, procs: suggest.Processes) -> Suggestion:
        self.calls.append(path)
        self.procs[path] = procs
        self.release.wait(timeout=5)
        if self.error is not None:
            raise self.error
        return Suggestion(f"caption for {path.name}", ["k"])


def started(pf: Prefetcher, uuid: str) -> Future[Suggestion]:
    future = pf.future(uuid)
    assert future is not None
    return future


def test_prefetcher_returns_result_for_uuid() -> None:
    runner = FakeRunner()
    runner.release.set()
    with Prefetcher(runner) as pf:
        pf.prefetch("u1", Path("/x/a.jpg"))
        assert started(pf, "u1").result(timeout=5) == Suggestion("caption for a.jpg", ["k"])


def test_prefetcher_submits_each_uuid_once() -> None:
    runner = FakeRunner()
    runner.release.set()
    with Prefetcher(runner) as pf:
        pf.prefetch("u1", Path("/x/a.jpg"))
        pf.prefetch("u1", Path("/x/a.jpg"))
        started(pf, "u1").result(timeout=5)
    assert runner.calls == [Path("/x/a.jpg")]


def test_prefetcher_unknown_uuid_has_no_future() -> None:
    with Prefetcher(FakeRunner()) as pf:
        assert pf.future("nope") is None


def test_prefetcher_surfaces_runner_errors() -> None:
    runner = FakeRunner()
    runner.error = RuntimeError("codex exploded")
    runner.release.set()
    with Prefetcher(runner) as pf:
        pf.prefetch("u1", Path("/x/a.jpg"))
        with pytest.raises(RuntimeError, match="codex exploded"):
            started(pf, "u1").result(timeout=5)


def test_prefetcher_close_cancels_queued_and_running_jobs() -> None:
    runner = FakeRunner()  # never released: simulates slow Codex calls
    pf = Prefetcher(runner)
    pf.prefetch("u1", Path("/x/a.jpg"))
    pf.prefetch("u2", Path("/x/b.jpg"))
    pf.prefetch("u3", Path("/x/c.jpg"))  # queued behind two workers
    queued = started(pf, "u3")
    _wait_until(lambda: len(runner.procs) == 2)
    pf.close()
    assert queued.cancelled()
    assert all(procs.cancelled for procs in runner.procs.values())
    runner.release.set()


def test_retain_drops_jobs_for_photos_already_passed() -> None:
    runner = FakeRunner()
    with Prefetcher(runner) as pf:
        for n in range(1, 4):
            pf.prefetch(f"u{n}", Path(f"/x/{n}.jpg"))
        _wait_until(lambda: len(runner.procs) == 2)
        queued = started(pf, "u3")

        pf.retain({"u2", "u3"})

        assert runner.procs[Path("/x/1.jpg")].cancelled  # running job killed
        assert not runner.procs[Path("/x/2.jpg")].cancelled
        assert pf.future("u1") is None
        assert not queued.cancelled()
        runner.release.set()


class FakeProcesses:
    """Records commands instead of running them; writes Codex's answer file."""

    def __init__(self) -> None:
        self.commands: list[list[str]] = []

    def run(self, cmd: list[str]) -> None:
        self.commands.append(cmd)
        if cmd[0] == "codex":
            out = Path(cmd[cmd.index("--output-last-message") + 1])
            out.write_text(json.dumps({"caption": "A cat", "keywords": ["cat"]}))


def test_suggest_strips_metadata_then_runs_codex(tmp_path: Path) -> None:
    procs = FakeProcesses()

    result = suggest.suggest(tmp_path / "IMG.heic", procs, vocabulary=["guitar"])

    assert result == Suggestion("A cat", ["cat"])
    to_bmp, to_jpeg, codex = procs.commands
    # BMP can't hold EXIF, so the round trip drops GPS, serial numbers, etc.
    assert to_bmp[0] == "sips" and str(tmp_path / "IMG.heic") in to_bmp
    bmp = to_bmp[to_bmp.index("--out") + 1]
    assert bmp.endswith(".bmp")
    assert to_jpeg[0] == "sips" and bmp in to_jpeg
    assert str(suggest.MAX_EDGE) in to_jpeg
    jpeg = to_jpeg[to_jpeg.index("--out") + 1]
    assert codex[:2] == ["codex", "exec"]
    assert codex[codex.index("--image") + 1] == jpeg


def _wait_until(condition: Callable[[], bool]) -> None:
    for _ in range(250):
        if condition():
            return
        threading.Event().wait(0.02)
    raise AssertionError("condition never became true")


def _run_in_thread(procs: suggest.Processes, cmd: list[str]) -> tuple[threading.Thread, list]:
    errors: list[Exception] = []

    def call() -> None:
        try:
            procs.run(cmd)
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=call)
    worker.start()
    return worker, errors


def test_cancel_kills_in_flight_command() -> None:
    # A real (harmless) subprocess: proves quitting doesn't wait out a slow Codex call.
    procs = suggest.Processes()
    worker, errors = _run_in_thread(procs, ["sleep", "30"])
    _wait_until(lambda: procs.running > 0)

    procs.cancel()
    worker.join(timeout=5)

    assert not worker.is_alive()
    assert errors and "sleep exited" in str(errors[0])
    assert procs.running == 0


def test_cancelled_processes_refuse_to_start_new_commands() -> None:
    # The race: a job between sips and codex when quit happens must not start codex.
    procs = suggest.Processes()
    procs.cancel()

    with pytest.raises(suggest.Cancelled):
        procs.run(["sleep", "30"])


def test_timeout_is_a_short_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(suggest, "CODEX_TIMEOUT", 0.1)

    with pytest.raises(RuntimeError, match=r"^sleep timed out after 0.1s$"):
        suggest.Processes().run(["sleep", "30"])
