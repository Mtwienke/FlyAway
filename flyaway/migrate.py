"""Rehearse upgrades on a private copy before writing to an existing database."""

import argparse
import json
import os
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime
from pathlib import Path

from .audit import inventory, readonly
from .matching import record_source
from .models import Offer, Query

VERSION = 4


def _index_history(db):
    for row in db.execute("""
        SELECT a.id, j.provider, q.data, a.started_at FROM attempts a
        JOIN jobs j ON j.id=a.job JOIN queries q ON q.id=a.query
    """):
        attempt, provider, data, started = row
        query = Query.model_validate_json(data)
        db.execute("INSERT INTO request_usage VALUES (?,?,?,?,1,0,NULL,NULL)",
                   (attempt, provider, query.key(provider, ""), started))
    for row in db.execute("""
        SELECT o.id, j.provider, q.data, o.data, o.retrieved_at FROM observations o
        JOIN attempts a ON a.id=o.attempt JOIN jobs j ON j.id=a.job JOIN queries q ON q.id=a.query
        ORDER BY o.id
    """):
        obs, provider, query, data, retrieved = row
        record_source(db, obs, provider, Query.model_validate_json(query), Offer.model_validate_json(data),
                      datetime.fromisoformat(retrieved), historical=True)
    if db.execute("SELECT COUNT(*) FROM observations").fetchone()[0] != db.execute(
        "SELECT COUNT(*) FROM observation_sources"
    ).fetchone()[0]:
        raise ValueError("Incomplete observation provenance")


def upgrade(path: Path, expected: dict | None = None):
    with closing(sqlite3.connect(path, timeout=15)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if not 0 <= version <= VERSION:
            raise ValueError("Unsupported database version")
        if expected and inventory(db) != expected:
            raise ValueError("Database changed during rehearsal")
        for number in range(version + 1, VERSION + 1):
            name = "schema.sql" if number == 1 else f"schema_{number:03d}.sql"
            statement = ""
            for line in Path(__file__).with_name(name).read_text().splitlines(keepends=True):
                statement += line
                if sqlite3.complete_statement(statement):
                    db.execute(statement)
                    statement = ""
            if db.execute("PRAGMA user_version").fetchone()[0] != number:
                raise ValueError("Incomplete migration")
            if number == 3:
                _index_history(db)
        if expected:
            after = inventory(db)
            for table, before in expected["tables"].items():
                # v2 appends the nullable status column to v1 observations.
                if version == 1 and table == "observations":
                    if before["rows"] != after["tables"][table]["rows"]:
                        raise ValueError("Observation count changed")
                elif before != after["tables"][table]:
                    raise ValueError(f"Original table changed: {table}")


def backup(db, path):
    os.close(os.open(path, os.O_CREAT | os.O_EXCL, 0o600))
    with closing(sqlite3.connect(path)) as target:
        db.backup(target)


def initialize(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists() or not path.stat().st_size:
        upgrade(path)
        return
    with readonly(path) as db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == VERSION:
            return
        if version not in (1, 2, 3):
            raise ValueError(f"Unsupported database version {version}")
        folder = Path(tempfile.mkdtemp(dir=path.parent, prefix=f"backup-v{version}-"))
        original = folder / "before.sqlite"
        backup(db, original)
    with readonly(original) as db, tempfile.TemporaryDirectory(dir=folder) as temp:
        before = inventory(db)
        (folder / "inventory.json").write_text(json.dumps(before, indent=2))
        trial = Path(temp) / "trial.sqlite"
        backup(db, trial)
        upgrade(trial, before)
    upgrade(path, before)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Rehearse on a new file, leaving the source database read-only")
    parser.add_argument("database", type=Path)
    parser.add_argument("--copy-to", type=Path, required=True)
    args = parser.parse_args()
    with readonly(args.database) as source:
        original = inventory(source)
        backup(source, args.copy_to)
    upgrade(args.copy_to, original)
    with readonly(args.copy_to) as trial:
        print(json.dumps(inventory(trial), indent=2))
