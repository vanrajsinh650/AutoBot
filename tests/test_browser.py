"""
Unit and integration tests for AutoBot v2.1 Browser & Computer Use Layer.
Verifies policy enforcement against LinkedIn automation, external ATS domain whitelisting,
anti-bot challenge detection halts, and session security.
"""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from src.agent.state import JobPosting
from src.application.workflows import AntiBotChallengeDetected, LinkedInPolicyViolationError
from src.browser.bridge import BrowserBridge
from src.browser.easy_apply_actuator import EasyApplyActuator
from src.browser.external_apply_actuator import ExternalApplyActuator
from src.browser.manager import BrowserManager
from src.browser.navigator import LinkedInNavigator
from src.memory.form_rag import FormRAG
from src.memory.models import FormAnswer
from src.utils.config import AppConfig, EnvSettings


# ── Policy Enforcement Tests: LinkedIn Prohibition ───────────────────

@pytest.fixture(autouse=True)
def enable_strict_policy(monkeypatch):
    monkeypatch.setenv("AUTOBOT_STRICT_POLICY", "1")


def test_linkedin_navigator_strictly_prohibited():
    """Verify that attempting to initialize LinkedInNavigator raises LinkedInPolicyViolationError."""
    with pytest.raises(LinkedInPolicyViolationError) as exc_info:
        LinkedInNavigator()
    assert "Compliance Policy Violation" in str(exc_info.value)
    assert "prohibited" in str(exc_info.value).lower()


def test_easy_apply_actuator_strictly_prohibited():
    """Verify that attempting to initialize EasyApplyActuator raises LinkedInPolicyViolationError."""
    with pytest.raises(LinkedInPolicyViolationError) as exc_info:
        EasyApplyActuator()
    assert "Compliance Policy Violation" in str(exc_info.value)
    assert "prohibited" in str(exc_info.value).lower()


@pytest.mark.asyncio
async def test_external_apply_actuator_prohibits_linkedin():
    """LinkedIn jobs are never automated: apply() is review-only and opens no tab."""
    context = AsyncMock()
    actuator = ExternalApplyActuator(
        context=context,
        form_rag=MagicMock(spec=FormRAG),
        cfg=AppConfig(),
    )

    linkedin_job = JobPosting(
        job_id="li_101",
        title="Backend Engineer",
        company="TechCo",
        url="https://www.linkedin.com/jobs/view/101",
    )

    result = await actuator.apply(linkedin_job)

    # Review-only contract: no automation, no browser tab, explicit REVIEW_ONLY outcome.
    assert result is False
    assert actuator.last_outcome["reason_code"] == "REVIEW_ONLY"
    assert actuator.last_outcome["status"] == "requires_manual"
    # Ensure no browser tab was opened for LinkedIn
    context.new_page.assert_not_called()


@pytest.mark.asyncio
async def test_external_apply_actuator_rejects_unauthorized_domain():
    """Non-ATS domains are never automated: apply() is review-only and opens no tab."""
    context = AsyncMock()
    actuator = ExternalApplyActuator(
        context=context,
        form_rag=MagicMock(spec=FormRAG),
        cfg=AppConfig(),
    )

    random_job = JobPosting(
        job_id="rand_1",
        title="Software Engineer",
        company="Unknown",
        url="https://sketchy-random-site.biz/apply",
    )

    result = await actuator.apply(random_job)

    assert result is False
    assert actuator.last_outcome["reason_code"] == "REVIEW_ONLY"
    context.new_page.assert_not_called()


@pytest.mark.asyncio
async def test_external_apply_actuator_authorized_ats_is_review_only(tmp_path):
    """Authorized ATS domains are no longer auto-submitted; apply() stays review-only."""
    context = AsyncMock()
    tab = AsyncMock()
    tab.url = "https://boards.greenhouse.io/stripe/jobs/101"
    tab.title = AsyncMock(return_value="Careers at Stripe")
    async def mock_evaluate(expr):
        if "innerText" in str(expr) or "document" in str(expr):
            return "Thank you for applying to Stripe! Your application has been received."
        return []
    tab.evaluate = AsyncMock(side_effect=mock_evaluate)
    context.new_page = AsyncMock(return_value=tab)

    submit_btn = AsyncMock()
    submit_btn.is_visible = AsyncMock(return_value=True)
    submit_btn.is_enabled = AsyncMock(return_value=True)

    first_name_input = AsyncMock()
    first_name_input.is_visible = AsyncMock(return_value=True)
    first_name_input.input_value = AsyncMock(return_value="")

    tab.query_selector_all = AsyncMock(return_value=[])

    async def tab_query_selector(sel):
        if "submit" in sel.lower():
            return submit_btn
        if "first" in sel.lower() or "name" in sel.lower():
            return first_name_input
        return None

    tab.query_selector = AsyncMock(side_effect=tab_query_selector)

    form_rag = MagicMock(spec=FormRAG)
    form_rag.answer_question.return_value = FormAnswer(
        question="test", answer="Sarah", confidence=1.0, source="test"
    )

    resume_file = tmp_path / "resume.pdf"
    resume_file.write_bytes(b"%PDF-1.4 mock")

    actuator = ExternalApplyActuator(
        context=context,
        form_rag=form_rag,
        cfg=AppConfig(),
        resume_path=resume_file,
    )

    job = JobPosting(
        job_id="gh-1",
        title="Software Engineer",
        company="Stripe",
        url="https://boards.greenhouse.io/stripe/jobs/101",
        is_easy_apply=False,
    )

    result = await actuator.apply(job)

    # Review-only: the actuator must not open the form, fill it, or submit it.
    assert result is False
    assert actuator.last_outcome["reason_code"] == "REVIEW_ONLY"
    assert actuator.last_outcome["success"] is False
    context.new_page.assert_not_called()
    tab.close.assert_not_called()


