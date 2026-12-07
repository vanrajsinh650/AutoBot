"""Offline regression tests for the hosted review-only release."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import make_mocked_request

from src.application.autofill_policy import verified_contact_answer
from src.application.preparation import ApplicationPreparationService
from src.application.workflows import ExternalATSWorkflowManager
from src.discovery.models import NormalizedJob, SourceType
from src.browser.easy_apply_actuator import EasyApplyActuator
from src.browser.external_apply_actuator import ExternalApplyActuator
from src.web.routes import approve_application_pack_handler
from src.web.server import create_app, review_only_handler


@pytest.mark.parametrize("label,field_type,options", [
    ("How many years?", "number", None),
    ("Authorized to work in the US?", "radio", ["Yes", "No"]),
    ("Will you require sponsorship?", "text", None),
    ("I consent to the terms", "checkbox", None),
    ("Referrer's email address", "text", None),
    ("First name", "select", ["Ada"]),
])
def test_unknown_or_sensitive_fields_remain_blank(label, field_type, options):
    profile = {"first_name": "Ada", "email": "ada@example.invalid", "sponsorship_required": "No"}
    assert verified_contact_answer(label, profile, options, field_type) == ""


def test_known_contact_fact_only():
    assert verified_contact_answer("Email address *", {"email": "ada@example.invalid"}) == "ada@example.invalid"
    assert verified_contact_answer("Email", {}) == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("actuator", [EasyApplyActuator, ExternalApplyActuator])
async def test_legacy_actuator_never_touches_browser(actuator):
    # The objects intentionally have no page, network, or resume to touch.
    instance = actuator.__new__(actuator)
    for dry_run in (False, True):
        assert await instance.apply(object(), dry_run=dry_run) is False
        assert instance.last_outcome["reason_code"] == "REVIEW_ONLY"
    if actuator is EasyApplyActuator:
        await instance._fill_checkboxes()
    else:
        assert await instance._fill_checkboxes(None) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [
    "/api/run", "/api/portals/apply", "/api/portals/apply-direct",
    "/api/application/direct-apply", "/api/application/submit-external",
])
async def test_legacy_route_resolves_to_review_only(path):
    app = create_app()
    request = make_mocked_request("POST", path, app=app)
    route = await app.router.resolve(request)
    assert route.handler is review_only_handler
    assert (await route.handler(request)).status == 409


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{"pack_id": 1}, {"pack_id": 1, "approved": "false"}])
async def test_approval_rejects_absent_or_string_values(payload, monkeypatch):
    monkeypatch.setattr("src.web.routes.get_current_user_id", lambda _request: 1)
    request = SimpleNamespace(json=AsyncMock(return_value=payload))
    assert (await approve_application_pack_handler(request)).status == 400


def test_screening_drafts_have_no_assumed_answers(isolated_test_database):
    job = NormalizedJob(
        stable_id="test:fixture:1",
        source_name="Fixture",
        source_type=SourceType.LEVER,
        title="Backend developer",
        company="Fixture Company",
        description="Python",
        application_url="https://jobs.lever.co/fixture/1",
    )
    pack = ApplicationPreparationService(isolated_test_database).prepare_application_pack(1, job)
    assert pack["question_drafts"]
    assert all(q["requires_review"] and q["draft_answer"] == "" for q in pack["question_drafts"])


def test_approved_pack_does_not_fabricate_submission(monkeypatch, isolated_test_database):
    def unexpected_write(*_args, **_kwargs):
        pytest.fail("Review-only path attempted to write a submission record")

    monkeypatch.setattr("src.application.workflows.save_application", unexpected_write)
    manager = ExternalATSWorkflowManager(isolated_test_database)
    job = NormalizedJob(
        stable_id="test:fixture:2",
        source_name="Fixture",
        source_type=SourceType.LEVER,
        title="Backend developer",
        company="Fixture Company",
        description="Python",
        application_url="https://jobs.lever.co/fixture/2",
    )
    result = manager.execute_assisted_application(1, job, {"user_approved": True})
    assert result["status"] == "requires_manual"
    assert result["submitted"] is False
