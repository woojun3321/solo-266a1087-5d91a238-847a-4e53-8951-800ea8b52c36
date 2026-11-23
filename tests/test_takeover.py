"""Tests for whole-manifest takeovers, delta writes and concurrency."""

import sqlite3
import sys
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app.archive as archive_module
from app.archive import Archive, InvalidBatch, UnknownPeriod
from app.main import app, get_archive


@pytest.fixture()
def archive(tmp_path):
    return Archive(tmp_path / "archive.sqlite3")


@pytest.fixture()
def client(archive):
    app.dependency_overrides[get_archive] = lambda: archive
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def submit(client, period, cells, replace=False):
    return client.post(
        "/archive",
        json={
            "period": period,
            "replace": replace,
            "cells": [{"cell": c, "population": p} for c, p in cells],
        },
    )


def stored(archive, period):
    return dict(archive.read_batch(period).cells)


def write_statements(monkeypatch):
    """Record every SQL statement issued through ``app.archive``."""
    statements = []
    real_connect = sqlite3.connect

    def traced_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(archive_module.sqlite3, "connect", traced_connect)
    return statements


def cell_writes(statements):
    """Only statements that touch the ``cells`` table."""
    writes = []
    for statement in statements:
        head = statement.lstrip().upper()
        if head.startswith(
            ("INSERT INTO CELLS", "UPDATE CELLS", "DELETE FROM CELLS")
        ):
            writes.append(" ".join(statement.split()))
    return writes


def test_takeover_applies_only_the_delta(archive, monkeypatch):
    archive.takeover_batch("p", [("0", 10), ("1", 20), ("2", 30)])
    statements = write_statements(monkeypatch)

    info = archive.takeover_batch(
        "p",
        [
            ("0", 10),   # unchanged
            ("1", 25),   # headcount changed
            ("3", 40),   # newly submitted
        ],
    )

    assert stored(archive, "p") == {"0": 10, "1": 25, "3": 40}
    assert (info.inserted_cells, info.updated_cells, info.deleted_cells) == (1, 1, 1)

    writes = cell_writes(statements)
    inserted = [s for s in writes if s.startswith("INSERT INTO cells")]
    updated = [s for s in writes if s.startswith("UPDATE cells")]
    deleted = [s for s in writes if s.startswith("DELETE FROM cells")]

    # Exactly the changed/new/withdrawn cells are written; "0" is untouched.
    assert len(inserted) == 1 and "'3'" in inserted[0]
    assert len(updated) == 1 and "'1'" in updated[0]
    assert len(deleted) == 1 and "'2'" in deleted[0]
    assert all("'0'" not in s for s in writes)
    # No wholesale wipe of the period.
    assert all("cell = '" in s for s in deleted)


def test_takeover_leaves_period_exactly_equal_to_manifest(archive):
    archive.takeover_batch("p", [("0", 1), ("1", 2)])
    archive.takeover_batch("p", [("2", 3)])
    assert stored(archive, "p") == {"2": 3}
    info = archive.batch_info("p")
    assert (info.cell_count, info.total_population) == (1, 3)
    assert info.version == 2


def test_takeover_of_new_period_creates_batch(archive):
    info = archive.takeover_batch("fresh", [("0", 7)])
    assert info.existed is False
    assert info.version == 1
    assert stored(archive, "fresh") == {"0": 7}


def test_takeover_with_same_manifest_is_idempotent_but_bumps_version(archive):
    first = archive.takeover_batch("p", [("0", 5), ("1", 6)])
    second = archive.takeover_batch("p", [("1", 6), ("0", 5)])
    assert second.version == first.version + 1
    assert (second.inserted_cells, second.updated_cells, second.deleted_cells) == (
        0,
        0,
        0,
    )
    assert stored(archive, "p") == {"0": 5, "1": 6}