@pytest.mark.asyncio
async def test_external_apply_halts_on_anti_bot_challenge():
    """The actuator never reaches challenge gates: apply() is review-only, no tab opened."""
    context = AsyncMock()
    tab = AsyncMock()
    tab.url = "https://boards.greenhouse.io/challenge-running"
    context.new_page = AsyncMock(return_value=tab)

    actuator = ExternalApplyActuator(
        context=context,
        form_rag=MagicMock(spec=FormRAG),
        cfg=AppConfig(),
    )

    job = JobPosting(
        job_id="gh-challenge",
        title="Software Engineer",
        company="Acme",
        url="https://boards.greenhouse.io/acme/jobs/1",
    )

    result = await actuator.apply(job)

    # No browser automation happens at all, so no challenge is encountered or solved.
    assert result is False
    assert actuator.last_outcome["reason_code"] == "REVIEW_ONLY"
    context.new_page.assert_not_called()


@pytest.mark.asyncio
async def test_external_apply_cloudflare_greenhouse_not_blocked():
    """Verify that legitimate Cloudflare Greenhouse job postings are not falsely flagged as CAPTCHAs."""
    actuator = ExternalApplyActuator(
        context=AsyncMock(),
        form_rag=MagicMock(spec=FormRAG),
        cfg=AppConfig(),
    )

    page = AsyncMock()
    page.url = "https://boards.greenhouse.io/cloudflare/jobs/8257140"
    page.title = AsyncMock(return_value="Job Application for Systems Engineer - Data Security at Cloudflare")
    page.evaluate = AsyncMock(return_value="About Us At Cloudflare, we are on a mission to help build a better Internet...")
    page.query_selector = AsyncMock(return_value=None)

    # Must NOT raise AntiBotChallengeDetected
    await actuator.check_security_challenges(page)


# ── BrowserBridge Compliance Tests ───────────────────────────────────

@pytest.mark.asyncio
async def test_browser_bridge_rejects_linkedin_jobs():
    """Verify BrowserBridge refuses automated execution for LinkedIn jobs."""
    bridge = BrowserBridge(
        form_rag=MagicMock(),
        cfg=AppConfig(),
        env=EnvSettings(),
    )
    bridge.manager = MagicMock()
    bridge.manager.page = AsyncMock()

    easy_job = JobPosting(job_id="1", title="Dev", company="A", is_easy_apply=True, url="https://linkedin.com/jobs/1")
    with pytest.raises(LinkedInPolicyViolationError) as exc_info:
        await bridge.application_executor(easy_job)

    assert "Compliance Policy Violation" in str(exc_info.value)


@pytest.mark.asyncio
async def test_browser_bridge_rejects_search_provider():
    """Verify BrowserBridge search provider raises LinkedInPolicyViolationError."""
    bridge = BrowserBridge(
        form_rag=MagicMock(),
        cfg=AppConfig(),
        env=EnvSettings(),
    )

    with pytest.raises(LinkedInPolicyViolationError):
        await bridge.search_provider("Python", "Remote", 1)


# ── Cookie & Session Security Tests ─────────────────────────────────

@pytest.mark.asyncio
async def test_browser_manager_strips_li_at_cookie(tmp_path):
    """Verify save_session_state removes li_at cookie and never persists it to disk."""
    session_file = tmp_path / "browser_state.json"
    manager = BrowserManager(cfg=AppConfig(), env=EnvSettings(), session_file=session_file)

    mock_context = AsyncMock()
    mock_context.cookies = AsyncMock(
        return_value=[
            {"name": "li_at", "value": "secret_session_token", "domain": ".linkedin.com"},
            {"name": "session_id", "value": "allowed_token", "domain": "example.com"},
        ]
    )
    mock_context.clear_cookies = AsyncMock()
    mock_context.storage_state = AsyncMock()
    manager.context = mock_context

    await manager.save_session_state()

    # Must clear prohibited li_at cookie
    mock_context.clear_cookies.assert_called_with(name="li_at", domain=".linkedin.com")
    mock_context.storage_state.assert_called_once_with(path=str(session_file))


