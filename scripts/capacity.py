"""Linux-only isolated ATS exercise. No live transport, identity, or credentials."""

import argparse
import asyncio
import json
import math
import os
import random
import resource
import socket
import time
from collections import Counter
from pathlib import Path

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright

SCENARIOS = {
    "success": 150,
    "waiting": 20,
    "challenge": 15,
    "closed": 15,
    "changed": 10,
    "rejected": 10,
    "uncertain": 10,
    "prior": 10,
}
PROVIDERS = ["greenhouse", "lever", "ashby"]
EMAIL = "synthetic@example.invalid"


def plan(seed, mode):
    rng = random.Random(seed)
    sizes = (
        SCENARIOS
        if mode == "full"
        else {
            "goal": {"success": 200},
            "cap": {"success": 16},
            "short": {"success": 5, "rejected": 3, "uncertain": 2},
            "smoke": {"success": 4, **dict.fromkeys(list(SCENARIOS)[1:], 1)},
        }[mode]
    )
    jobs = {}
    for i, kind in enumerate(k for k, n in sizes.items() for _ in range(n)):
        provider = PROVIDERS[i % 3]
        base = [
            "https://job-boards.greenhouse.io/fixture/jobs/" + str(i + 100),
            f"https://jobs.lever.co/fixture/{i + 100:032x}/apply",
            f"https://jobs.ashbyhq.com/fixture/{i + 100:032x}/application",
        ][i % 3]
        jobs[f"c:bench{i}"] = {"kind": kind, "provider": provider, "url": base, "n": i}
    rows = [j["url"] for j in jobs.values()]
    if mode == "full":
        duplicates = [
            next(j["url"] for j in jobs.values() if j["kind"] == kind) for kind in sizes
        ]
        duplicates.extend(
            rng.sample([u for u in rows if u not in duplicates], 60 - len(duplicates))
        )
        rows.extend(
            u.replace("job-boards.", "boards.")
            .removesuffix("/apply")
            .removesuffix("/application")
            for u in duplicates
        )
    rng.shuffle(rows)
    return jobs, rows


def setup(folder):
    if (
        [i for _, i in socket.if_nameindex()] != ["lo"]
        or os.getuid() != 0
        or Path("/proc/self/uid_map").read_text().split()[2:] != ["1"]
    ):
        raise RuntimeError("Start inside a new network namespace with loopback only")
    if not __debug__:
        raise RuntimeError("Assertions required")
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    os.umask(0o077)
    os.environ.update(
        AUTOBOT_DB_PATH=str(folder / "sim.db"),
        AUTOBOT_DATA_DIR=str(folder / "data"),
        AUTOBOT_DISABLE_SCHEDULER="1",
        EMAIL_ENABLED="0",
        AUTOBOT_LIVE_SEND="0",
        AUTOBOT_STRICT_AUTH="1",
        AUTOBOT_REVIEWED_APPLY="1",
        AUTOBOT_HEADFUL="0",
    )
    from src.application import dispatch, worker
    from src.storage.db import init_db

    init_db()
    assert not dispatch.transport_enabled()
    dispatch.transport_enabled = lambda: True
    worker.send_receipt = lambda *_: None


async def seed_jobs(browser, folder, jobs, rows, goal, cap):
    from src.application.dispatch import identity
    from src.application.reviewed import queue_action
    from src.matching.pipeline import store_resume
    from src.storage.db import get_db_connection, save_job_preferences

    page = await browser.new_page()
    await page.set_content(
        f"<h1>Test Candidate</h1><p>{EMAIL}</p><h2>Skills</h2><p>Python SQL FastAPI</p>"
    )
    pdf = folder / "synthetic.pdf"
    await page.pdf(path=pdf)
    await page.close()
    save_job_preferences(1, {"min_fit_threshold": 75, "eligible_countries": ["India"]})
    store_resume(1, pdf, pdf.name, discover=False)
    lookup = {identity(j["url"]): k for k, j in jobs.items()}
    order = [lookup[identity(u)] for u in rows]
    with get_db_connection() as db:
        db.execute(
            "insert into dispatch_policy(user_id,goal,cap,fixture) values(1,?,?,1)",
            (goal, cap),
        )
        db.execute(
            "update candidate_profiles set email=?,full_name='Test Candidate' where user_id=1",
            (EMAIL,),
        )
        db.execute(
            "update search_runs set state='ready',scored=? where user_id=1",
            (len(jobs),),
        )
        for key, j in jobs.items():
            db.execute(
                """insert into canonical_jobs(job_id,title,ats_provider,ats_tenant,description,apply_url,
                application_status,job_status,location,discovered_at,updated_at,last_verified_at)
                values(?, ?,?,'fixture','Python SQL',?,'FORM_VERIFIED',?,'Pune, India',datetime('now'),'r',datetime('now'))""",
                (
                    key[2:],
                    "Python Engineer " + str(j["n"]),
                    j["provider"],
                    j["url"],
                    "CLOSED" if j["kind"] == "closed" else "OPEN",
                ),
            )
            db.execute(
                "insert into job_matches select 1,?,generation,'r',90,'eligible',? from search_runs where user_id=1",
                (key, j["provider"]),
            )
            if j["kind"] == "prior":
                db.execute(
                    """insert into applications(user_id,job_id,job_title,company,location,apply_type,match_score,status,url,applied_at)
                  values(1,?,'Previous','Fixture','India','reviewed',0.9,'applied',?,datetime('now','-7 days'))""",
                    (key, j["url"]),
                )
    excluded = []
    for key in order:
        try:
            queue_action(1, {"action": "inspect", "items": [{"key": key}]})
        except ValueError:
            excluded.append(key)
    return pdf.read_bytes(), excluded