def test_takeover_revalidates_and_keeps_old_batch_on_failure(archive):
    archive.takeover_batch("p", [("0", 10), ("1", 20)])
    before = archive.batch_info("p")

    with pytest.raises(InvalidBatch):
        archive.takeover_batch("p", [("0", 10), ("0", 99)])
    with pytest.raises(InvalidBatch):
        archive.takeover_batch("p", [("9", 1)])  # bad digit
    with pytest.raises(InvalidBatch):
        archive.takeover_batch("p", [("0", -1)])

    after = archive.batch_info("p")
    assert stored(archive, "p") == {"0": 10, "1": 20}
    assert after.version == before.version
    assert (after.cell_count, after.total_population) == (
        before.cell_count,
        before.total_population,
    )


def test_losing_takeover_rebases_on_the_batch_that_landed(archive, monkeypatch):
    """The phase-1 comparison races; the write must re-derive from disk."""
    archive.takeover_batch("p", [("0", 1), ("1", 2)])

    competitor = [("0", 100), ("1", 2), ("3", 9)]
    original_read = Archive.read_batch
    raced = {"done": False}

    def racing_read(self, period):
        snapshot = original_read(self, period)
        if not raced["done"]:
            raced["done"] = True
            # A different writer lands its takeover between our comparison and
            # our write transaction, exactly like a real race.
            archive.takeover_batch(period, competitor)
        return snapshot

    monkeypatch.setattr(Archive, "read_batch", racing_read)

    mine = [("0", 1), ("1", 50), ("2", 7)]
    info = archive.takeover_batch("p", mine)

    assert stored(archive, "p") == dict(mine)
    # Delta is reported against the competitor's batch, not the stale one:
    # "3" is withdrawn and "2" is new, "0" and "1" change headcount.
    assert info.inserted_cells == 1
    assert info.updated_cells == 2
    assert info.deleted_cells == 1
    assert info.version == 3


def test_two_takeovers_same_second_both_complete(archive, monkeypatch):
    # Freeze the clock: both writers stamp the same created_at.
    monkeypatch.setattr(archive_module, "_utcnow", lambda: "2024-01-01T00:00:00+00:00")
    archive.takeover_batch("p", [("0", 1)])

    first = [("0", 2), ("1", 3)]
    second = [("0", 4), ("2", 5)]

    original_read = Archive.read_batch
    landing = {"second_landed": False}

    def racing_read(self, period):
        snapshot = original_read(self, period)
        if not landing["second_landed"]:
            landing["second_landed"] = True
            archive.takeover_batch(period, second)
        return snapshot

    monkeypatch.setattr(Archive, "read_batch", racing_read)
    info = archive.takeover_batch("p", first)

    # Both writes completed even though timestamps are identical; the batch
    # that landed second (ours) is the final one and equals our manifest.
    assert stored(archive, "p") == dict(first)
    assert info.created_at == "2024-01-01T00:00:00+00:00"
    assert info.version == 3


def test_threaded_takeovers_complete_and_are_serialised(archive):
    archive.takeover_batch("p", [("0", 0)])
    manifests = [
        [("0", index), ("1", index), ("2", index), ("3", index)]
        for index in range(8)
    ]
    errors = []

    def worker(manifest):
        try:
            archive.takeover_batch("p", manifest)
        except Exception as exc:  # pragma: no cover - assertion aid
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(m,)) for m in manifests]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    # Exactly one manifest is in effect, and it is one of the submitted ones.
    final = stored(archive, "p")
    assert final in [dict(m) for m in manifests]
    assert archive.batch_info("p").version == 1 + len(manifests)


def test_read_snapshot_pins_one_complete_batch(archive):
    archive.takeover_batch("p", [("0", 10), ("1", 20)])
    seen = {}

    with archive.snapshot("p") as snapshot:
        catalog = snapshot.catalog()
        # A full takeover lands while the snapshot is open.
        archive.takeover_batch("p", [("2", 99)])
        seen["catalog"] = catalog
        seen["populations"] = snapshot.populations(["0", "1"])
        from app.archive import MissingCells

        with pytest.raises(MissingCells):
            snapshot.populations(["2"])

    assert seen["catalog"] == ["0", "1"]
    assert seen["populations"] == {"0": 10, "1": 20}


