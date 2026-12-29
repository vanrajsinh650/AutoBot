"""A bounded sender for one candidate's explicitly reviewed queue entries."""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from src.application import dispatch, reviewed
from src.storage.db import get_db_connection

STAGES = (1, 5, 15, 30, 50, 100, 150)


@dataclass(frozen=True)
class Pilot:
    uid: int
    version: int
    day_start: int
    # Queue ID and inspection attempt, never just an employer name or wildcard.
    selected: frozenset[tuple[int, str]]

    def includes(self, row):
        return (
            row["user_id"] == self.uid
            and row["version"] == self.version
            and (row["id"], row["attempt"]) in self.selected
            and row["checked_eligibility"] == 1
            and row["approval"]
            and row["sent_at"] is None
            and "automatic" not in json.loads(row["form"])
        )

    def audit(self, db):
        """Reconcile each transmission before the next claim, including every stage."""
        conf = dispatch.policy(db, self.uid)
        start, end = dispatch.window(conf["zone"])
        if conf["fixture"] or start != self.day_start or conf["cap"] > STAGES[-1]:
            raise ValueError("Pilot configuration or date changed.")
        version = db.execute(
            "select file_hash,file_path from resume_versions where user_id=? and id=? and is_active=1",
            (self.uid, self.version),
        ).fetchone()
        if (
            not version
            or hashlib.sha256(Path(version["file_path"]).read_bytes()).hexdigest()
            != version["file_hash"]
        ):
            raise ValueError("Resume must be rechecked.")
        rows = db.execute(
            """select d.attempt,d.job_key,d.snapshot,d.confirmed_at,d.proof_hash,d.sent_at,
            q.id,q.approval,q.signature,q.state,q.form,q.answers,q.receipt,q.target,q.version,
            q.sent_at as queue_time,q.checked_eligibility,a.status,a.notes,a.url
            from dispatch_attempts d left join application_queue q
            on q.user_id=d.user_id and q.job_key=d.job_key and q.attempt=d.attempt
            left join applications a on a.user_id=d.user_id and a.job_id=d.job_key
            where d.user_id=? and d.sent_at>=? and d.sent_at<? order by d.sent_at""",
            (self.uid, start, end),
        )
        seen = set()
        confirmed = 0
        for row in rows:
            snapshot = json.loads(row["snapshot"])
            identity = dispatch.identity(row["target"])
            if (
                not row["id"]
                or not row["approval"]
                or not row["checked_eligibility"]
                or row["queue_time"] != row["sent_at"]
                or row["version"] != self.version
                or snapshot["version"] != self.version
                or snapshot["file_hash"] != version["file_hash"]
                or snapshot["approval"] != row["approval"]
                or snapshot["signature"] != row["signature"]
                or snapshot["expires"] <= row["sent_at"]
                or snapshot["answers"] != dispatch.digest(row["answers"])
                or snapshot["form"] != dispatch.digest(row["form"])
                or snapshot["apply_url"] != row["target"]
                or row["job_key"] != "c:" + snapshot["job_id"]
                or identity in seen
                or not db.execute(
                    "select 1 from dispatch_keys where user_id=? and identity=? and attempt=?",
                    (self.uid, identity, row["attempt"]),
                ).fetchone()
            ):
                raise ValueError(
                    "Check authorization, attachment, answers and duplicate journal."
                )
            seen.add(identity)
            if (
                row["state"] in ("uncertain", "rejected")
                and not row["confirmed_at"]
                and not row["receipt"]
                and row["status"] != "submitted"
            ):
                continue
            if (
                row["state"] != "submitted"
                or not row["receipt"]
                or row["status"] != "submitted"
                or row["url"] != row["target"]
                or not row["confirmed_at"]
                or row["confirmed_at"] < row["sent_at"]
                or row["notes"] != row["receipt"]
                or row["proof_hash"] != dispatch.digest(row["receipt"])
            ):
                raise ValueError("Tracker and receipt disagree. Stop sending.")
            confirmed += 1
        if dispatch.totals(db, self.uid, conf)[1] != confirmed:
            raise ValueError("Confirmation count differs from the daily journal.")
        return confirmed


async def send_selected(browser, pilot):
    """No polling or automatic retries. Each claim is checked under the write lock."""
    from src.application.worker import process_claim

    if not reviewed.enabled() or not dispatch.transport_enabled():
        raise ValueError("Strict reviewed sending is disabled.")
    for _ in range(len(pilot.selected)):
        row = reviewed.claim(lane="sender", pilot=pilot)
        if not row:
            return
        await process_claim(browser, row)
        with get_db_connection() as db:
            db.execute("begin")
            count = pilot.audit(db)
            current = db.execute(
                "select state,reason from application_queue where user_id=? and attempt=?",
                (pilot.uid, row["attempt"]),
            ).fetchone()
            if not current or current["state"] not in {
                "manual",
                "rejected",
                "uncertain",
                "submitted",
            }:
                raise ValueError("Unexpected worker result. Stop sending.")
            if current["state"] == "submitted" and count in STAGES:
                print(f"Audited {count} employer confirmations.")
            if current["reason"] in {"payload_mismatch", "lease_expired"}:
                raise ValueError("Review the failed worker check before continuing.")
