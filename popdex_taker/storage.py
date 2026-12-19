"""Hourly gzip JSON-lines files (UTC):

    <root>/<YYYY-MM-DD>/<stream>_<YYYY-MM-DD>T<HH>.jsonl.gz

The first line of every file (and of every reopened part) is a header such as
{"schema": "bn_bbo", "version": 1, "fields": [...]}; every other line is one row.
"""

from __future__ import annotations

import gzip
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .util import dumps, loads, now_us

HOUR_US = 3_600_000_000


def file_path(root: Path, stream: str, hour_index: int) -> Path:
    start = datetime.fromtimestamp(hour_index * 3600, tz=timezone.utc)
    return Path(root) / start.strftime("%Y-%m-%d") / f"{stream}_{start:%Y-%m-%dT%H}.jsonl.gz"


class RotatingJsonlGz:
    """Writes one stream; starts a new file when the UTC hour of the row's time changes."""

    def __init__(self, root: Path, stream: str, fields: list[str] | None, level: int = 5) -> None:
        self.root = Path(root)
        self.stream = stream
        self.fields = fields
        self.level = level
        self.rows = 0
        self.path: Path | None = None
        self._fh = None
        self._hour: int | None = None

    def write(self, row: Any, t_us: int) -> None:
        hour = t_us // HOUR_US
        if hour != self._hour:
            self._open(hour)
        self._fh.write(dumps(row))
        self._fh.write("\n")
        self.rows += 1

    def _open(self, hour: int) -> None:
        self.close()
        self.path = file_path(self.root, self.stream, hour)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # "at": a restart within the same hour appends a new gzip member to the same file
        self._fh = gzip.open(self.path, "at", compresslevel=self.level, encoding="utf-8")
        self._hour = hour
        header = {"schema": self.stream, "version": 1, "fields": self.fields, "opened_us": now_us()}
        self._fh.write(dumps(header) + "\n")

    def flush(self) -> None:
        if self._fh is not None:
            self._fh.flush()

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
        self._fh = None
        self._hour = None


class Recorder:
    """A set of RotatingJsonlGz writers, one per stream name, created on first use."""

    def __init__(self, root: Path, level: int = 5, fields_by_stream: dict[str, list[str] | None] | None = None) -> None:
        self.root = Path(root)
        self.level = level
        self.fields_by_stream = fields_by_stream or {}
        self.writers: dict[str, RotatingJsonlGz] = {}

    def write(self, stream: str, row: Any, t_us: int) -> None:
        writer = self.writers.get(stream)
        if writer is None:
            writer = RotatingJsonlGz(self.root, stream, self.fields_by_stream.get(stream), self.level)
            self.writers[stream] = writer
        writer.write(row, t_us)

    def counts(self) -> dict[str, int]:
        return {name: w.rows for name, w in self.writers.items()}

    def flush_all(self) -> None:
        for writer in self.writers.values():
            writer.flush()

    def close_all(self) -> None:
        for writer in self.writers.values():
            writer.close()


def read_rows(path: Path) -> Iterator[Any]:
    """Yield the rows of one file, skipping header lines. A file that is still being written
    (or was cut off by a crash) is read up to its last complete line."""
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        try:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    row = loads(line)
                except ValueError:
                    continue  # a partial last line
                if isinstance(row, dict) and "schema" in row:
                    continue
                yield row
        except (EOFError, zlib.error, gzip.BadGzipFile):
            return


def stream_files(root: Path, stream: str, date: str | None = None) -> list[Path]:
    """All files of one stream, in time order; date is a UTC day like 2026-12-20."""
    return sorted(Path(root).glob(f"{date or '*'}/{stream}_*.jsonl.gz"))
