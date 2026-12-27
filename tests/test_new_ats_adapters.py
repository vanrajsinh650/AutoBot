"""
Offline tests for the 5 public ATS discovery adapters:
SmartRecruiters, Pinpoint, Personio, Teamtailor, and BambooHR.
"""

from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from src.discovery.adapters.bamboohr import BambooHRAdapter
from src.discovery.adapters.personio import PersonioAdapter
from src.discovery.adapters.pinpoint import PinpointAdapter
from src.discovery.adapters.smartrecruiters import SmartRecruitersAdapter
from src.discovery.adapters.teamtailor import TeamtailorAdapter
from src.discovery.models import EmploymentType, JobSourceConfig, SourceType
from src.discovery.registry import JobDiscoveryEngine
from src.discovery.security import SSRFValidationError, validate_ats_url


def _mock_session(status: int = 200, json_data=None, text_data: str | None = None):
    resp = MagicMock()
    resp.status = status
    resp.headers = {}
    resp.connection = None
    resp.content = None
    if json_data is not None:
        resp.json = AsyncMock(return_value=json_data)
    if text_data is not None:
        resp.text = AsyncMock(return_value=text_data)

    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=resp)
    ctx.__aexit__ = AsyncMock(return_value=False)

    session = MagicMock()
    session.closed = False
    session.get = MagicMock(return_value=ctx)
    return session


def test_registry_maps_all_new_ats_adapters(tmp_path):
    engine = JobDiscoveryEngine(db_path=str(tmp_path / "test.db"))
    expected = {
        SourceType.SMARTRECRUITERS: SmartRecruitersAdapter,
        SourceType.PINPOINT: PinpointAdapter,
        SourceType.PERSONIO: PersonioAdapter,
        SourceType.TEAMTAILOR: TeamtailorAdapter,
        SourceType.BAMBOOHR: BambooHRAdapter,
    }
    for st, cls in expected.items():
        cfg = JobSourceConfig(name="Acme", source_type=st, board_token_or_slug="acme")
        assert isinstance(engine._get_adapter(cfg), cls)


