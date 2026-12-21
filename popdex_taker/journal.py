"""The live log: one JSON object per line, one file per UTC day (logs/live_YYYY-MM-DD.jsonl).

Rows are kept in memory and written every half second, so the hot path only appends to a
list. Every row has "type" and "t" (µs since epoch); Decimal values are written as strings.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator

from .util import now_us

try:  # orjson is optional, like everywhere else
    import orjson as _orjson
except ImportError:  # pragma: no cover - depends on the machine
    _orjson = None


def _default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    return str(value)


def json_line(row: dict) -> str:
    if _orjson is not None:
        return _orjson.dumps(row, default=_default).decode()
    return json.dumps(row, default=_default, ensure_ascii=False, separators=(",", ":"))


def utc_day(t_us: int) -> str:
    return datetime.fromtimestamp(t_us / 1e6, tz=timezone.utc).strftime("%Y-%m-%d")


class Journal:
    def __init__(self, directory: str | Path, prefix: str = "live", tags: dict | None = None) -> None:
        self.dir = Path(directory)
        self.prefix = prefix
        self.tags = dict(tags or {})  # added to every row, e.g. {"net": "testnet"}
        self.rows_written = 0
        self._rows: list[dict] = []

    def path(self, day: str) -> Path:
        return self.dir / f"{self.prefix}_{day}.jsonl"

    def write(self, row: dict) -> None:
        if "t" not in row:
            row["t"] = now_us()
        for key, value in self.tags.items():
            row.setdefault(key, value)
        self._rows.append(row)

    def flush(self) -> None:
        if not self._rows:
            return
        rows, self._rows = self._rows, []
        self.dir.mkdir(parents=True, exist_ok=True)
        by_day: dict[str, list[str]] = {}
        for row in rows:
            by_day.setdefault(utc_day(row["t"]), []).append(json_line(row))
        for day, lines in by_day.items():
            with self.path(day).open("a", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
        self.rows_written += len(rows)

    async def run(self, stop: asyncio.Event, interval_s: float = 0.5) -> None:
        try:
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), interval_s)
                except asyncio.TimeoutError:
                    pass
                self.flush()
        finally:
            self.flush()


def read_journal(path: str | Path) -> Iterator[dict]:
    with Path(path).open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    yield json.loads(line)
                except ValueError:
                    continue  # a line cut off by a crash
