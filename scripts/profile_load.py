"""Time how long ansel takes to load the Photos library, step by step.

Prints only timings, counts, and a yes/no fingerprint comparison, never
filenames, captions, or other photo data, so the output is safe to paste into
a chat or issue.

    uv run python scripts/profile_load.py            # step-by-step breakdown
    uv run python scripts/profile_load.py --compare  # fair skip-searchinfo comparison

``--compare`` loads the library in fresh processes, alternating the current
load and ``PhotosDB(_skip_searchinfo=True)`` so neither benefits from a warmer
OS file cache. It then checks that every field ansel reads is identical.
"""

from __future__ import annotations

import hashlib
import json
import resource
import statistics
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable
from datetime import datetime

ROUNDS = 3


def timed[T](label: str, fn: Callable[[], T]) -> T:
    start = time.perf_counter()
    result = fn()
    print(f"{label:<48}{time.perf_counter() - start:>8.2f}s", flush=True)
    return result


def peak_rss_mb() -> float:
    # ru_maxrss is bytes on macOS.
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1e6


def fingerprint(photos: list) -> str:
    """A hash of every field ansel reads, so two loads can be compared blind."""
    digest = hashlib.sha256()
    for p in sorted(photos, key=lambda p: p.uuid):
        row = (
            p.uuid,
            p.original_filename,
            p.date.isoformat() if p.date else None,
            p.description,
            sorted(p.keywords),
            sorted(p.albums),
            p.path,
            p.path_derivatives[:1],
        )
        digest.update(json.dumps(row, default=str).encode())
    return digest.hexdigest()


def load_once(skip_searchinfo: bool) -> None:
    """Child process: time import + load, print one JSON line."""
    start = time.perf_counter()
    import osxphotos

    imported = time.perf_counter()
    db = osxphotos.PhotosDB(_skip_searchinfo=True) if skip_searchinfo else osxphotos.PhotosDB()
    photos = db.photos()
    loaded = time.perf_counter()
    print(
        json.dumps(
            {
                "import": imported - start,
                "load": loaded - imported,
                "count": len(photos),
                "fingerprint": fingerprint(photos),
                "peak_mb": peak_rss_mb(),
            }
        )
    )


def compare() -> None:
    results: dict[bool, list[dict]] = {False: [], True: []}
    for round_no in range(1, ROUNDS + 1):
        for skip in (False, True) if round_no % 2 else (True, False):
            child = subprocess.run(
                [sys.executable, __file__, "--child", "skip" if skip else "current"],
                capture_output=True,
                text=True,
                check=False,
            )
            if child.returncode != 0:
                sys.stderr.write(child.stderr)
                raise SystemExit(f"child load failed (exit {child.returncode}); see stderr above")
            result = json.loads(child.stdout.strip().splitlines()[-1])
            results[skip].append(result)
            name = "skip searchinfo" if skip else "current"
            print(
                f"round {round_no}  {name:<16} import {result['import']:5.2f}s"
                f"   load {result['load']:5.2f}s   peak {result['peak_mb']:.0f} MB",
                flush=True,
            )
    for skip, runs in results.items():
        name = "skip searchinfo" if skip else "current"
        load = statistics.median(r["load"] for r in runs)
        imp = statistics.median(r["import"] for r in runs)
        print(f"median  {name:<16} import {imp:5.2f}s   load {load:5.2f}s")
    prints = {r["fingerprint"] for runs in results.values() for r in runs}
    counts = {r["count"] for runs in results.values() for r in runs}
    print(f"photo counts identical: {'yes' if len(counts) == 1 else 'NO'}")
    print(f"fields ansel reads identical: {'yes' if len(prints) == 1 else 'NO'}")


def breakdown() -> None:
    print(f"python {sys.version.split()[0]}")
    osxphotos = timed("import osxphotos", lambda: __import__("osxphotos"))
    print(f"osxphotos {osxphotos.__version__}")

    db = timed("PhotosDB() [current]", osxphotos.PhotosDB)
    photos = timed("db.photos() [current]", db.photos)
    print(f"  photos: {len(photos)}   peak memory so far: {peak_rss_mb():.0f} MB")

    timed(
        "sort by date [current]",
        lambda: sorted(photos, key=lambda p: (p.date is None, p.date or datetime.min)),
    )
    timed(
        "group by month (stats)",
        lambda: Counter(p.date.strftime("%Y-%m") for p in photos if p.date),
    )
    timed(
        "read uuid/date/description/keywords",
        lambda: [(p.uuid, p.date, p.description, p.keywords) for p in photos],
    )
    timed("read albums (describe())", lambda: [p.albums for p in photos])
    print(f"peak memory: {peak_rss_mb():.0f} MB")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        load_once(sys.argv[2] == "skip")
    elif sys.argv[1:2] == ["--compare"]:
        compare()
    else:
        breakdown()
