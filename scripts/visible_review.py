"""Attended local dashboard exercise. Requires the same network namespace as capacity.py."""

import asyncio
import json
import logging
import sys
import time
from pathlib import Path

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright

from scripts.capacity import Employer, Routed, plan, seed_jobs, setup


def replay_form(n):
    """Fictional controls for the observed blocker classes. No copied applications."""
    city = '<label>Location (City)*<input id="candidate-location" required role="combobox"></label>'
    school = '<label>School<input role="combobox" required name="school" aria-autocomplete="list" aria-controls="schools"></label><div id="schools" role="listbox">Type to search</div>'
    if n == 9:
        return "<main>Client-rendered shell</main>"
    extra = {
        2: '<label>Proficiency<input required name="rating"></label><label>I acknowledge the privacy policy<input type="checkbox" name="policy" required></label>',
        3: city
        + '<label>Graduation year<input name="year" required></label><label>Last bonus<input required name="bonus"></label>',
        4: school,
        5: '<input disabled name="unknown">',
        6: school,
        10: '<input type="password">',
        11: '<input type="hidden" name="private" value="unknown">',
        12: '<label>Options<select name="list"><option>A</option><option>A</option></select></label>',
        15: city + '<label>Authorization<input required name="permit"></label>',
        16: city + '<label>CGPA<input required name="grade"></label>',
        17: city,
        18: school,
    }.get(n, "")
    action = 'action="https://other.invalid/"' if n in (1, 8, 14) else ""
    if n == 13:
        action = 'onsubmit="event.preventDefault()"'
    return f"""<h1>Synthetic A{n:02}</h1><form method="post" enctype="multipart/form-data" {action}>
      <label>Email<input name="email" type="email" required></label>
      <label>Resume<input name="cv" type="file" required></label>{extra}
      <button>Submit application</button></form>"""


