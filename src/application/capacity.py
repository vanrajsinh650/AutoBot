"""Aggregate the same reviewed history shown in the tracker, not page counts."""

import math
import time
from collections import Counter

from src.application.dispatch import reason, window


def distribution(values):
    values = sorted(x for x in values if x is not None)
    return (
        [values[math.ceil(n * len(values)) - 1] for n in (0.5, 0.95)]
        if values
        else None
    )


def interval(positive, sample):
    if not sample or positive > sample:
        return None
    z = 1.96
    rate = positive / sample
    center = rate + z * z / (2 * sample)
    spread = z * math.sqrt(rate * (1 - rate) / sample + z * z / (4 * sample**2))
    return [
        max(0, (center - spread) / (1 + z * z / sample)),
        min(1, (center + spread) / (1 + z * z / sample)),
    ]


def forecast(
    goal, verified, cap, used, inspected, sent, completed, seconds, unresolved
):
    remaining = max(0, goal - verified)
    slots = max(0, cap - used)

    def need(sample):
        if not remaining:
            return 0
        if not completed or not sample or completed > sample:
            return None
        return math.ceil(remaining * sample / completed)

    sends = need(sent)
    # Conservative raw yield: no assumption that unresolved sends will convert.
    return {
        "interval": interval(completed, sent),
        "remaining": remaining,
        "slots": slots,
        "needed_sends": sends,
        "needed_inspections": need(inspected),
        "seconds_per_send": round(seconds / sends, 2) if sends else None,
        "cap_gap": max(0, sends - slots) if sends is not None else None,
        "unresolved": unresolved,
        "inspected": inspected,
        "sent": sent,
        "confirmed": completed,
        "inspection_yield": completed / inspected if inspected else None,
        "send_yield": completed / sent if sent else None,
    }


def report(db, uid, conf, used, verified, groups, forms=None):
    start, end = window(conf["zone"])
    rows = db.execute(
        """select q.provider,q.state,q.reason,q.detail,q.sent_at,q.inspection_ms,q.attempt_ms,
        q.review_ms,q.updated,q.receipt,q.form!='' as inspected from application_queue q where user_id=?""",
        (uid,),
    ).fetchall()
    states = Counter(r["state"] for r in rows)
    providers = Counter(
        (r["provider"] or "legacy", r["reason"] or reason(r["state"], r["detail"]))
        for r in rows
    )
    waiting = {role["id"] for g in groups if not g["value"] for role in g["roles"]}
    if forms is not None:
        waiting = {
            key
            for key, form in forms.items()
            if any(
                f.get("required") and not str(f.get("value") or "").strip()
                for f in form["fields"]
            )
        }
    blockers = Counter(
        r["reason"] or reason(r["state"], r["detail"])
        for r in rows
        if r["state"] in ("manual", "uncertain", "rejected")
    )
    cohort = [
        r
        for r in rows
        if r["state"] in ("submitted", "rejected", "uncertain", "manual")
        and start <= (r["sent_at"] or r["updated"]) < end
        and (r["inspection_ms"] is not None or r["sent_at"])
    ]
    sent = [r for r in cohort if r["sent_at"]]
    done = sum(r["state"] == "submitted" and bool(r["receipt"]) for r in sent)
    attempts = [r["attempt_ms"] for r in sent if r["attempt_ms"] is not None]
    seconds = max(0, end - time.time())
    plan = forecast(
        conf["goal"],
        verified,
        conf["cap"],
        used,
        len(cohort),
        len(sent),
        done,
        seconds,
        states["uncertain"],
    )
    cooldown = db.execute(
        """select coalesce(max(until_ts-unixepoch()),0) from origin_cooldown c
        where until_ts>unixepoch() and exists(select 1 from application_queue q where q.user_id=?
            and instr(lower(q.target),'https://'||c.origin||'/')=1)""",
        (uid,),
    ).fetchone()[0]
    times = {
        k: distribution(r[k] for r in rows)
        for k in ("inspection_ms", "attempt_ms", "review_ms")
    }
    app_modes = Counter()
    for r_app in db.execute(
        """SELECT coalesce(apply_type,'reviewed') AS mode, count(*) AS cnt
           FROM applications
           WHERE user_id=? AND status IN ('submitted','interview','offer','rejected')
             AND coalesce(notes,'') != ''
           GROUP BY mode""",
        (uid,),
    ).fetchall():
        app_modes[r_app["mode"]] = int(r_app["cnt"])
    auto_confirmed = db.execute(
        """SELECT count(*) FROM application_queue q
           WHERE q.user_id=? AND q.state='submitted' AND coalesce(q.receipt,'')!=''
             AND json_valid(q.form) AND json_extract(q.form,'$.automatic') IS NOT NULL
             AND coalesce(q.detail,'') NOT LIKE 'Browser-assisted%'
             AND NOT EXISTS (
                 SELECT 1 FROM applications a
                 WHERE a.user_id=q.user_id AND a.job_id=q.job_key
                   AND coalesce(a.apply_type,'')='assisted'
             )""",
        (uid,),
    ).fetchone()[0]
    auto_submitted = max(app_modes.get("automatic", 0), int(auto_confirmed or 0))
    assisted_submitted = app_modes.get("assisted", 0)
    verification_required = (
        states.get("waiting_email", 0)
        + states.get("waiting_email_code", 0)
        + sum(
            cnt
            for rsn, cnt in blockers.items()
            if rsn in ("captcha", "email_verification", "login", "login_or_challenge")
        )
    )
    employer_blocked_cnt = sum(
        cnt for rsn, cnt in blockers.items() if rsn in ("employer_blocked", "rate_limited")
    )
    unsupported_cnt = sum(
        cnt
        for rsn, cnt in blockers.items()
        if rsn in ("unsupported_form", "unsupported_widget", "missing_control", "policy_restriction", "unsupported_url")
    )
    validation_cnt = blockers.get("validation_error", 0)
    return {
        "cooldown_s": cooldown,
        "states": dict(states),
        "breakdown": {
            "automatically_submitted": auto_submitted,
            "assisted_submitted": assisted_submitted,
            "confirmed": int(verified),
            "verification_required": int(verification_required),
            "missing_candidate_info": len(waiting),
            "employer_blocked": int(employer_blocked_cnt),
            "unsupported_form": int(unsupported_cnt),
            "validation_error": int(validation_cnt),
            "uncertain": int(states.get("uncertain", 0)),
        },
        "inspected": sum(bool(r["inspected"] or r["inspection_ms"]) for r in rows),
        "waiting": len(waiting),
        "awaiting_approval": max(0, states["review"] - len(waiting)),
        "mean_attempt_ms": round(sum(attempts) / len(attempts)) if attempts else None,
        "duplicate_holds": blockers["duplicate"],
        "closed": blockers["closed"],
        "providers": [[p, r, n] for (p, r), n in providers.most_common()],
        "blockers": blockers.most_common(8),
        "plan": plan,
        "timings": times,
        "review_wait_min": round(sum(r["review_ms"] or 0 for r in rows) / 60000, 1),
        "seconds_left": int(seconds),
        "window": [start, end],
        "throughput_ceiling": int(seconds * 1000 / times["attempt_ms"][0])
        if times["attempt_ms"] and times["attempt_ms"][0]
        else None,
    }


