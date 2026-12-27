#!/bin/bash
# ════════════════════════════════════════════════════════════════
#  AutoBot v2 — One-time Setup Script
#  Run this ONCE from the AutoBot folder:  bash setup.sh
# ════════════════════════════════════════════════════════════════
set -e

echo ""
echo "╔══════════════════════════════════════╗"
echo "║   🤖 AutoBot v2 — Setup              ║"
echo "╚══════════════════════════════════════╝"
echo ""

# ── Check prerequisites ──────────────────────────────────────────
command -v python3  >/dev/null || { echo "❌ python3 not found. Install Python 3.11+"; exit 1; }

PYTHON_VER=$(python3 -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')")
echo "✓ Python $PYTHON_VER"

# ── Virtual environment ──────────────────────────────────────────
echo ""
echo "📦 Creating virtual environment..."
python3 -m venv .venv
source .venv/bin/activate

# ── Install Python dependencies ──────────────────────────────────
echo "📥 Installing dependencies (this takes ~2 mins)..."
pip install --upgrade pip -q
pip install -r requirements.txt -q
echo "✓ Python packages installed"

# ── Playwright browsers ──────────────────────────────────────────
echo ""
echo "🌐 Installing Playwright Chromium browser..."
playwright install chromium
echo "✓ Playwright ready"

# ── Qdrant via Docker (optional) ─────────────────────────────────
echo ""
if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
    echo "🗄  Starting Qdrant vector database (Docker)..."
    docker compose up -d qdrant
    echo "✓ Qdrant running at http://localhost:6333"
else
    echo "ℹ  Docker daemon not detected — skipping Qdrant."
    echo "   AutoBot will use local SQLite + local embeddings by default."
fi

# ── .env setup ──────────────────────────────────────────────────
if [ ! -f ".env" ]; then
    (umask 077 && cp .env.example .env)
    echo ""
    echo "📝 Created .env file — edit it now!"
fi

if [ -f .env ] && [ ! -L .env ] && [ -O .env ]; then
    chmod 600 .env
fi
if ! command -v antiword >/dev/null 2>&1; then
    echo "Legacy Word uploads need antiword. PDF, DOCX and TXT work without it."
fi

# ── Data folders ─────────────────────────────────────────────────
mkdir -p data/resume data/portfolio logs

# ── Done ─────────────────────────────────────────────────────────
echo ""
echo "════════════════════════════════════════"
echo "✅ Setup complete!"
echo ""
echo "Next steps (beta onboarding):"
echo "  1. Review .env (defaults work locally with SQLite; add optional keys if needed)"
echo "  2. Review config.yaml for default search keywords, location, and screening answers"
echo "  3. Start the dashboard and upload your resume (or enter skills) in Profile:"
echo ""
echo "     source .venv/bin/activate"
echo "     python main.py --ui --port 8000"
echo ""
echo "  4. Open http://127.0.0.1:8000 and verify offline tests with:"
echo "     python -m pytest -q tests/test_review_only_launch.py tests/test_web.py"
echo "════════════════════════════════════════"
echo ""