def test_failed_takeover_keeps_last_successful_archive_queryable(client, archive, monkeypatch):
    submit(client, "p", [("0", 10), ("01", 4)])
    before = archive.batch_info("p")

    original_apply = Archive._apply_delta
    calls = {"n": 0}

    def explode(self, conn, period, removed, added, changed, desired):
        original_apply(self, conn, period, removed, added, changed, desired)
        calls["n"] += 1
        raise RuntimeError("disk full")

    monkeypatch.setattr(Archive, "_apply_delta", explode)
    with pytest.raises(RuntimeError):
        archive.takeover_batch("p", [("0", 11), ("02", 5)])
    assert calls["n"] == 1
    monkeypatch.undo()

    # The failed write was rolled back completely; the last successful batch is
    # still readable and can still serve a census query.
    after = archive.batch_info("p")
    assert after.version == before.version
    assert stored(archive, "p") == {"0": 10, "01": 4}

    q = client.post("/census/query", json={"period": "p", "cells": ["00", "02", "03"]})
    assert q.status_code == 200, q.text
    assert q.json()["total_population"] == 6


def test_old_database_without_takeover_columns_is_usable(tmp_path):
    path = tmp_path / "old.sqlite3"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE batches (period TEXT PRIMARY KEY, created_at TEXT NOT NULL);
        CREATE TABLE cells (
            period TEXT NOT NULL,
            cell TEXT NOT NULL,
            population INTEGER NOT NULL,
            PRIMARY KEY (period, cell)
        );
        INSERT INTO batches(period, created_at) VALUES('p', '2020-01-01T00:00:00+00:00');
        INSERT INTO cells(period, cell, population) VALUES
            ('p', '0', 10), ('p', '1', 20);
        """
    )
    conn.commit()
    conn.close()

    archive = Archive(path)
    legacy = archive.read_batch("p")
    assert legacy.cells == {"0": 10, "1": 20}
    assert legacy.version == 1
    assert (legacy.cell_count, legacy.total_population) == (2, 30)

    # An old archive can be taken over in place.
    info = archive.takeover_batch("p", [("1", 25), ("2", 30)])
    assert stored(archive, "p") == {"1": 25, "2": 30}
    assert info.version == 2
    assert (info.inserted_cells, info.updated_cells, info.deleted_cells) == (1, 1, 1)

    # And a second, brand-new period still uses the plain creation path.
    fresh = archive.replace_batch("q", [("0", 1)])
    assert fresh.version == 1


def test_api_takeover_response_matches_the_existing_contract(client):
    assert submit(client, "2024", [("0", 10), ("1", 20)]).status_code == 201
    r = submit(client, "2024", [("1", 25), ("2", 30)], replace=True)
    assert r.status_code == 201, r.text
    body = r.json()
    # The POST /archive request and response shapes are unchanged.
    assert set(body) == {
        "period",
        "cell_count",
        "total_population",
        "created_at",
        "replaced",
    }
    assert body["replaced"] is True
    assert body["cell_count"] == 2
    assert body["total_population"] == 55

    meta = client.get("/archive/2024").json()
    assert (meta["cell_count"], meta["total_population"]) == (2, 55)

    q = client.post(
        "/census/query", json={"period": "2024", "cells": ["2"]}
    )
    assert q.status_code == 200, q.text
    assert q.json()["total_population"] == 30


def test_api_takeover_of_unknown_period_is_created(client):
    r = submit(client, "new", [("0", 1)], replace=True)
    assert r.status_code == 201, r.text
    assert r.json()["replaced"] is True
    assert client.get("/archive/new").json()["cell_count"] == 1


def test_takeover_unknown_period_read_raises(archive):
    with pytest.raises(UnknownPeriod):
        archive.read_batch("nope")


def test_takeover_unknown_period_read_raises(archive):
    with pytest.raises(UnknownPeriod):
        archive.read_batch("nope")
