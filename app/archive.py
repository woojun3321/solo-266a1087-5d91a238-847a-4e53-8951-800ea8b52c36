"""SQLite archive storage for census batches.

Each statistical period owns exactly one batch.  A batch is stored in a single
SQLite transaction; a rejected submission leaves the previous batch intact.

A correction still carries the period's *complete* manifest.  When such a
manifest is submitted with ``replace`` semantics the service does not blindly
delete every row: it reads the batch that is in effect at that moment, compares
the manifest with it, and applies only the delta (insert new cells, delete
cells withdrawn from the manifest, update changed headcounts).  The comparison
runs on a read snapshot, so another takeover of the same period can complete
meanwhile.  The write transaction then re-reads the batch and re-derives the
delta, so a takeover that lost a race is reconciled against the batch that
actually landed - even when both land within the same second.  A successful
takeover always leaves the period exactly equal to the submitted manifest.

Schema
------
``batches(period TEXT PRIMARY KEY, created_at TEXT NOT NULL,
          version INTEGER NOT NULL)``
``cells(period TEXT, cell TEXT, population INTEGER, PRIMARY KEY(period, cell))``

``cell`` is a quadtree id (root ``""``, children append ``0``-``3``); an empty
id is legal and stored as the empty string.  ``version`` is bumped on every
successful write.  It is what makes two takeovers landing in the same second
distinguishable, so reconciliation never compares timestamps.  Databases
created before ``version`` existed are upgraded in place on first use; their
batches start at version 1 and are otherwise usable immediately.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

MAX_DEPTH = 12
DIGITS = "0123"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    period     TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    version    INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS cells (
    period     TEXT    NOT NULL,
    cell       TEXT    NOT NULL,
    population INTEGER NOT NULL,
    PRIMARY KEY (period, cell),
    FOREIGN KEY (period) REFERENCES batches(period) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS cells_by_period ON cells(period);
"""

# Columns added after the first release.  ``CREATE TABLE IF NOT EXISTS`` does
# not touch an existing table, so old databases are upgraded explicitly.
_MIGRATIONS = (
    ("version", "ALTER TABLE batches ADD COLUMN version INTEGER NOT NULL DEFAULT 1"),
)


class ArchiveError(Exception):
    """Base class for archive-level failures."""


class UnknownPeriod(ArchiveError):
    def __init__(self, period: str) -> None:
        super().__init__(f"no archive batch for period {period!r}")
        self.period = period


class BatchConflict(ArchiveError):
    def __init__(self, period: str) -> None:
        super().__init__(f"archive batch for period {period!r} already exists")
        self.period = period


class InvalidBatch(ArchiveError):
    pass


class MissingCells(ArchiveError):
    def __init__(self, period: str, cells: Sequence[str]) -> None:
        super().__init__(
            f"cells {list(cells)[:5]!r} are absent from period {period!r}"
        )
        self.period = period
        self.cells = tuple(cells)


def validate_cell(cell: str, depth: int = MAX_DEPTH) -> str:
    if not isinstance(cell, str):
        raise InvalidBatch("cell id must be a string")
    if len(cell) > depth:
        raise InvalidBatch(
            f"cell id {cell!r} has {len(cell)} digits, maximum is {depth}"
        )
    if any(digit not in DIGITS for digit in cell):
        raise InvalidBatch(f"cell id {cell!r} contains a digit outside 0-3")
    return cell


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _validate_entries(entries: Iterable[Tuple[str, int]]) -> Dict[str, int]:
    """Validate a complete manifest and return it as a mapping."""
    desired: Dict[str, int] = {}
    for cell, population in entries:
        validate_cell(cell)
        if cell in desired:
            raise InvalidBatch(f"duplicate cell id {cell!r} in batch")
        if isinstance(population, bool) or not isinstance(population, int):
            raise InvalidBatch(f"population for cell {cell!r} must be an integer")
        if population < 0:
            raise InvalidBatch(f"population for cell {cell!r} must be non-negative")
        desired[cell] = population
    return desired