def test_wildcard_ssrf_allowlist():
    with patch("src.discovery.security.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
        assert validate_ats_url("https://acme.pinpointhq.com/postings.json", SourceType.PINPOINT)
        assert validate_ats_url("https://acme.jobs.personio.de/xml?language=en", SourceType.PERSONIO)
        assert validate_ats_url("https://acme.teamtailor.com/jobs.rss", SourceType.TEAMTAILOR)
        assert validate_ats_url("https://acme.bamboohr.com/careers/list", SourceType.BAMBOOHR)
        assert validate_ats_url("https://api.smartrecruiters.com/v1/companies/acme/postings", SourceType.SMARTRECRUITERS)

    with pytest.raises(SSRFValidationError):
        validate_ats_url("https://pinpointhq.com/postings.json", SourceType.PINPOINT)
    with pytest.raises(SSRFValidationError):
        validate_ats_url("https://evil.com/postings.json", SourceType.PINPOINT)
    with pytest.raises(SSRFValidationError):
        validate_ats_url("http://acme.bamboohr.com/careers/list", SourceType.BAMBOOHR)


@pytest.mark.asyncio
async def test_pinpoint_adapter_parses_jobs():
    cfg = JobSourceConfig(name="Acme", source_type=SourceType.PINPOINT, board_token_or_slug="acme")
    session = _mock_session(
        json_data={
            "data": [
                {
                    "id": "pp-1",
                    "title": "Senior Backend Engineer",
                    "description": "<p>Build distributed Python APIs.</p>",
                    "location": {"name": "Remote - US"},
                    "workplace_type": "remote",
                    "employment_type_text": "Full-time",
                    "compensation_minimum": 140000,
                    "compensation_maximum": 180000,
                    "compensation_currency": "USD",
                    "url": "https://acme.pinpointhq.com/postings/pp-1",
                }
            ]
        }
    )
    with patch("src.discovery.security.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
        jobs = await PinpointAdapter(cfg).fetch_jobs(session=session)
    assert len(jobs) == 1
    assert jobs[0].stable_id == "pinpoint:acme:pp-1"
    assert jobs[0].is_remote is True
    assert jobs[0].compensation_min == 140000.0
    assert jobs[0].currency == "USD"


@pytest.mark.asyncio
async def test_personio_adapter_parses_xml_and_rejects_doctype():
    cfg = JobSourceConfig(name="Acme", source_type=SourceType.PERSONIO, board_token_or_slug="acme")
    xml_ok = """<?xml version="1.0" encoding="UTF-8"?>
    <workzag-jobs>
      <position>
        <id>42</id>
        <name>Platform Engineer</name>
        <office>Berlin</office>
        <department>Engineering</department>
        <employmentType>permanent</employmentType>
        <schedule>full-time</schedule>
        <createdAt>2026-01-01</createdAt>
        <jobDescriptions>
          <jobDescription><name>Role</name><value>&lt;p&gt;Scale infra.&lt;/p&gt;</value></jobDescription>
        </jobDescriptions>
      </position>
    </workzag-jobs>"""
    with patch("src.discovery.security.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
        jobs = await PersonioAdapter(cfg).fetch_jobs(session=_mock_session(text_data=xml_ok))
        assert len(jobs) == 1
        assert jobs[0].stable_id == "personio:acme:42"
        assert jobs[0].location == "Berlin"
        assert "Scale infra." in jobs[0].description

        xxe_xml = '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><workzag-jobs/>'
        assert await PersonioAdapter(cfg).fetch_jobs(session=_mock_session(text_data=xxe_xml)) == []


@pytest.mark.asyncio
async def test_teamtailor_adapter_parses_rss():
    cfg = JobSourceConfig(name="Acme", source_type=SourceType.TEAMTAILOR, board_token_or_slug="acme")
    rss_ok = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0" xmlns:tt="https://teamtailor.com/locations">
      <channel>
        <item>
          <title>ML Intern</title>
          <link>https://acme.teamtailor.com/jobs/101-ml-intern</link>
          <guid>https://acme.teamtailor.com/jobs/101-ml-intern</guid>
          <description>&lt;p&gt;Work on RAG pipelines.&lt;/p&gt;</description>
          <tt:location>Stockholm</tt:location>
          <tt:remote>false</tt:remote>
          <pubDate>Mon, 01 Dec 2026 10:00:00 +0000</pubDate>
        </item>
      </channel>
    </rss>"""
    with patch("src.discovery.security.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
        jobs = await TeamtailorAdapter(cfg).fetch_jobs(session=_mock_session(text_data=rss_ok))
    assert len(jobs) == 1
    assert jobs[0].employment_type == EmploymentType.INTERNSHIP
    assert jobs[0].location == "Stockholm"
    assert jobs[0].is_remote is False


@pytest.mark.asyncio
async def test_bamboohr_and_smartrecruiters_adapters():
    bamboo_cfg = JobSourceConfig(name="Acme", source_type=SourceType.BAMBOOHR, board_token_or_slug="acme")
    bamboo_session = _mock_session(
        json_data={
            "result": [
                {
                    "id": 77,
                    "jobOpeningName": "QA Engineer",
                    "departmentLabel": "Quality",
                    "employmentStatusLabel": "Full-Time",
                    "location": {"city": "Austin", "state": "TX", "country": "United States", "isRemote": True},
                    "datePosted": "2026-02-01",
                }
            ]
        }
    )

    sr_cfg = JobSourceConfig(name="Acme", source_type=SourceType.SMARTRECRUITERS, board_token_or_slug="acme")
    sr_session = _mock_session(
        json_data={
            "totalFound": 1,
            "content": [
                {
                    "id": "sr-99",
                    "name": "Staff Data Engineer",
                    "company": {"name": "Acme Corp"},
                    "location": {"city": "London", "region": "", "country": "gb", "remote": False},
                    "typeOfEmployment": {"label": "Full-time"},
                    "department": {"label": "Data"},
                    "releasedDate": "2026-02-10T00:00:00Z",
                }
            ],
        }
    )

    with patch("src.discovery.security.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
        b_jobs = await BambooHRAdapter(bamboo_cfg).fetch_jobs(session=bamboo_session)
        s_jobs = await SmartRecruitersAdapter(sr_cfg).fetch_jobs(session=sr_session)

    assert len(b_jobs) == 1
    assert b_jobs[0].stable_id == "bamboohr:acme:77"
    assert b_jobs[0].is_remote is True

    assert len(s_jobs) == 1
    assert s_jobs[0].stable_id == "smartrecruiters:acme:sr-99"
    assert s_jobs[0].company == "Acme Corp"
