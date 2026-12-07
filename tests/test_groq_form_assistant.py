"""
Tests for Groq AI Form Intelligence Assistant.
Verifies apply button identification and intelligent field mapping.
"""

from unittest.mock import AsyncMock, patch
import pytest

from src.browser.groq_form_assistant import (
    _norm_q_key,
    batch_resolve_form_questions_with_groq,
    identify_apply_button_with_groq,
    inspect_form_screenshot_with_groq_vision,
    map_unrecognized_form_fields_with_groq,
)


@pytest.mark.asyncio
async def test_identify_apply_button_with_groq():
    mock_page = AsyncMock()
    mock_page.evaluate.return_value = [
        {"tag": "a", "text": "About Company", "aria": "", "href": "/about", "id": "nav_about", "dataPhAt": "", "dataAuto": ""},
        {"tag": "button", "text": "Apply Now", "aria": "Apply for Python Developer", "href": "", "id": "btn_apply_main", "dataPhAt": "apply-button", "dataAuto": ""},
        {"tag": "a", "text": "Share Job", "aria": "", "href": "#share", "id": "btn_share", "dataPhAt": "", "dataAuto": ""},
    ]

    mock_groq_response = {
        "best_index": 1,
        "selector_hint": "#btn_apply_main",
        "reason": "Button with text 'Apply Now' initiates the job application process.",
    }

    with patch("src.browser.groq_form_assistant.call_groq_json", return_value=mock_groq_response):
        selector = await identify_apply_button_with_groq(mock_page, "Python Developer")
        assert selector == "#btn_apply_main"


@pytest.mark.asyncio
async def test_map_unrecognized_form_fields_with_groq():
    mock_page = AsyncMock()
    mock_page.evaluate.return_value = [
        {"id": "field_981_fn", "name": "c_fname", "type": "text", "placeholder": "Given name", "label": "First name", "tag": "input"},
        {"id": "field_982_ln", "name": "c_lname", "type": "text", "placeholder": "Family name", "label": "Surname", "tag": "input"},
    ]

    mock_groq_response = {
        "mappings": [
            {"id": "field_981_fn", "field_type": "firstName", "fill_value": "Vanraj"},
            {"id": "field_982_ln", "field_type": "lastName", "fill_value": "Solanki"},
        ]
    }

    with patch("src.browser.groq_form_assistant.call_groq_json", return_value=mock_groq_response):
        candidate_info = {"first_name": "Vanraj", "last_name": "Solanki"}
        mappings = await map_unrecognized_form_fields_with_groq(mock_page, candidate_info)
        assert len(mappings) == 2
        assert mappings[0]["fill_value"] == "Vanraj"
        assert mappings[1]["fill_value"] == "Solanki"


def test_batch_resolve_form_questions_single_call(tmp_path):
    db_file = str(tmp_path / "batch.db")
    from src.storage.db import init_db
    init_db(db_file)

    questions = [
        {"question": "Are you legally authorized to work in India?", "field_type": "select", "options": ["Yes", "No"], "required": True},
        {"question": "Describe a distributed backend system from your experience.", "field_type": "text", "options": [], "required": True},
        {"question": "Why do you want to work at Discord?", "field_type": "text", "options": [], "required": True},
    ]

    mock_batch_resp = {
        "answers": [
            {"idx": 0, "answer": "Built production FastAPI workflows and REST APIs.", "confidence": 0.92, "needs_user_input": False, "reason": "Grounded in resume"},
            {"idx": 1, "answer": "", "confidence": 0.1, "needs_user_input": True, "reason": "Company-specific motivation"},
        ]
    }
    cand = {"first_name": "Vanraj", "last_name": "Solanki", "location": "Gujarat, India", "skills": ["Python", "FastAPI"], "work_authorization": "Yes"}

    with patch("src.browser.groq_form_assistant.call_groq_json", return_value=mock_batch_resp) as m_groq:
        res_map = batch_resolve_form_questions_with_groq(questions, candidate_info=cand, db_path=db_file)
        assert m_groq.call_count == 1

    k0 = _norm_q_key("Are you legally authorized to work in India?", ["Yes", "No"], "select")
    k1 = _norm_q_key("Describe a distributed backend system from your experience.", [], "text")
    k2 = _norm_q_key("Why do you want to work at Discord?", [], "text")
    assert res_map[k0]["confident"] is True and res_map[k0]["answer"] == "Yes"
    assert res_map[k1]["confident"] is True and "FastAPI" in res_map[k1]["answer"]
    assert res_map[k2]["confident"] is False and res_map[k2]["source"] == "unknown"