@dataclass(frozen=True)
class BatchInfo:
    period: str
    cell_count: int
    total_population: int
    created_at: str
    version: int = 1
    existed: bool = False
    inserted_cells: int = 0
    updated_cells: int = 0
    deleted_cells: int = 0


@dataclass(frozen=True)
class ArchiveBatch:
    """One period's batch as read from a single snapshot."""

    period: str
    version: int
    created_at: str
    cells: Mapping[str, int]

    @property
    def cell_count(self) -> int:
        return len(self.cells)

    @property
    def total_population(self) -> int:
        return sum(self.cells.values())


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(batches)")}
    for name, statement in _MIGRATIONS:
        if name in columns:
            continue
        try:
            conn.execute(statement)
        except sqlite3.OperationalError as exc:
            # Another connection won the migration race.
            if "duplicate column name" not in str(exc).lower():
                raise


def _load_batch(conn: sqlite3.Connection, period: str) -> ArchiveBatch:
    row = conn.execute(
        "SELECT created_at, version FROM batches WHERE period = ?",
        (period,),
    ).fetchone()
    if row is None:
        raise UnknownPeriod(period)
    cells = {
        r["cell"]: r["population"]
        for r in conn.execute(
            "SELECT cell, population FROM cells WHERE period = ?", (period,)
        )
    }
    return ArchiveBatch(
        period=period,
        version=row["version"],
        created_at=row["created_at"],
        cells=cells,
    )


