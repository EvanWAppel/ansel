"""Tests for AI suggestions. Codex and sips are never actually run."""

from __future__ import annotations

import json
import threading
from concurrent.futures import Future
from pathlib import Path

import pytest

from ansel import suggest
from ansel.suggest import Prefetcher, Suggestion


def test_prompt_lists_shortcut_keywords_to_prefer() -> None:
    prompt = suggest.build_prompt({"g": "guitar", "t": "travel"})

    assert "guitar" in prompt
    assert "travel" in prompt
    assert "caption" in prompt.lower()


def test_prompt_without_shortcuts_has_no_empty_list() -> None:
    prompt = suggest.build_prompt({})

    assert "Prefer these" not in prompt


def test_parse_suggestion_trims_and_dedupes() -> None:
    text = json.dumps(
        {"caption": "  Two dogs on a beach  ", "keywords": ["dog", " beach ", "dog", ""]}
    )

    assert suggest.parse_suggestion(text) == Suggestion("Two dogs on a beach", ["dog", "beach"])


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


def test_schema_is_strict() -> None:
    # OpenAI structured output needs every property required and no extras.
    assert suggest.SCHEMA["additionalProperties"] is False
    assert set(suggest.SCHEMA["required"]) == set(suggest.SCHEMA["properties"])


class FakeRunner:
    """Stands in for ``suggest.suggest``: blocks until released, records calls."""

    def __init__(self) -> None:
        self.calls: list[Path] = []
        self.release = threading.Event()
        self.error: Exception | None = None

    def __call__(self, path: Path) -> Suggestion:
        self.calls.append(path)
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


def test_prefetcher_close_does_not_wait_for_running_work() -> None:
    runner = FakeRunner()  # never released: simulates a slow Codex call
    pf = Prefetcher(runner)
    pf.prefetch("u1", Path("/x/a.jpg"))
    pf.prefetch("u2", Path("/x/b.jpg"))
    pf.prefetch("u3", Path("/x/c.jpg"))  # queued behind two workers
    pf.close()
    assert started(pf, "u3").cancelled()
    runner.release.set()


def test_suggest_runs_sips_then_codex(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    commands: list[list[str]] = []

    def fake_run(cmd: list[str]) -> None:
        commands.append(cmd)
        if cmd[0] == "codex":
            out = Path(cmd[cmd.index("--output-last-message") + 1])
            out.write_text(json.dumps({"caption": "A cat", "keywords": ["cat"]}))

    monkeypatch.setattr(suggest, "_run", fake_run)

    result = suggest.suggest(tmp_path / "IMG.heic", {"g": "guitar"})

    assert result == Suggestion("A cat", ["cat"])
    assert commands[0][0] == "sips"
    assert str(tmp_path / "IMG.heic") in commands[0]
    assert commands[1][:2] == ["codex", "exec"]
    # Codex sees the converted JPEG, not the original.
    image = commands[1][commands[1].index("--image") + 1]
    assert image.endswith(".jpg")
    assert image != str(tmp_path / "IMG.heic")


def test_terminate_running_kills_in_flight_commands() -> None:
    # A real (harmless) subprocess: proves quitting doesn't wait out a slow Codex call.
    errors: list[Exception] = []

    def call() -> None:
        try:
            suggest._run(["sleep", "30"])
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=call)
    worker.start()
    for _ in range(100):
        if suggest._live:
            break
        threading.Event().wait(0.02)
    suggest.terminate_running()
    worker.join(timeout=5)

    assert not worker.is_alive()
    assert errors and "sleep exited" in str(errors[0])
    assert not suggest._live
