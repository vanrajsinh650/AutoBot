import json
import sqlite3

import pytest

from src.application import reviewed
from src.application.preflight import phone_pair, preflight
from src.application.questions import scope
from src.matching.scorer import DeterministicFitScorer, JobRequirementsExtracted
from src.storage.db import get_db_connection
from src.storage.migrations import run_migrations
from tests.test_reviewed_pipeline import seed


def test_old_v15_repair():
    with get_db_connection() as db:
        db.execute("delete from schema_migrations where version>=16")
        db.execute(
            "insert or ignore into schema_migrations values(15,'then','early schema')"
        )
        db.execute("alter table review_memory drop column options")
        db.execute("alter table review_memory drop column label")
        db.execute("insert into review_memory values(1,'key','private',1)")
        db.execute("drop table board_observations")
        run_migrations(db)
        run_migrations(db)
        assert tuple(
            db.execute("select answer,label,options from review_memory").fetchone()
        ) == ("private", "", "")
        assert db.execute("select count(*) from board_observations").fetchone()[0] == 0


def field(label, kind="text", **values):
    return {
        "label": label,
        "type": kind,
        "required": True,
        "options": [],
        "value": "",
    } | values


def test_phone_context_and_unambiguous_dial_code():
    job = {"phone": "+91 99999 00000"}
    fields = [
        field(
            "Country", "combobox", name="country", options=["India +91", "France +33"]
        ),
        field("Phone", "tel", name="phone"),
    ]
    assert phone_pair(fields, job["phone"]) == (0, "India +91", "9999900000")
    preflight(job, fields, ["India +91", "9999900000"])
    for answers in [["India +91", job["phone"]], ["France +33", "9999900000"]]:
        with pytest.raises(ValueError):
            preflight(job, fields, answers)
    fields[0]["options"] = ["US +1", "Canada +1"]
    assert not phone_pair(fields, "+1 555 1234567")


@pytest.mark.parametrize(
    "label,value",
    [
        ("First Name", "B"),
        ("Email", "other@example.org"),
        ("Expected Salary", "0 LPA"),
        ("Current salary", "6 LPA"),
        ("Are you legally authorized to work in India?", "No"),
    ],
)
def test_reject_conflicting_answers(label, value):
    job = {
        "full_name": "Ada Student",
        "email": "ada@example.org",
        "screening_answers": json.dumps(
            {
                "expected_salary": "6 LPA",
                "current_salary": "0 LPA",
                "india_authorized": "Yes",
            }
        ),
    }
    with pytest.raises(ValueError):
        preflight(job, [field(label)], [value])


def test_no_invented_degrees_or_years():
    score = DeterministicFitScorer.calculate_score(
        {
            "headline": "Developer",
            "experience": [{"role": "Intern"}],
            "education": [{"degree": "Bachelor", "completed": False}],
        },
        {},
        "Engineer",
        JobRequirementsExtracted(min_years_experience=1, required_degree="Bachelor"),
    )
    assert sum("Verify" in m for m in score.missing_requirements) == 2


@pytest.mark.asyncio
async def test_private_inline_memory(tmp_path, monkeypatch):
    await seed(tmp_path, monkeypatch)
    reviewed.queue_action(1, {"action": "inspect", "items": [{"key": "c:x"}]})
    f = field("Expected graduation year")
    form = {"review": "r", "fields": [f]}
    reviewed.change(dict(reviewed.claim()), "review", form=json.dumps(form))
    assert reviewed.queue_snapshot(1)["report"]["waiting"] == 1
    payload = {
        "key": "c:x",
        "review": "r",
        "confirmed": True,
        "answers": ["2030"],
        "save_answers": [0],
    }
    reviewed.queue_action(1, {"action": "approve", "items": [payload]})
    assert reviewed.queue_snapshot(1)["groups"][0]["value"] == "2030"
    assert not reviewed.queue_snapshot(2)["groups"]
    assert not scope(1, field("I consent"), "", "", "")
    assert not scope(1, field("Gender"), "", "", "")
    assert scope(1, f, "", "", "") != scope(2, f, "", "", "")


def test_score_lock_retry(monkeypatch):
    from src.matching import pipeline

    calls = []

    def first_locked():
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return get_db_connection()

    monkeypatch.setattr(pipeline, "get_db_connection", first_locked)
    assert not pipeline._save_scores(1, "stale", [])
    assert len(calls) == 2


def test_only_current_address_block_gets_suggestions():
    from src.application.preflight import address_parts

    labels = [
        "Address Line 1",
        "Address Line 2",
        "City",
        "Postal Code",
        "State",
        "Country*",
    ]
    fields = [field(label) for label in labels]
    saved = {"current_city": "Pune, Maharashtra, India"}
    assert address_parts(fields, saved) == {2: "Pune", 4: "Maharashtra", 5: "India"}
    fields[2]["label"] = "Preferred city"
    assert not address_parts(fields, saved)


@pytest.mark.asyncio
async def test_pilot_enforces_scope_and_audits_each_receipt(tmp_path, monkeypatch):
    from src.application import dispatch
    from src.application.pilot import Pilot

    await seed(tmp_path, monkeypatch)
    monkeypatch.setattr(dispatch, "transport_enabled", lambda: True)
    with get_db_connection() as db:
        db.execute("insert into dispatch_policy(user_id,cap) values(1,150)")
    task = dict(
        reviewed.queue_action(
            1, {"action": "inspect", "items": [{"key": "c:x"}]}, claim_inspection=True
        )
    )
    assert task["state"] == "inspecting"
    f = field("Email", extended_notice=True)
    reviewed.change(task, "review", form=json.dumps({"review": "token", "fields": [f]}))
    item = {
        "key": "c:x",
        "review": "token",
        "answers": ["ada@example.org"],
        "confirmed": True,
    }
    with pytest.raises(ValueError, match="disclosure"):
        reviewed.queue_action(1, {"action": "approve", "items": [item]})
    item["read_notice"] = True
    reviewed.queue_action(1, {"action": "approve", "items": [item]})
    today = dispatch.window("Asia/Kolkata")[0]
    unknown = Pilot(1, task["version"], today, frozenset())
    assert not reviewed.claim(lane="sender", pilot=unknown)
    scope = Pilot(1, task["version"], today, frozenset([(task["id"], task["attempt"])]))
    send = dict(reviewed.claim(lane="sender", pilot=scope))
    assert json.loads(send["form"])["read_notice"]
    reviewed.change(send, "sending")
    dispatch.reserve(send)
    reviewed.change(send, "submitted", receipt="isolated test evidence")
    with get_db_connection() as db:
        assert scope.audit(db) == 1
        db.execute("update applications set notes='' where user_id=1")
        with pytest.raises(ValueError, match="Tracker"):
            scope.audit(db)
