"""Queue specific employer URLs for the local automatic application worker."""

import argparse

from dotenv import load_dotenv

from src.application import dispatch, reviewed
from src.storage.db import get_db_connection


def queue_url(uid, url, *, preview=False):
    with get_db_connection() as db:
        matches = db.execute(
            """SELECT m.job_key, q.state, q.reason, j.ats_provider, j.ats_tenant,
                      j.ats_job_id, j.title
               FROM canonical_jobs j JOIN job_matches m ON m.job_key='c:' || j.job_id
               LEFT JOIN application_queue q ON q.user_id=m.user_id AND q.job_key=m.job_key
               WHERE m.user_id=? AND j.apply_url=?
               ORDER BY (q.state IS NOT NULL) DESC, j.updated_at DESC, j.job_id""",
            (uid, url),
        ).fetchall()
    if not matches:
        return "No matching role in this candidate's catalog."
    identities = {
        (r["ats_provider"], r["ats_tenant"], r["ats_job_id"], r["title"]) for r in matches
    }
    if len(matches) > 1 and (len(identities) != 1 or not matches[0]["ats_job_id"]):
        return "Multiple catalog entries match this URL. Select the role in AutoBot."
    row = matches[0]
    if row["state"]:
        return f"Already tracked: {row['state']} ({row['reason'] or 'pending'})."
    item = {"key": row["job_key"]}
    try:
        plan, = reviewed.queue_action(uid, {"action": "preview", "items": [item]})
        if preview:
            return "Ready to queue."
        item.update(confirmed=True, revision=plan["revision"])
        reviewed.queue_action(uid, {"action": "automatic", "items": [item]})
    except ValueError as exc:
        return f"Skipped: {exc}"
    return "Queued for automatic processing."


def main():
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user-id", type=int, required=True, help="Local candidate account ID")
    parser.add_argument("--preview", action="store_true", help="Check URLs without queueing them")
    parser.add_argument("urls", nargs="+", help="Exact employer application URLs from the catalog")
    args = parser.parse_args()
    with get_db_connection() as db:
        paused = dispatch.policy(db, args.user_id)["paused"]
    if paused:
        print("Worker is paused. Queued applications will wait for it to resume.")
    for url in dict.fromkeys(args.urls):
        print(f"{url}  {queue_url(args.user_id, url, preview=args.preview)}", flush=True)


if __name__ == "__main__":
    main()