async def run(folder, replay=False):
    folder = folder.resolve()
    setup(folder)
    from src.application import reviewed, worker
    from src.storage.auth import create_session
    from src.storage.db import get_db_connection
    from src.web.server import create_app

    for name in ("AutoBot", "aiohttp.access"):
        logging.getLogger(name).disabled = True
    jobs, _ = plan(51, "cap")
    for i, tag in enumerate(
        [
            "success",
            "success",
            "success",
            "changed",
            "challenge",
            "uncertain",
            "rejected",
            "success",
            "success",
            "success",
            "success",
            "success",
            "success",
            "success",
            "success",
            "success",
        ]
    ):
        jobs[f"c:bench{i}"]["kind"] = tag
    if replay:
        library, _ = plan(51, "goal")
        jobs = {
            f"c:A{i:02}": dict(
                library[
                    f"c:bench{3 * i + (2 if i == 9 else 1 if i in (10, 11) else 0)}"
                ],
                n=i,
            )
            for i in range(1, 19)
        }
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=False,
            args=[
                "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
                "--window-size=1280,900",
            ],
        )
        pdf = await seed_jobs(
            browser, folder, jobs, [j["url"] for j in jobs.values()], 150, 24
        )
        with get_db_connection() as db:
            if replay:
                db.execute("update canonical_jobs set title='Synthetic '||job_id")
                db.execute("""update application_queue set state='uncertain',reason='uncertain',
                    detail='Historical simulation. Check the employer portal.' where job_key='c:A07'""")
                # An alternate, legacy-host alias that must never enter the worker.
                url = jobs["c:A07"]["url"].replace("job-boards.", "boards.")
                db.execute(
                    """insert into canonical_jobs(job_id,title,ats_provider,ats_tenant,description,apply_url,
                    application_status,job_status,location,discovered_at,updated_at)
                    values('alias','Alias','greenhouse','fixture','Python SQL',?,'FORM_VERIFIED','OPEN','India','r','r')""",
                    (url,),
                )
                db.execute(
                    "insert into job_matches select 1,'c:alias',generation,'r',90,'eligible','greenhouse' from search_runs where user_id=1"
                )
            db.executemany(
                """insert into application_queue(user_id,job_key,generation,version,target,state,detail,answers,updated)
             values(1,?,'archive',1,?,'manual','Pagination fixture','{}',0)""",
                [
                    (f"archive{i}", f"https://jobs.lever.co/fixture/{1000 + i:032x}")
                    for i in range(105)
                ],
            )
            db.execute("""insert into users(id,email,password_hash,created_at,updated_at)
                values(2,'second@example.invalid','!',datetime('now'),datetime('now'))""")
            email = db.execute("select email from users where id=1").fetchone()[0]

        class Demo(Employer):
            async def handle(self, req):
                if replay and req.method == "GET":
                    n = self.jobs[req.match_info["key"]]["n"]
                    assert n != 7
                    self.reads[req.match_info["key"]] += 1
                    return web.Response(text=replay_form(n), content_type="text/html")
                response = await super().handle(req)
                if req.method == "POST" and self.jobs[req.match_info["key"]]["n"] == 15:
                    await asyncio.sleep(0.65)
                if req.method != "GET" or response.status != 200:
                    return response
                n = self.jobs[req.match_info["key"]]["n"]
                more = {
                    7: '<input type="hidden" name="unapproved" value="extra">',
                    8: '<label>I acknowledge the privacy policy<input name="terms" type="checkbox" required></label>',
                    9: '<script>document.querySelector("form").action="https://example.invalid/write"</script>',
                    10: '<script>document.querySelector("[name=city]").oninput=()=>{if(!document.querySelector("#new"))document.querySelector("button").insertAdjacentHTML("beforebegin",\'<label>New question<input id="new" required name="new"></label>\')}</script>',
                    11: '<script>document.querySelector("form").onsubmit=()=>{const d=new DataTransfer();d.items.add(new File(["other"],"synthetic.pdf"));document.querySelector("[type=file]").files=d.files}</script>',
                    12: '<label>Current location<input required name="residence"></label>',
                    13: '<label>Current location<input required name="residence"></label>',
                    14: '<input type="password">',
                }
                response.text = response.text.replace(
                    "<button>", more.get(n, "") + "<button>"
                )
                return response

        mock = Demo(folder, jobs, pdf[0])
        mock.retry.add("c:bench0")
        app = web.Application()
        app.router.add_route("*", "/{key}", mock.handle)
        async with (
            TestServer(app) as ats,
            TestServer(create_app()) as dashboard,
            ClientSession() as client,
        ):
            mock.base = str(ats.make_url("/"))
            mock.client = client
            wrapped = Routed(browser, mock)
            root = str(dashboard.make_url("/"))
            page = await browser.new_page(viewport={"width": 1210, "height": 820})
            page.set_default_timeout(3500)
            await page.context.add_cookies(
                [{"name": "auth_token", "value": create_session(1, email), "url": root}]
            )

            async def local(route):
                if route.request.url.startswith(root):
                    return await route.continue_()
                await route.abort()

            await page.route("**/*", local)
            page.on("pageerror", lambda e: print("UI error", str(e)[:120]))
            await page.goto(root)
            print(
                "Ready. Commands: status, inspect, send, click CSS, fill CSS | value, check CSS, select CSS | value, show CSS, shot NAME, reload, ledger, switch 1|2, alias, exit."
            )
            started = time.monotonic()
            while True:
                cmd = await asyncio.to_thread(sys.stdin.readline)
                if not cmd or cmd.strip() == "exit":
                    break
                action, _, arg = cmd.strip().partition(" ")
                css, _, value = arg.partition(" | ")
                try:
                    if action in ("send", "inspect"):
                        lane = "sender" if action == "send" else "inspector"
                        while row := reviewed.claim(lane=lane):
                            await worker.process_claim(wrapped, row)
                        await page.bring_to_front()
                    elif action == "status":
                        with get_db_connection() as db:
                            print(
                                [
                                    tuple(r)
                                    for r in db.execute(
                                        "select job_key,state,reason from application_queue where job_key like 'c:%'"
                                    )
                                ]
                            )
                    elif action == "ledger":
                        with get_db_connection() as db:
                            print(
                                "Tracker",
                                [
                                    r[0]
                                    for r in db.execute(
                                        "select job_id from applications where status='submitted'"
                                    )
                                ],
                            )
                        print("Employer", json.dumps(mock.requests))
                    elif action == "switch" and arg in ("1", "2"):
                        token = create_session(
                            int(arg), email if arg == "1" else "second@example.invalid"
                        )
                        await page.context.clear_cookies()
                        await page.context.add_cookies(
                            [{"name": "auth_token", "value": token, "url": root}]
                        )
                        await page.reload()
                    elif action in ("alias", "repeat"):
                        reviewed.queue_action(
                            1,
                            {
                                "action": "inspect",
                                "items": [
                                    {
                                        "key": (
                                            "c:alias" if action == "alias" else "c:A07"
                                        )
                                        if replay
                                        else "c:bench5"
                                    }
                                ],
                            },
                        )
                    elif action == "reload":
                        await page.reload()
                    elif action == "shot" and arg.isalnum():
                        await page.screenshot(path=folder / (arg + ".png"))
                    elif action == "show":
                        print((await page.locator(css).inner_text())[:950])
                    elif action == "click":
                        await page.locator(css).click()
                    elif action == "check":
                        await page.locator(css).check()
                    elif action == "fill":
                        await page.locator(css).fill(value)
                    elif action == "select":
                        await page.locator(css).select_option(label=value)
                    print("ok", action, round(time.monotonic() - started, 1))
                except Exception as e:  # noqa: BLE001 - keep operator session open
                    print("failed", str(e)[:190])
            await browser.close()


if __name__ == "__main__":
    asyncio.run(run(Path(sys.argv[1]), "--replay" in sys.argv))
