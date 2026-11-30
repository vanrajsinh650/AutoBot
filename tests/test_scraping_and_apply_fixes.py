"""Regression tests for scraping hydration, authwall recovery, matching, equalizer guard, and FormRAG PII safety."""

from unittest.mock import AsyncMock, MagicMock
import pytest

from src.agent.state import JobPosting
from src.browser.career_page_equalizer import equalize_career_hub_url
from src.browser.external_apply_actuator import ExternalApplyActuator
from src.browser.navigator import LinkedInNavigator
from src.browser.popup_handler import is_authwall_url, recover_from_authwall
from src.matching.scorer import DeterministicFitScorer, JobRequirementsExtracted
from src.memory.form_rag import FormRAG
from src.memory.models import FieldType, RetrievedChunk
from src.utils.config import AppConfig


def test_is_authwall_url_handles_session_redirect_underscore():
    assert is_authwall_url(
        "https://www.linkedin.com/login/?session_redirect=https%3A%2F%2Fwww.linkedin.com%2Fjobs%2Fsearch%2F"
    )
    assert is_authwall_url(
        "https://www.linkedin.com/uas/login?session_redirect=%2Fjobs%2Fview%2F4481273790%2F&skipRedirect=true"
    )


@pytest.mark.asyncio
async def test_recover_from_authwall_parses_relative_session_redirect():
    page = AsyncMock()
    page.url = "https://www.linkedin.com/uas/login?session_redirect=%2Fjobs%2Fview%2F4481273790%2F"
    page.goto = AsyncMock()
    page.set_extra_http_headers = AsyncMock()

    await recover_from_authwall(page)
    page.goto.assert_called_once()
    target_url = page.goto.call_args[0][0]
    assert "currentJobId=4481273790" in target_url


def test_build_search_url_does_not_force_easy_apply_only_from_apply_flag():
    cfg = AppConfig()
    cfg.search.easy_apply_only = False
    cfg.apply.easy_apply = True
    nav = LinkedInNavigator(manager=MagicMock(), cfg=cfg)
    url = nav.build_search_url("Python Developer", "India")
    assert "f_LF=f_AL" not in url

    cfg.search.easy_apply_only = True
    url_only = nav.build_search_url("Python Developer", "India")
    assert "f_LF=f_AL" in url_only


@pytest.mark.asyncio
async def test_equalize_career_hub_preserves_specific_ats_requisition():
    page = AsyncMock()
    page.url = "https://job-boards.greenhouse.io/discord/jobs/8942144002"
    res = await equalize_career_hub_url(
        page=page,
        target_title="Data Engineer",
        company="Discord",
        current_url=page.url,
    )
    assert res is None
    page.evaluate.assert_not_called()
    page.goto.assert_not_called()


def test_scorer_uses_resume_evidence_and_software_role_alignment():
    profile = {
        "full_name": "VANRAJ SOLANKI",
        "technical_skills": ["Python", "FastAPI", "Django", "SQL", "Git", "REST"],
        "experience": [],
        "education": [],
    }
    prefs = {"target_roles": ["Software Engineer"]}
    evidence = [
        {"section": "experience", "content": "Built FastAPI and Django REST APIs in Python with SQL databases for B.Tech Computer project."}
    ]
    reqs = JobRequirementsExtracted(
        required_skills=["Python", "FastAPI", "Django", "SQL"],
        preferred_skills=["Git", "REST"],
        responsibilities=["Develop scalable backend REST APIs in Python and Django"],
        min_years_experience=1.0,
        required_degree="bachelor",
    )
    breakdown = DeterministicFitScorer.calculate_score(
        candidate_profile=profile,
        candidate_preferences=prefs,
        job_title="Python Developer",
        job_reqs=reqs,
        resume_evidence=evidence,
    )
    assert breakdown.overall_score >= 75.0


def test_form_rag_rejects_orbit_proxy_meta_response():
    fake_llm = MagicMock()
    fake_llm.invoke.return_value = MagicMock(
        content="It looks like your message only contained `-`. How can I help you with **Orbit** today?"
    )
    retriever = MagicMock()
    chunk = RetrievedChunk(content="VANRAJ SOLANKI, Gujarat, India", section="contact", source="resume", score=0.9)
    rag = FormRAG(retriever=retriever, llm=fake_llm, config_answers={})
    ans = rag._generate_llm_answer(fake_llm, "City", FieldType.TEXT, None, [chunk])
    assert ans == ""


def test_external_apply_skips_form_rag_for_missing_pii_hints():
    mock_rag = MagicMock(spec=FormRAG)
    actuator = ExternalApplyActuator(
        context=AsyncMock(),
        form_rag=mock_rag,
        cfg=AppConfig(),
        candidate_info={"first_name": "Vanraj", "last_name": "Solanki"},
    )
    ans = actuator._resolve_question("Postal / Zip Code", field_type="text", required=False)
    assert ans == ""
    mock_rag.answer_question.assert_not_called()