class Archive:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def _connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.isolation_level = None
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 30000")
            if write:
                # WAL is persisted in the database file; readers then see a
                # consistent snapshot without blocking the writer.  Switching
                # journal mode must happen outside an explicit transaction.
                conn.execute("PRAGMA journal_mode = WAL")
            # DDL, including upgrades of pre-existing databases, must run
            # outside an explicit transaction.
            _init_schema(conn)
            # BEGIN IMMEDIATE serializes writers, so the re-read, the delta
            # application and the commit cannot interleave with a concurrent
            # submission.  Readers use a plain snapshot and never block them.
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def read_batch(self, period: str) -> ArchiveBatch:
        """Read one period's batch from a single consistent snapshot."""
        with self._connect() as conn:
            return _load_batch(conn, period)

    def replace_batch(
        self,
        period: str,
        entries: Sequence[Tuple[str, int]],
        *,
        allow_replace: bool = False,
    ) -> BatchInfo:
        """Store a whole manifest for ``period``.

        ``allow_replace=False`` only creates a new batch and raises
        :class:`BatchConflict` if one exists.  ``allow_replace=True`` treats
        ``entries`` as the complete replacement manifest and applies only the
        delta against the batch in effect at write time.
        """
        if allow_replace:
            return self.takeover_batch(period, entries)

        if not period:
            raise InvalidBatch("statistical period must be a non-empty string")
        desired = _validate_entries(entries)
        created_at = _utcnow()
        with self._connect(write=True) as conn:
            existing = conn.execute(
                "SELECT 1 FROM batches WHERE period = ?", (period,)
            ).fetchone()
            if existing is not None:
                raise BatchConflict(period)
            conn.execute(
                "INSERT INTO batches(period, created_at, version) VALUES(?, ?, ?)",
                (period, created_at, 1),
            )
            conn.executemany(
                "INSERT INTO cells(period, cell, population) VALUES(?, ?, ?)",
                [(period, cell, pop) for cell, pop in desired.items()],
            )
            self._verify_batch(conn, period, desired)
        return BatchInfo(
            period=period,
            cell_count=len(desired),
            total_population=sum(desired.values()),
            created_at=created_at,
            version=1,
            existed=False,
            inserted_cells=len(desired),
        )

    def takeover_batch(
        self,
        period: str,
        entries: Sequence[Tuple[str, int]],
    ) -> BatchInfo:
        """Replace ``period`` with a complete manifest, applying only its delta.

        The comparison against the batch currently in effect happens without
        the write lock, so a concurrent takeover of the same period can still
        complete.  If one does land first, the write transaction re-reads the
        batch and re-derives the delta from it, so the result is consistent
        with the batch that actually landed.  Timestamps are never compared:
        two takeovers within the same second are reconciled through the stored
        version.
        """
        if not period:
            raise InvalidBatch("statistical period must be a non-empty string")
        desired = _validate_entries(entries)
        created_at = _utcnow()

        # Phase 1 - compare the manifest with the batch in effect right now.
        # This is a plain read snapshot: no write lock is taken while the
        # whole-period manifests are compared, so another takeover of the same
        # period can still commit in the meantime.
        try:
            current = self.read_batch(period)
            existed = True
            compared_version: Optional[int] = current.version
            base = current.cells
        except UnknownPeriod:
            existed = False
            compared_version = None
            base = {}
        plan = _diff(base, desired)

        # Phase 2 - short write transaction.  The batch is re-read under the
        # write lock: if another takeover landed since phase 1 the delta is
        # re-derived against the batch that actually landed, so this takeover
        # still completes and is based on the new batch.  Versions are compared
        # rather than timestamps, so two takeovers in the same second are
        # handled the same way.
        with self._connect(write=True) as conn:
            row = conn.execute(
                "SELECT version FROM batches WHERE period = ?", (period,)
            ).fetchone()
            if row is None:
                existed = False
                version = 1
                removed, added, changed = _diff({}, desired)
            else:
                existed = True
                base = {
                    r["cell"]: r["population"]
                    for r in conn.execute(
                        "SELECT cell, population FROM cells WHERE period = ?",
                        (period,),
                    )
                }
                version = row["version"] + 1
                if compared_version == row["version"]:
                    # Nothing landed in between: reuse the phase-1 comparison.
                    removed, added, changed = plan
                else:
                    # Another takeover landed first; re-derive the delta from
                    # the batch that actually landed.
                    removed, added, changed = _diff(base, desired)

            if existed:
                conn.execute(
                    "UPDATE batches SET created_at = ?, version = ? WHERE period = ?",
                    (created_at, version, period),
                )
            else:
                # The batch row must exist before its cells (foreign key).
                conn.execute(
                    "INSERT INTO batches(period, created_at, version) VALUES(?, ?, ?)",
                    (period, created_at, version),
                )

            self._apply_delta(conn, period, removed, added, changed, desired)
            # A successful takeover must leave the period identical to the
            # submitted manifest; otherwise the whole write is rolled back.
            self._verify_batch(conn, period, desired)

        return BatchInfo(
            period=period,
            cell_count=len(desired),
            total_population=sum(desired.values()),
            created_at=created_at,
            version=version,
            existed=existed,
            inserted_cells=len(added),
            updated_cells=len(changed),
            deleted_cells=len(removed),
        )

    def _apply_delta(
        self,
        conn: sqlite3.Connection,
        period: str,
        removed: Sequence[str],
        added: Sequence[str],
        changed: Sequence[str],
        desired: Mapping[str, int],
    ) -> None:
        """Apply only the rows that differ between the batch and the manifest."""
        if removed:
            conn.executemany(
                "DELETE FROM cells WHERE period = ? AND cell = ?",
                [(period, cell) for cell in removed],
            )
        if added:
            conn.executemany(
                "INSERT INTO cells(period, cell, population) VALUES(?, ?, ?)",
                [(period, cell, desired[cell]) for cell in added],
            )
        if changed:
            conn.executemany(
                "UPDATE cells SET population = ? WHERE period = ? AND cell = ?",
                [(desired[cell], period, cell) for cell in changed],
            )

    @staticmethod
    def _verify_batch(
        conn: sqlite3.Connection, period: str, desired: Mapping[str, int]
    ) -> None:
        stored = {
            r["cell"]: r["population"]
            for r in conn.execute(
                "SELECT cell, population FROM cells WHERE period = ?", (period,)
            )
        }
        if stored != dict(desired):
            raise InvalidBatch("stored batch does not match the submitted manifest")

    def batch_info(self, period: str) -> BatchInfo:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT b.created_at, b.version, "
                "       COUNT(c.cell) AS n, "
                "       COALESCE(SUM(c.population), 0) AS total "
                "FROM batches b LEFT JOIN cells c ON c.period = b.period "
                "WHERE b.period = ? GROUP BY b.period",
                (period,),
            ).fetchone()
        if row is None:
            raise UnknownPeriod(period)
        return BatchInfo(
            period=period,
            cell_count=row["n"],
            total_population=row["total"],
            created_at=row["created_at"],
            version=row["version"],
            existed=True,
        )

    def exists(self, period: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM batches WHERE period = ?", (period,)
            ).fetchone()
        return row is not None

    def catalog(self, period: str) -> List[str]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM batches WHERE period = ?", (period,)
            ).fetchone()
            if row is None:
                raise UnknownPeriod(period)
            rows = conn.execute(
                "SELECT cell FROM cells WHERE period = ? ORDER BY length(cell), cell",
                (period,),
            ).fetchall()
        return [r["cell"] for r in rows]

    def populations(self, period: str, cells: Iterable[str]) -> Dict[str, int]:
        """Read populations for exactly the requested cells of one batch."""
        wanted = list(dict.fromkeys(cells))
        if not wanted:
            return {}
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM batches WHERE period = ?", (period,)
            ).fetchone()
            if row is None:
                raise UnknownPeriod(period)
            found = _fetch_populations(conn, period, wanted)
        _require_all(period, wanted, found)
        return found

    @contextmanager
    def snapshot(self, period: str) -> Iterator["BatchSnapshot"]:
        """Consistent read view of one batch.

        The catalog and the populations fetched through the returned snapshot
        always come from the same transaction, even if a writer replaces the
        batch concurrently.
        """
        conn = sqlite3.connect(self.path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.isolation_level = None
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 30000")
            _init_schema(conn)
            conn.execute("BEGIN")
            row = conn.execute(
                "SELECT 1 FROM batches WHERE period = ?", (period,)
            ).fetchone()
            if row is None:
                raise UnknownPeriod(period)
            yield BatchSnapshot(conn, period)
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()


class BatchSnapshot:
    """Read-only consistent view of one period used by the solver."""

    def __init__(self, conn: sqlite3.Connection, period: str) -> None:
        self._conn = conn
        self.period = period

    def catalog(self) -> List[str]:
        rows = self._conn.execute(
            "SELECT cell FROM cells WHERE period = ? ORDER BY length(cell), cell",
            (self.period,),
        ).fetchall()
        return [r["cell"] for r in rows]

    def populations(self, cells: Iterable[str]) -> Dict[str, int]:
        wanted = list(dict.fromkeys(cells))
        if not wanted:
            return {}
        found = _fetch_populations(self._conn, self.period, wanted)
        _require_all(self.period, wanted, found)
        return found


def _diff(
    base: Mapping[str, int], desired: Mapping[str, int]
) -> Tuple[List[str], List[str], List[str]]:
    """Return (removed, added, changed) cell ids between two manifests."""
    removed = [cell for cell in base if cell not in desired]
    added = [cell for cell in desired if cell not in base]
    changed = [
        cell for cell in desired if cell in base and base[cell] != desired[cell]
    ]
    return removed, added, changed


def _fetch_populations(
    conn: sqlite3.Connection, period: str, wanted: Sequence[str]
) -> Dict[str, int]:
    found: Dict[str, int] = {}
    # Stay under SQLite's variable limit for large expressions.
    for start in range(0, len(wanted), 500):
        chunk = wanted[start : start + 500]
        placeholders = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT cell, population FROM cells "
            f"WHERE period = ? AND cell IN ({placeholders})",
            (period, *chunk),
        ).fetchall()
        found.update({r["cell"]: r["population"] for r in rows})
    return found


def _require_all(period: str, wanted: Sequence[str], found: Dict[str, int]) -> None:
    missing = [cell for cell in wanted if cell not in found]
    if missing:
        raise MissingCells(period, missing)
