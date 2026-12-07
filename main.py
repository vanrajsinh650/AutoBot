"""
AutoBot v2 — Entry Point
Run: python main.py [--ingest-only] [--dry-run]
"""
import asyncio
import argparse
import os
import sys
from pathlib import Path

from src.utils.config import get_config, get_env
from src.utils.logger import logger, console
from rich.panel import Panel


def parse_args():
    parser = argparse.ArgumentParser(description="AutoBot — LinkedIn Job Agent")
    parser.add_argument(
        "--ingest-only",
        action="store_true",
        help="Only ingest profile into vector DB, don't apply to jobs",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Search and rank jobs but don't actually apply",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Force re-ingestion of profile even if already indexed in Qdrant",
    )
    parser.add_argument(
        "--ui",
        action="store_true",
        help="Launch the interactive web Mission Control dashboard",
    )
    parser.add_argument(
        "--frontend-only",
        "--frontend",
        dest="frontend_only",
        action="store_true",
        help="Run lightweight dynamic frontend UI without background schedulers or heavy scrapers",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="Port for the Mission Control dashboard (default: 8000)",
    )
    parser.add_argument(
        "--host",
        type=str,
        default="127.0.0.1",
        help="Host for the Mission Control dashboard (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--search",
        type=str,
        default="",
        help="Search a single keyword directly inside Google Chrome on Google (e.g. 'Python Developer')",
    )
    parser.add_argument(
        "--search-live",
        action="store_true",
        help="Open real Google Chrome directly and search for jobs with keywords and filters",
    )
    parser.add_argument(
        "--keyword",
        type=str,
        default="",
        help="Specific keyword to search in Chrome (e.g. 'Python Developer')",
    )
    parser.add_argument(
        "--location",
        type=str,
        default="",
        help="Target location for the search (e.g. 'India', 'Remote')",
    )
    parser.add_argument(
        "--target",
        type=str,
        default="google",
        choices=["google", "linkedin"],
        help="Where to search: 'google' (default, direct inside Chrome) or 'linkedin'",
    )
    parser.add_argument(
        "--staging",
        action="store_true",
        help="Enable the local Postgres staging backend (opt-in; requires AUTOBOT_PG_* env vars)",
    )
    parser.add_argument(
        "--staging-migrate",
        action="store_true",
        help="With --staging: apply staging schema migrations and exit (no server)",
    )
    parser.add_argument(
        "--staging-worker",
        action="store_true",
        help="With --staging: run the durable draft queue worker (review-only, offline)",
    )
    return parser.parse_args()


async def main(args=None):
    if args is None:
        args = parse_args()

    cfg = get_config()
    env = get_env()

    console.print(Panel.fit(
        "[bold cyan]🤖 AutoBot v2[/bold cyan]\n"
        "[dim]LangGraph · LangChain · Qdrant · Playwright[/dim]",
        border_style="cyan",
    ))

    # ── Live Search Shortcut: Direct Google Chrome Keyword Search ──
    search_keyword = getattr(args, "search", "").strip() or getattr(args, "keyword", "").strip()
    if getattr(args, "search_live", False) or search_keyword:
        target = getattr(args, "target", "roles").lower()
        loc = getattr(args, "location", "").strip() or None
        from src.matching.keyword_expansion import resolve_search_keywords
        resolved_kws, kw_origin = resolve_search_keywords(user_provided=search_keyword or None, user_id=1)
        kw = resolved_kws[0] if resolved_kws else "Python Developer"
        logger.info(f"[agent]🔍 Search keyword resolved ({kw_origin}): '{kw}'[/agent]")

        if target == "linkedin":
            logger.info("[agent]🌐 Starting direct LinkedIn search in Google Chrome...[/agent]")
            from src.browser.live_search import run_direct_chrome_search
            jobs = await run_direct_chrome_search(keywords=[kw], location=loc, headless=False, keep_open=True)
            console.print(f"[bold green]✅ Discovered {len(jobs)} jobs on LinkedIn via Google Chrome![/bold green]")
        elif target == "google_only":
            logger.info(f"[agent]🌐 Starting direct Google-only search in Google Chrome...[/agent]")
            from src.browser.live_search import run_direct_google_keyword_search
            results = await run_direct_google_keyword_search(keyword=kw, location=loc, headless=False, keep_open=True)
            console.print(f"[bold green]✅ Found {len(results)} results directly inside Google Chrome![/bold green]")
        else:
            # Default: Search on Google -> Navigate to LinkedIn job roles -> Open top role in Chrome!
            logger.info(f"[agent]🌐 Running keyword search -> LinkedIn job roles -> opening job role in Chrome...[/agent]")
            from src.browser.live_search import run_google_to_linkedin_job_search
            roles = await run_google_to_linkedin_job_search(
                keyword=kw,
                location=loc,
                open_first_role=True,
                headless=False,
                keep_open=True,
            )
            console.print(f"[bold green]✅ Discovered {len(roles)} job roles and opened top role in Google Chrome![/bold green]")
        return

    # ── Step 1: Validate inputs ───────────────────────────────────
    resume = Path(cfg.profile.resume_path)
    if not resume.exists():
        console.print(
            f"\n[bold red]❌ Resume not found: [yellow]{resume}[/yellow][/bold red]\n"
            f"[bold]Place your PDF at:[/bold] [cyan]{resume}[/cyan]\n"
        )
        sys.exit(1)

    # ── Step 2: Ingest profile into Qdrant ───────────────────────
    logger.info("[agent]📥 Step 1 — Ingesting profile...[/agent]")
    from src.ingestion.pipeline import ingest_profile
    await ingest_profile(cfg, env, force=args.force)

    if args.ingest_only:
        logger.info("[success]✅ Ingestion complete. Exiting (--ingest-only).[/success]")
        return

    # ── Step 3: Run the LangGraph agent ──────────────────────────
    logger.info("[agent]🤖 Step 2 — Starting job agent...[/agent]")
    from src.agent.graph import run_agent
    await run_agent(cfg, env, dry_run=args.dry_run)