def supply(uid):
    """Large catalog counts are requested on demand, never on the 4s poll."""
    from src.storage.db import get_db_connection

    with get_db_connection() as db:
        db.execute("begin")
        return _supply(db, uid)


def _supply(db, uid):
    stats = db.execute(
        """select count(*),count(*) filter(where m.eligibility='eligible' and m.score>=coalesce(p.min_fit_threshold,0) and c.job_status='OPEN' and c.updated_at=m.revision and (coalesce(c.expires_at,'')='' or julianday(c.expires_at)>julianday('now'))),
        count(*) filter(where m.eligibility='eligible' and m.score>=coalesce(p.min_fit_threshold,0) and c.job_status='OPEN' and c.updated_at=m.revision and (coalesce(c.expires_at,'')='' or julianday(c.expires_at)>julianday('now')) and c.application_status='FORM_VERIFIED')
        from job_matches m join search_runs s on s.user_id=m.user_id and s.generation=m.generation
        left join job_preferences p on p.user_id=m.user_id left join canonical_jobs c on c.job_id=substr(m.job_key,3)
        where m.user_id=? and m.job_key like 'c:%'""",
        (uid,),
    ).fetchone()
    sources = db.execute("""select count(distinct case when success then provider||':'||tenant end),
        sum(requests),round(avg(fetch_ms)),round(avg(process_ms)) from board_observations
        where ts>=unixepoch()-3600""").fetchone()
    fresh_count = None
    if sources[1]:
        fresh_count = db.execute(
            """select count(distinct c.job_id) from job_matches m join search_runs s
            on s.user_id=m.user_id and s.generation=m.generation
            join canonical_jobs c on m.job_key='c:'||c.job_id and m.revision=c.updated_at
            left join job_preferences p on p.user_id=m.user_id
            where m.user_id=? and m.eligibility='eligible' and m.score>=coalesce(p.min_fit_threshold,0)
            and c.job_status='OPEN' and c.application_status='FORM_VERIFIED'
            and unixepoch(c.first_seen_at)>=unixepoch()-3600 and unixepoch(c.first_seen_at)<=unixepoch()
            and exists(select 1 from board_observations o where o.provider=c.ats_provider
                and o.tenant=c.ats_tenant and o.success and o.ts>=unixepoch()-3600)""",
            (uid,),
        ).fetchone()[0]
    coverage = {
        "boards": sources[0],
        "requests": sources[1],
        "fetch_ms": sources[2],
        "process_ms": sources[3],
        "eligible_per_100": round(100 * fresh_count / sources[1], 2)
        if sources[1]
        else None,
    }
    return {
        "coverage": coverage,
        "discovered": stats[0],
        "eligible": stats[1],
        "forms": stats[2],
    }
