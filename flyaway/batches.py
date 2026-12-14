"""Batch membership and the single-consumer report outbox shared by n8n and analytics."""

import json
from collections import defaultdict
from contextlib import nullcontext
from uuid import uuid4

from .models import digest
from .monitoring import consolidated
from .store import stamp


class SnapshotReader:
    def __init__(self, db):
        self.db = db

    def connect(self):
        return nullcontext(self.db)


def latest(db, scope):
    return db.execute("SELECT * FROM monitor_batches WHERE scope=? ORDER BY rowid DESC LIMIT 1", (scope,)).fetchone()


def members(db, batch):
    rows = []
    for item in json.loads(batch["jobs"]):
        row = db.execute("SELECT * FROM jobs WHERE id=?", (item["id"],)).fetchone()
        if not row:
            raise ValueError("Missing monitor job")
        rows.append(row)
    return rows


def report(db, batch):
    return consolidated(
        SnapshotReader(db),
        members(db, batch),
        day=batch["day"],
        skipped=json.loads(batch["skipped"]),
        evaluation=batch["evaluation"],
    )


def evaluation_reports(db, trial):
    """Include reused manual work without changing its observation or decision timestamps."""
    bounds = (str(trial.start), str(trial.end))
    days = {}
    for batch in db.execute(
        "SELECT * FROM monitor_batches WHERE evaluation=1 AND day BETWEEN ? AND ? ORDER BY rowid", bounds
    ):
        days[batch["day"]] = batch
    reports = {day: report(db, batch) for day, batch in days.items()}
    # Pre-v4 searches do not have a batch envelope.
    older = defaultdict(list)
    for job in db.execute(
        "SELECT * FROM jobs WHERE json_extract(snapshot,'$.evaluation.day') BETWEEN ? AND ? ORDER BY created_at",
        bounds,
    ):
        day = json.loads(job["snapshot"])["evaluation"]["day"]
        if day not in reports:
            older[day].append(job)
    for day, jobs in older.items():
        reports[day] = consolidated(SnapshotReader(db), jobs, day=day, evaluation=True)
    return reports


def submission(db, batch, *, created=False):
    jobs = json.loads(batch["jobs"])
    if not created:
        jobs = [{**job, "created": False, "reuse_reason": "existing_batch"} for job in jobs]
    return {
        "batch_id": batch["id"],
        "jobs": jobs,
        "skipped": json.loads(batch["skipped"]),
        "report_path": f"/batches/{batch['id']}",
        "follow": created,
        "recover": False,
        "delivery": batch["status"],
        "day": batch["day"],
    }


def catch_up(db, batch):
    # An existing execution may still be polling. Only resume completed reports.
    # A claim, including one where SMTP acceptance is uncertain, is never replayed.
    if batch["source"] == "schedule":
        ready = db.execute("""
            SELECT * FROM monitor_batches b WHERE source='schedule' AND status='pending'
            AND NOT EXISTS (
              SELECT 1 FROM json_each(b.jobs) x JOIN jobs j ON j.id=json_extract(x.value,'$.id')
              WHERE j.state IN ('queued','running')
            ) ORDER BY b.rowid LIMIT 1
        """).fetchone()
        if ready:
            return {**submission(db, ready), "recover": True}
    return submission(db, batch)


def remember(store, scope, day, source, evaluation, jobs, skipped):
    key = digest([scope, [job["id"] for job in jobs], skipped])
    with store.connect(write=True) as db:
        inserted = db.execute(
            """
            INSERT OR IGNORE INTO monitor_batches(id,scope,day,source,evaluation,jobs,skipped,updated_at)
            VALUES (?,?,?,?,?,?,?,?)
        """,
            (key, scope, str(day), source, evaluation, json.dumps(jobs), json.dumps(skipped), stamp()),
        ).rowcount
        batch = db.execute("SELECT * FROM monitor_batches WHERE id=?", (key,)).fetchone()
        return submission(db, batch, created=True) if inserted else catch_up(db, batch)


def claim(db, batch):
    token = uuid4().hex
    claimed = db.execute(
        """
        UPDATE monitor_batches SET status='claimed',claim=?,updated_at=?
        WHERE id=? AND status='pending' AND NOT EXISTS (
          SELECT 1 FROM json_each(monitor_batches.jobs) x JOIN jobs j ON j.id=json_extract(x.value,'$.id')
          WHERE j.state IN ('queued','running')
        )
    """,
        (token, stamp(), batch["id"]),
    ).rowcount
    return {"claimed": bool(claimed), "claim": token if claimed else None}


def acknowledge(db, batch_id, token, status):
    return db.execute(
        """
        UPDATE monitor_batches SET status=?,updated_at=?
        WHERE id=? AND claim=? AND status IN ('claimed',?)
    """,
        (status, stamp(), batch_id, token, status),
    ).rowcount