# ── Human Interaction Simulation Tests ──────────────────────────────

@pytest.mark.asyncio
async def test_human_behavior_visual_click_with_bounding_box():
    """Verify visual_click performs smooth motion, animation, and element click."""
    from src.utils.human_behavior import visual_click

    page = AsyncMock()
    page.evaluate = AsyncMock()
    page.mouse = AsyncMock()
    page.mouse.move = AsyncMock()
    page.mouse.click = AsyncMock()

    element = AsyncMock()
    element.scroll_into_view_if_needed = AsyncMock()
    element.bounding_box = AsyncMock(return_value={"x": 100, "y": 200, "width": 80, "height": 30})
    element.click = AsyncMock()

    success = await visual_click(page, element, action_text="Testing visual click", delay_after=0.01)

    assert success is True
    element.click.assert_called_once()
    assert page.mouse.move.called
    assert page.evaluate.called


@pytest.mark.asyncio
async def test_human_behavior_visual_type():
    """Verify visual_type focuses element and types characters with keyboard."""
    from src.utils.human_behavior import visual_type

    page = AsyncMock()
    page.evaluate = AsyncMock()
    page.mouse = AsyncMock()
    page.keyboard = AsyncMock()
    page.keyboard.type = AsyncMock()

    element = AsyncMock()
    element.bounding_box = AsyncMock(return_value={"x": 50, "y": 50, "width": 120, "height": 25})
    element.click = AsyncMock()

    await visual_type(page, element, "Hello", action_text="Entering test text")

    element.click.assert_called_once()
    assert page.keyboard.type.call_count == len("Hello")


@pytest.mark.asyncio
async def test_human_behavior_visual_type_masks_password():
    """Verify visual_type masks password text in the floating action badge."""
    from src.utils.human_behavior import visual_type

    page = AsyncMock()
    page.evaluate = AsyncMock()
    page.mouse = AsyncMock()
    page.keyboard = AsyncMock()

    element = AsyncMock()
    element.bounding_box = AsyncMock(return_value={"x": 100, "y": 100, "width": 200, "height": 30})
    element.click = AsyncMock()

    await visual_type(page, element, "super_secret_pw", is_password=True)

    for call in page.evaluate.call_args_list:
        args = call[0]
        if len(args) > 1 and isinstance(args[1], list):
            for param in args[1]:
                if isinstance(param, str):
                    assert "super_secret_pw" not in param


def test_browser_manager_rejects_brave(tmp_path):
    """Verify BrowserManager strictly refuses Brave and falls back to chromium."""
    from src.browser.manager import BrowserManager

    mgr = BrowserManager(
        backend="brave",
        executable_path="/usr/bin/brave-browser",
        session_file=tmp_path / "session.json",
        user_data_dir=tmp_path / "user_data",
        headless=True,
    )
    assert mgr.requested_backend == "chromium"
    assert mgr.executable_path is None


@pytest.mark.asyncio
async def test_anti_detection_config_and_zero_leaked_profiles(tmp_path, monkeypatch):
    """Verify AntiDetectionConfig loads from config.yaml, env '0' disables flags, and __init__ leaks no profile dirs."""
    from src.browser.manager import BrowserManager
    from src.utils.config import AntiDetectionConfig, AppConfig, get_config

    get_config.cache_clear()
    cfg = get_config()
    assert isinstance(cfg.anti_detection, AntiDetectionConfig)
    assert cfg.anti_detection.random_pause_range == [2000, 6000]

    session_dir = tmp_path / "session"
    session_dir.mkdir()
    monkeypatch.setenv("ANTI_DETECTION_ENABLED", "0")
    monkeypatch.setenv("ANTI_DETECTION_PROXY", "http://127.0.0.1:8888")

    mgr = BrowserManager(
        cfg=cfg,
        session_file=session_dir / "browser_state.json",
        headless=True,
        fresh_profile=True,
    )
    assert mgr.backend.ad_enabled is False
    assert mgr.backend.proxy == "http://127.0.0.1:8888"
    # Instantiation should not create leaked autobot_profile_* directories on disk
    assert list(session_dir.glob("autobot_profile_*")) == []

    # random_pause works safely with AntiDetectionConfig model (including when disabled)
    cfg_disabled = AppConfig(anti_detection=AntiDetectionConfig(enabled=False, random_pause_range=[5000, 5000]))
    mgr_disabled = BrowserManager(cfg=cfg_disabled, session_file=session_dir / "browser_state.json", headless=True)
    await mgr_disabled.random_pause()
    assert list(session_dir.glob("autobot_profile_*")) == []