def form(n, kind, changed):
    controls = [
        '<label>City<select required name="city"><option value="">Choose</option><option>Pune</option></select></label>',
        '<label>Current city<input required name="city"></label>',
        '<fieldset><legend>City</legend><label>Pune<input type="radio" required name="city" value="Pune"></label><label>Delhi<input type="radio" name="city" value="Delhi"></label></fieldset>',
    ]
    extra = controls[(n // 3) % len(controls)]
    if kind == "waiting":
        extra += '<label>Qualification<input name="qualification" required></label>'
    if kind == "challenge":
        extra += '<div class="cf-turnstile">Verify you are human</div>'
    if changed:
        extra += '<label>Additional consent<input name="terms" type="checkbox" required></label>'
    return f"""<h2>Local simulator • role {n}</h2><form method="post" enctype="multipart/form-data">
       <label>Email<input required name="email" type="email"></label>
       <label>Resume<input name="cv" type="file" required></label>{extra}
       <button>Submit application</button></form>"""


class Employer:
    def __init__(self, folder, jobs, pdf):
        self.jobs = jobs
        self.folder = folder
        self.pdf = pdf
        self.reads = Counter()
        self.map = {j["url"]: k for k, j in jobs.items()}
        self.requests = []
        self.retry = set()
        self.latency = []
        (folder / "ledger.jsonl").touch()

    async def handle(self, req):
        key = req.match_info["key"]
        j = self.jobs[key]
        n = j["n"]
        kind = j["kind"]
        await asyncio.sleep(0.006 + (n % 5) * 0.003)
        if req.method == "GET":
            if n % 71 == 0 and key not in self.retry:
                self.retry.add(key)
                return web.Response(status=503)
            self.reads[key] += 1
            body = form(n, kind, kind == "changed" and self.reads[key] > 1)
            return web.Response(text=body, content_type="text/html")
        assert req.method == "POST"
        data = await req.post()
        valid = (
            sorted(data.keys()) == ["city", "cv", "email"]
            and data["email"] == EMAIL
            and data["city"] == "Pune"
            and data["cv"].filename == "synthetic.pdf"
            and data["cv"].file.read() == self.pdf
        )
        ref = f"LOCAL{n:05d}"
        outcome = {
            "rejected": "rejected",
            "uncertain": "pending",
            "success": "receipt",
        }.get(kind, "forbidden")
        entry = {
            "key": key,
            "valid": valid,
            "outcome": outcome,
            "id": ref if outcome == "receipt" else None,
        }
        self.requests.append(entry)
        with (self.folder / "ledger.jsonl").open("a") as fp:
            print(json.dumps(entry), file=fp)
        if outcome == "rejected":
            return web.Response(text="Application rejected", content_type="text/html")
        if outcome == "pending":
            return web.Response(
                status=202, text="Processing pending", content_type="text/html"
            )
        if outcome != "receipt" or not valid:
            return web.Response(status=400)
        signal = (
            "Thank you for applying!"
            if j["provider"] == "greenhouse"
            else "Application submitted!"
        )
        return web.Response(
            text=f"<h1>{signal}</h1><p>Confirmation ID: {ref}</p>",
            content_type="text/html",
        )

    async def route(self, route):
        req = route.request
        if req.url not in self.map or req.method not in ("GET", "POST"):
            return await route.abort()
        t = time.monotonic()
        async with self.client.request(
            req.method,
            self.base + self.map[req.url],
            allow_redirects=False,
            data=req.post_data_buffer,
            headers={"Content-Type": req.headers.get("content-type", "text/plain")},
        ) as res:
            await route.fulfill(
                status=res.status, body=await res.read(), content_type="text/html"
            )
        self.latency.append(time.monotonic() - t)


class Routed:
    def __init__(self, browser, employer):
        self.browser = browser
        self.employer = employer

    async def new_context(self, **options):
        ctx = await self.browser.new_context(**options)
        await ctx.route("**/*", self.employer.route)
        await ctx.route_web_socket("**/*", lambda ws: ws.close())
        return ctx


def percentiles(samples):
    if not samples:
        return None
    data = sorted(samples)
    return [round(data[math.ceil(len(data) * p) - 1], 2) for p in (0.5, 0.95)]


def rss_kb(pid):
    try:
        base = Path(f"/proc/{pid}")
        own = (
            int((base / "statm").read_text().split()[1])
            * os.sysconf("SC_PAGE_SIZE")
            // 1024
        )
        children = {
            p for f in (base / "task").glob("*/children") for p in f.read_text().split()
        }
        return own + sum(rss_kb(child) for child in children)
    except (OSError, ValueError, IndexError):
        return 0


async def run(args):
    folder = args.folder.resolve()
    setup(folder)
    from scripts.verify_capacity import verify
    from src.application import reviewed, worker
    from src.storage.db import get_db_connection

    jobs, rows = plan(args.seed, args.mode)
    goal, cap = {
        "full": (200, 170),
        "goal": (150, 200),
        "cap": (150, 7),
        "short": (150, 10),
        "smoke": (150, 20),
    }[args.mode]
    (folder / "truth.json").write_text(
        json.dumps(
            {"jobs": jobs, "rows": rows, "cap": cap, "goal": goal, "mode": args.mode}
        )
    )
    begin = time.monotonic()
    peak = 0

    async def sample():
        nonlocal peak
        while True:
            peak = max(peak, rss_kb(os.getpid()))
            await asyncio.sleep(0.5)

    monitor = asyncio.create_task(sample())
    async with async_playwright() as pw:

        async def launch():
            return await pw.chromium.launch(
                args=["--host-resolver-rules=MAP * ~NOTFOUND"], headless=True
            )

        browser = await launch()
        pdf, excluded = await seed_jobs(browser, folder, jobs, rows, goal, cap)
        employer = Employer(folder, jobs, pdf)
        app = web.Application()
        app.router.add_route("*", "/{key}", employer.handle)
        async with TestServer(app) as server, ClientSession() as client:
            employer.base = str(server.make_url("/"))
            employer.client = client
            wrapped = Routed(browser, employer)

            async def drain(lane):
                count = 0
                while task := reviewed.claim(lane=lane):
                    await worker.process_claim(wrapped, task)
                    count += 1
                    if count % 25 == 0:
                        print(
                            lane,
                            count,
                            len(employer.requests),
                            round(time.monotonic() - begin, 1),
                            flush=True,
                        )

            await asyncio.gather(drain("inspector"), drain("inspector"))
            t = time.monotonic()
            approvals = []
            with get_db_connection() as db:
                inspected = list(
                    db.execute(
                        "select job_key,form from application_queue where state='review' order by id"
                    )
                )
            for key, raw in inspected:
                record = json.loads(raw)
                if len(record["fields"]) != 3:
                    continue
                approvals.append(
                    {
                        "key": key,
                        "confirmed": True,
                        "review": record["review"],
                        "answers": [EMAIL, "synthetic.pdf", "Pune"],
                    }
                )
            for start in range(0, len(approvals), 25):
                reviewed.queue_action(
                    1, {"action": "approve", "items": approvals[start : start + 25]}
                )
            approval_time = time.monotonic() - t
            print(
                "approved",
                len(approvals),
                "after inspection",
                round(t - begin, 1),
                flush=True,
            )
            for _ in range(min(5, len(approvals))):
                task = reviewed.claim(lane="sender")
                if task:
                    await worker.process_claim(wrapped, task)
            await browser.close()
            browser = await launch()
            wrapped = Routed(browser, employer)
            await drain("sender")
            await browser.close()
            assert reviewed.claim(lane="sender") is None
    monitor.cancel()
    with get_db_connection() as db:
        timings = {
            field: percentiles(
                [
                    r[0]
                    for r in db.execute(
                        f"select {field} from application_queue where {field} is not null"
                    )
                ]
            )
            for field in ("inspection_ms", "attempt_ms")
        }
    metrics = {
        "mode": args.mode,
        "seed": args.seed,
        "wall_s": round(time.monotonic() - begin, 2),
        "cpu_s": round(
            sum(
                sum(resource.getrusage(w)[:2])
                for w in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)
            ),
            2,
        ),
        "sampled_tree_rss_mib": round(peak / 1024, 1),
        "approval_s": round(approval_time, 3),
        "human_minutes": None,
        "safe_retries": len(employer.retry),
        "network_ms": percentiles([v * 1000 for v in employer.latency]),
        "input": len(rows),
        "excluded_or_duplicate": len(excluded),
        **timings,
    }
    if args.mode == "full":
        assert len(excluded) == 85, len(excluded)
    metrics.update(verify(folder))
    print(json.dumps(metrics), flush=True)
    (folder / "result.json").write_text(json.dumps(metrics, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    parser.add_argument("--seed", type=int, default=71)
    parser.add_argument(
        "--mode", choices=("full", "goal", "cap", "short", "smoke"), default="full"
    )
    asyncio.run(run(parser.parse_args()))
