#!/usr/bin/env bash
# Linux. Make a private snapshot of code only. No .env, profiles, logs or browser state.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
root=$PWD
scratch=$(mktemp -d /tmp/autobot-review.XXXXXXXX)
echo "Evidence directory $scratch"
rsync -aR --exclude '__pycache__' --exclude '*.pyc' bin src tests scripts config config.yaml \
  data/benchmarks data/releases main.py requirements.txt pytest.ini README.md .env.example docs "$scratch/"
cd "$scratch"
mkdir logs
if [[ ${1-} == public ]]; then
  exec env -i PATH="$root/.venv/bin:/usr/bin:/bin" HOME="$scratch" PYTHONPATH="$scratch" \
    AUTOBOT_DB_PATH="$scratch/logs/isolated.db" AUTOBOT_DATA_DIR="$scratch/data" \
    AUTOBOT_DISABLE_SCHEDULER=1 EMAIL_ENABLED=0 AUTOBOT_LIVE_SEND=0 AUTOBOT_REVIEWED_APPLY=0 \
    python -m pytest -q -rs --tb=short -p scripts.review_feed_guard -m live_integration \
      tests/test_v{21_discovery_integration,221_discovery_verification,23_discovery_and_security}.py
fi
exec env -i PGBIN="${PGBIN-}" PATH="$root/.venv/bin:/usr/bin:/bin" HOME="$HOME" DISPLAY="${DISPLAY-}" XAUTHORITY="${XAUTHORITY-}" \
  PYTHONPATH="$scratch" PYTHONUNBUFFERED=1 AUTOBOT_DB_PATH="$scratch/logs/isolated.db" AUTOBOT_DATA_DIR="$scratch/data" \
  AUTOBOT_UI_ARTIFACTS_DIR="$scratch/ui" AUTOBOT_DISABLE_SCHEDULER=1 EMAIL_ENABLED=0 AUTOBOT_LIVE_SEND=0 \
  AUTOBOT_REVIEWED_APPLY=0 unshare -Urn bash -euc '
    ip link set lo up
    test "$(ip -o link | wc -l)" = 1
    ip -br addr
    case "$1" in
      tests)
        unshare --user --map-user=1000 --map-group=1000 python -m src.application.local --check
        exec unshare --user --map-user=1000 --map-group=1000 python -m pytest -q -rs --tb=short \
          --deselect=tests/test_v23_discovery_and_security.py::test_live_ats_discovery_multiboard \
          --deselect=tests/test_v21_discovery_integration.py::test_live_greenhouse_integration \
          --deselect=tests/test_v221_discovery_verification.py::test_live_network_discovery_status ;;
      pg) exec unshare --user --map-user=1000 --map-group=1000 bash scripts/review_pg.sh ;;
      ui) exec unshare --user --map-user=1000 --map-group=1000 python -m scripts.review_ui_smoke ;;
      replay) exec python -m scripts.visible_review attended --replay ;;
      visible) exec python -m scripts.visible_review attended ;;
      benchmark)
        for pair in full:71 full:97 full:157 goal:91 cap:33 short:59; do
          python -m scripts.capacity "run-$pair" --mode "${pair%:*}" --seed "${pair#*:}"
          python -m scripts.verify_capacity "run-$pair"
        done ;;
      smoke) python -m scripts.capacity evidence --mode smoke --seed 71 ;;
      *) echo "Choose tests, public, pg, ui, replay, visible, benchmark or smoke" >&2; exit 2 ;;
    esac
  ' bash "${1-}"