@pytest.mark.asyncio
async def test_inspect_form_screenshot_with_groq_vision():
    mock_page = AsyncMock()
    mock_page.screenshot.return_value = b"\x89PNG\r\n\x1a\nfake"
    mock_vision = {"state": "click_apply", "button_text": "Apply for this job", "reason": "Primary CTA visible"}

    with patch("src.browser.groq_form_assistant.call_groq_vision_json", return_value=mock_vision) as m_vis:
        out = await inspect_form_screenshot_with_groq_vision(mock_page, job_title="Backend Engineer")
        assert m_vis.call_count == 1
        assert out["state"] == "click_apply"
        assert out["button_text"] == "Apply for this job"


@pytest.mark.asyncio
async def test_actuator_prefetch_and_validation_audit(tmp_path):
    from src.browser.external_apply_actuator import ExternalApplyActuator

    mock_ctx = AsyncMock()
    mock_page = AsyncMock()
    mock_page.is_closed = lambda: False
    mock_page.frames = []
    mock_page.evaluate.side_effect = [
        [
            {"question": "Primary backend stack?", "field_type": "select", "options": ["Python / FastAPI", "Ruby"], "required": True},
            {"question": "Why this company?", "field_type": "text", "options": [], "required": True},
        ],
        {"invalid": ["Why this company?"], "missing": ["Why this company?"]},
    ]

    act = ExternalApplyActuator(
        context=mock_ctx,
        candidate_info={
            "first_name": "Vanraj", "last_name": "Solanki", "skills": ["Python", "FastAPI"],
            "email": "vanraj@example.com",
        },
    )
    act._question_cache = {}
    act._batch_unknown_reasons = {}

    fake_batch = {
        _norm_q_key("Primary backend stack?", ["Python / FastAPI", "Ruby"], "select"): {
            "answer": "Python / FastAPI", "confident": True, "source": "llm", "reason": "In resume",
        },
        _norm_q_key("Why this company?", [], "text"): {
            "answer": "", "confident": False, "source": "unknown", "reason": "Needs user input",
        },
    }
    with patch("src.browser.groq_form_assistant.batch_resolve_form_questions_with_groq", return_value=fake_batch):
        cached = await act._prefetch_batch_form_answers(mock_page)
        assert cached == 1

    # Review-only contract: LLM-sourced answers are cached for the draft but never
    # autofilled; _resolve_question only fills verified contact facts and records
    # everything else as unknown for candidate review.
    with patch("src.browser.groq_form_assistant.resolve_form_question_with_confidence") as m_single:
        ans = act._resolve_question("Primary backend stack?", options=["Python / FastAPI", "Ruby"], field_type="select", required=True)
        assert ans == ""
        unk = act._resolve_question("Why this company?", options=None, field_type="text", required=True)
        assert unk == ""
        # Verified contact facts are still autofilled from candidate_info.
        email = act._resolve_question("Email", options=None, field_type="email", required=True)
        assert email == "vanraj@example.com"
        assert m_single.call_count == 0
        assert len(act.unknown_questions) == 2
        assert {q["question"] for q in act.unknown_questions} == {
            "Primary backend stack?", "Why this company?",
        }

    audit = await act._audit_validation_errors(mock_page)
    assert audit["invalid"] == ["Why this company?"]
    assert audit["missing_required"] == ["Why this company?"]


def test_call_groq_json_payg_fallback(monkeypatch):
    from src.browser.groq_form_assistant import call_groq_json

    monkeypatch.setenv("GROQ_API_KEY", "gsk_primary")
    monkeypatch.setenv("GEMINI_API_KEY", "gem_fallback")

    calls = []

    def fake_post(endpoint, api_key, payload, timeout=8.0):
        calls.append((endpoint, api_key, payload["model"]))
        if "groq.com" in endpoint:
            raise RuntimeError("429 Too Many Requests")
        return {"ok": True, "source": "gemini_fallback"}

    with patch("src.browser.groq_form_assistant._post_openai_compat_json", side_effect=fake_post):
        out = call_groq_json("Say ok")
        assert out == {"ok": True, "source": "gemini_fallback"}
        assert len(calls) == 2
        assert "groq.com" in calls[0][0]
        assert "generativelanguage.googleapis.com" in calls[1][0]
