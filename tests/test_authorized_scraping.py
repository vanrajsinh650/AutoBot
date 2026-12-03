import json

import httpx
import pytest

from src.scraping import AutoStrategy, Settings, detect_challenge


@pytest.mark.parametrize(
    "marker,kind",
    [
        ("cf-chl-", "cloudflare"),
        ("cf-turnstile", "turnstile"),
        ("g-recaptcha", "recaptcha"),
        ("geetest", "geetest"),
    ],
)
def test_detection(marker, kind):
    assert detect_challenge(200, {}, marker) == kind


def make_client(tmp_path, handler, **options):
    settings = Settings(
        origins=("https://jobs.test",),
        rate=60000,
        cookie_dir=tmp_path / "jar",
        cookie_names=("sid",),
        **options,
    )
    return AutoStrategy(settings, transport=httpx.MockTransport(handler))


def test_local_smoke(tmp_path):
    calls = []

    def origin(request):
        calls.append(request.url.path)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private")
        return httpx.Response(503, text="<title>Just a moment...</title> cf-chl-")

    client = make_client(tmp_path, origin)
    assert client.fetch("https://other.test/jobs").error == "unauthorized_origin"
    assert client.fetch("https://jobs.test/private").error == "robots_denied"
    result = client.fetch("https://jobs.test/jobs")
    assert (result.error, result.status, result.html) == ("cloudflare", 503, "")
    assert calls == ["/robots.txt", "/robots.txt", "/jobs"]


def test_retry_and_negotiate_feed(tmp_path):
    calls = []

    def origin(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        calls.append(req.headers["Accept"])
        if len(calls) == 1:
            return httpx.Response(502)
        if len(calls) == 2:
            return httpx.Response(406)
        return httpx.Response(200, json=[{"title": "Engineer"}])

    result = make_client(tmp_path, origin).fetch("https://jobs.test/jobs")
    assert calls == ["text/html", "text/html", "application/json"]
    assert result.strategyUsed == "job_feed"
    assert "Engineer" in result.html and result.error is None


def test_cookie_reuse(tmp_path):
    seen = []

    def origin(req):
        if req.url.path == "/robots.txt":
            assert "cookie" not in req.headers
            return httpx.Response(404)
        seen.append(req.headers.get("cookie"))
        return httpx.Response(
            200,
            text="<p>Jobs</p>",
            headers=[
                ("Set-Cookie", "sid=ordinary; Secure; Path=/"),
                ("Set-Cookie", "cf_clearance=fixture-clearance-value; Secure; Path=/"),
            ],
        )

    for _ in range(2):
        result = make_client(tmp_path, origin).fetch("https://jobs.test/jobs")
        assert result.cookies == {"sid": "ordinary"}
    assert seen == [None, "sid=ordinary"]
    assert "fixture-clearance-value" not in json.dumps(
        [p.read_text() for p in (tmp_path / "jar").iterdir()]
    )


def test_circuit(tmp_path):
    def origin(req):
        return httpx.Response(404 if req.url.path == "/robots.txt" else 503)

    client = make_client(tmp_path, origin, retries=0, failure_limit=1)
    assert client.fetch("https://jobs.test/jobs").status == 503
    assert client.fetch("https://jobs.test/jobs").error == "circuit_open"


def test_logs_and_persistent_cooldown(tmp_path, caplog):
    def origin(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(429, headers={"Retry-After": "120"})

    with caplog.at_level("DEBUG"):
        assert (
            make_client(tmp_path, origin)
            .fetch("https://jobs.test/jobs?q=secret-query")
            .error
            == "rate_limited"
        )
        assert (
            make_client(tmp_path, origin).fetch("https://jobs.test/jobs").error
            == "circuit_open"
        )
    assert "secret-query" not in caplog.text
    assert "request_id" in caplog.text


def test_selection_and_concurrent_fetch(tmp_path):
    def origin(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        assert req.headers["accept"] == "application/json"
        assert client.fetch("https://jobs.test/another").error == "busy"
        return httpx.Response(200, json={"title": "<Job>"})

    client = make_client(tmp_path, origin)
    assert (
        client.fetch("https://jobs.test", {"strategy": "unknown"}).error
        == "invalid_strategy"
    )
    result = client.fetch("https://jobs.test", {"strategy": "job_feed"})
    assert result.strategyUsed == "job_feed"
    assert "&lt;Job&gt;" in result.html


@pytest.mark.parametrize(
    ("status", "headers", "error"),
    [
        (403, {}, "forbidden"),
        (200, {"cf-mitigated": "challenge"}, "cloudflare"),
        (302, {"Location": "https://other.test"}, "http_error"),
    ],
)
def test_robots_terminal_responses(tmp_path, status, headers, error):
    def origin(req):
        assert req.url.path == "/robots.txt"
        return httpx.Response(status, headers=headers)

    assert make_client(tmp_path, origin).fetch("https://jobs.test/jobs").error == error
