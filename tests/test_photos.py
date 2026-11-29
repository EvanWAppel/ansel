"""Tests for the osxphotos read path. The library itself is never opened."""

from __future__ import annotations

import pytest

from ansel import photos


def test_load_library_skips_search_info(monkeypatch: pytest.MonkeyPatch) -> None:
    # Search info (Photos' ML labels) is unused by ansel; skipping it measured
    # 2.1s -> 0.8s and 300 -> 175 MB on a 5.4k library, with identical fields.
    calls: list[dict[str, object]] = []

    class FakePhotosDB:
        def __init__(self, **kwargs: object) -> None:
            calls.append(kwargs)

        def photos(self) -> list[str]:
            return ["p1", "p2"]

    monkeypatch.setattr(photos.osxphotos, "PhotosDB", FakePhotosDB)

    assert photos.load_library() == ["p1", "p2"]
    assert calls == [{"_skip_searchinfo": True}]