def _configure_staging() -> None:
    """
    Activate the Postgres staging backend from environment variables.

    Sets AUTOBOT_STORAGE_BACKEND=postgres and strict auth (server-derived user
    context), then validates that the driver and database are reachable so we
    fail fast with a clear message instead of erroring on first request.
    """
    os.environ["AUTOBOT_STORAGE_BACKEND"] = "postgres"
    os.environ.setdefault("AUTOBOT_STRICT_AUTH", "1")

    from src.storage.staging import get_pg_connection, get_pg_dsn, staging_enabled

    if not staging_enabled():
        console.print(
            "[bold red]Staging backend not enabled.[/bold red] "
            "Set AUTOBOT_STORAGE_BACKEND=postgres (or use --staging)."
        )
        sys.exit(1)

    try:
        conn = get_pg_connection()
        conn.close()
    except RuntimeError as exc:
        # Driver missing (psycopg not installed)
        console.print(f"[bold red]{exc}[/bold red]")
        sys.exit(1)
    except Exception as exc:
        console.print(
            f"[bold red]Cannot reach the staging Postgres database:[/bold red] {exc}\n"
            f"DSN target: {get_pg_dsn().split('@')[-1]}\n"
            "Start it with: [cyan]docker compose --profile staging up -d[/cyan]"
        )
        sys.exit(1)

    console.print("[green]✓ Staging backend active (Postgres, strict auth).[/green]")


def _run_staging_migrations() -> None:
    """Apply versioned staging migrations against the active backend and exit."""
    from src.storage.staging import get_pg_connection, init_staging_schema

    conn = get_pg_connection()
    try:
        init_staging_schema(conn)
        console.print("[green]✓ Staging schema migrations applied.[/green]")
    finally:
        conn.close()


def _run_staging_worker() -> None:
    """Run the durable draft queue worker against the staging backend."""
    from src.storage.staging import get_pg_connection
    from src.storage.draft_queue import run_draft_worker
    from src.application.staging_drafts import synthetic_draft_handler

    worker_id = f"staging-worker-{os.getpid()}"
    console.print(
        f"[cyan]Draft worker {worker_id} started (review-only, offline). "
        "Ctrl+C to stop.[/cyan]"
    )
    try:
        stats = run_draft_worker(
            conn_factory=get_pg_connection,
            worker_id=worker_id,
            handler=synthetic_draft_handler,
            poll_seconds=1.0,
            lease_seconds=60,
        )
    except KeyboardInterrupt:
        console.print("\n[yellow]Worker stopped.[/yellow]")
        return
    console.print(
        f"[green]Worker finished:[/green] processed={stats['processed']} "
        f"failed={stats['failed']} idle_cycles={stats['idle_cycles']}"
    )


if __name__ == "__main__":
    args = parse_args()
    if getattr(args, "staging", False):
        _configure_staging()
        if getattr(args, "staging_migrate", False):
            _run_staging_migrations()
        elif getattr(args, "staging_worker", False):
            _run_staging_worker()
        else:
            # Staging is a web workflow: force the dashboard entry point.
            from src.web.server import start_server
            try:
                start_server(host=args.host, port=args.port)
            except KeyboardInterrupt:
                console.print("\n[yellow]⚡ Server stopped by user.[/yellow]")
    elif args.ui or getattr(args, "frontend_only", False):
        if getattr(args, "frontend_only", False):
            os.environ["AUTOBOT_DISABLE_SCHEDULER"] = "1"
            os.environ["AUTOBOT_FRONTEND_ONLY"] = "1"
        from src.web.server import start_server
        try:
            start_server(host=args.host, port=args.port)
        except KeyboardInterrupt:
            console.print("\n[yellow]⚡ Server stopped by user.[/yellow]")
    else:
        try:
            asyncio.run(main(args))
        except KeyboardInterrupt:
            console.print("\n[yellow]⚡ Stopped by user.[/yellow]")
