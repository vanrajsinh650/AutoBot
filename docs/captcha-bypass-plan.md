# Authorized scraping implementation plan

AutoBot uses Python, pip, pytest, Playwright, and dedicated ATS discovery adapters. Add a standalone CLI so operators can explicitly select an approved origin without changing the agent's existing discovery workflow.

1. Exercise strategy negotiation, transient retries, challenge detection, robots policy, and ordinary session cookies in pytest using an in-process HTTP origin.
2. Build a bounded HTTP client under src/scraping. Offer HTML and job-feed JSON representations through a common interface. Stop on challenges, forbidden responses, redirects, or robots denial. Scope cookies to one origin and explicitly configured ordinary cookie names.
3. Add CLI configuration, a Compose tools profile, operator documentation and verification commands. Leave authorized origins empty by default. Check the implementation offline before staging a local commit.
