"""Read-only verification independent of the worker and dashboard."""

import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path


def verify(folder):
    info = json.loads((folder / "truth.json").read_text())
    jobs = info["jobs"]
    posted = [
        json.loads(line) for line in (folder / "ledger.jsonl").read_text().splitlines()
    ]
    ids = [r["key"] for r in posted]
    assert len(set(ids)) == len(ids) and all(r["valid"] for r in posted)
    db = sqlite3.connect(f"file:{folder}/sim.db?mode=ro", uri=True)
    states = {
        k: s for k, s in db.execute("select job_key,state from application_queue")
    }
    verified = {
        k: proof
        for k, proof in db.execute(
            "select job_key,receipt from application_queue where state='submitted'"
        )
    }
    assert set(ids) == {
        r[0] for r in db.execute("select job_key from dispatch_attempts")
    }
    assert set(verified) == {
        r[0]
        for r in db.execute("select job_id from applications where status='submitted'")
    }
    assert set(verified) == {r["key"] for r in posted if r["outcome"] == "receipt"}
    assert all(
        r["id"] in verified[r["key"]] for r in posted if r["outcome"] == "receipt"
    )
    if info["mode"] == "full":
        assert len(info["rows"]) == 300 and len(jobs) == 240

        def canonical(link):
            return (
                link.replace("://boards.", "://job-boards.")
                .removesuffix("/apply")
                .removesuffix("/application")
            )

        counts = Counter(canonical(u) for u in info["rows"])
        assert Counter(counts.values()) == {1: 180, 2: 60}
        assert {canonical(j["url"]) for j in jobs.values()} == set(counts)
        assert {
            j["kind"] for j in jobs.values() if counts[canonical(j["url"])] == 2
        } == {j["kind"] for j in jobs.values()}
        assert Counter(j["kind"] for j in jobs.values()) == {
            "success": 150,
            "waiting": 20,
            "challenge": 15,
            "closed": 15,
            "changed": 10,
            "rejected": 10,
            "uncertain": 10,
            "prior": 10,
        }
    if info["mode"] in ("goal", "cap"):
        assert len(ids) == len(verified) == min(info["cap"], info["goal"])
        assert all(s in ("submitted", "approved") for s in states.values())
    else:
        expected = {
            "success": "submitted",
            "waiting": "review",
            "challenge": "manual",
            "changed": "manual",
            "rejected": "rejected",
            "uncertain": "uncertain",
            "closed": None,
            "prior": None,
        }
        differences = [
            (k, j["kind"], states.get(k))
            for k, j in jobs.items()
            if expected[j["kind"]] != states.get(k)
        ]
        assert not differences, differences[:12]
        assert set(ids) == {
            k
            for k, j in jobs.items()
            if j["kind"] in ("success", "uncertain", "rejected")
        }
    return {
        "submitted_requests": len(ids),
        "verified": len(verified),
        "goal_shortfall": max(0, info["goal"] - len(verified)),
        "duplicates": 0,
        "states": dict(Counter(states.values())),
    }


if __name__ == "__main__":
    print(verify(Path(sys.argv[1])))
