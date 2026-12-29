"""
Global Pytest Configuration and Hard Isolation Guards for AutoBot v2.1.
Enforces that tests NEVER read or write to production logs/autobot.db.
"""

import os
from pathlib import Path
import pytest
import tempfile

from src.storage.db import DEFAULT_DB_PATH, init_db, get_db_connection


@pytest.fixture(autouse=True)
def isolated_test_database(tmp_path, monkeypatch):
    """
    Autouse fixture that runs before EVERY test.
    Forces all database operations in tests to target a fresh isolated SQLite DB in tmp_path.
    """
    test_db = tmp_path / "isolated_test.db"
    monkeypatch.setenv("AUTOBOT_DB_PATH", str(test_db))
    monkeypatch.setenv("AUTOBOT_DATA_DIR", str(tmp_path / "data"))
    try:
        import src.browser.proof_audit as _proof_audit
        monkeypatch.setattr(_proof_audit, "PROOF_DIR", tmp_path / "proofs")
    except Exception:
        pass
    
    # Initialize schema migrations on the temporary test database
    init_db(str(test_db))
    
    # Clear in-memory brute-force attempt trackers between tests
    try:
        from src.storage.auth import reset_all_login_attempts
        reset_all_login_attempts()
    except Exception:
        pass

    yield str(test_db)

    # Teardown: clear login attempt trackers
    try:
        from src.storage.auth import reset_all_login_attempts
        reset_all_login_attempts()
    except Exception:
        pass

@pytest.fixture(autouse=True)
def intercepted_dispatch_budget(request, isolated_test_database, monkeypatch):
    """Only intercepted browser suites opt into the fixture policy. No live flag."""
    if request.module.__name__.split(".")[-1] not in {
        "test_reviewed_pipeline",
        "test_application_volume",
        "test_dispatch_contract",
        "test_review_replay",
    }:
        return
    from src.application import dispatch

    with get_db_connection() as db:
        assert (
            str(db.execute("pragma database_list").fetchone()[2])
            == isolated_test_database
        )
        db.execute("insert into dispatch_policy(user_id,cap,fixture) values(1,150,1)")
        db.execute("""create trigger fixture_budget after insert on users begin
            insert or ignore into dispatch_policy(user_id,cap,fixture) values(new.id,150,1);
            end""")
    monkeypatch.setattr(dispatch, "transport_enabled", lambda: True)


@pytest.fixture
def sample_resume(tmp_path, monkeypatch):
    """Use an actual parsed PDF with fictional details, independent of local data."""
    from reportlab.pdfgen import canvas

    from src.api.shared import get_active_config
    from src.utils.config import get_config

    path = tmp_path / "sample.pdf"
    pdf = canvas.Canvas(str(path))
    for i, text in enumerate(
        [
            "Taylor Sample",
            "Gujarat, India | taylor@example.invalid",
            "https://www.linkedin.com/in/test-profile-example/",
            "https://github.com/example-test-profile",
            "Education",
            "Bachelor of Computer Applications (BCA) 2024 - Present",
            "Sample University, Gujarat, India",
            "Skills",
            "Python, SQL, FastAPI",
        ]
    ):
        pdf.drawString(72, 760 - 26 * i, text)
    pdf.save()
    for config in (get_config(), get_active_config()):
        monkeypatch.setattr(config.profile, "resume_path", str(path))
    return path
