#!/usr/bin/env bash
# Start the Flask app locally against the cluster's Kubernetes API.
# Prerequisites:
#   1. oc login (or KUBECONFIG already set)
#   2. Run pull-db.sh at least once to get a local SQLite copy
#   3. pip install -r requirements.txt (auto-runs below if venv missing)
#
# Usage: bash localsystest/run.sh [port]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="$(dirname "$SCRIPT_DIR")"
PORT="${1:-5001}"
LOCAL_DB="$SCRIPT_DIR/data/model-intake.db"
VENV="$SCRIPT_DIR/.venv"

# ── Virtualenv ──────────────────────────────────────────────────────────────
if [ ! -d "$VENV" ]; then
  echo "→ Creating virtualenv at $VENV"
  python3 -m venv "$VENV"
  "$VENV/bin/pip" install --quiet -r "$APP_DIR/requirements.txt"
  echo "✓ Dependencies installed"
fi

# ── DB check ─────────────────────────────────────────────────────────────────
if [ ! -f "$LOCAL_DB" ]; then
  echo "⚠️  Local DB not found. Running pull-db.sh first..."
  bash "$SCRIPT_DIR/pull-db.sh"
fi

# ── Environment ──────────────────────────────────────────────────────────────
export DB_PATH="$LOCAL_DB"
export PIPELINE_NAMESPACE="${PIPELINE_NAMESPACE:-vllm}"
export FLASK_APP="$APP_DIR/wsgi.py"
export FLASK_ENV="development"
export FLASK_DEBUG="1"

# Keep cluster internal URL reachable via oc port-forward if needed;
# for local dev the approval-gate callback is not critical.
export SELF_INTERNAL_URL="${SELF_INTERNAL_URL:-http://localhost:$PORT}"

echo "──────────────────────────────────────────────"
echo "  DB:        $DB_PATH"
echo "  Namespace: $PIPELINE_NAMESPACE"
echo "  Port:      $PORT"
echo "  Kube:      $(oc whoami --show-server 2>/dev/null || echo '(oc not logged in — k8s pages will error)')"
echo "──────────────────────────────────────────────"
echo "  Open: http://localhost:$PORT"
echo ""

cd "$APP_DIR"
"$VENV/bin/flask" run --host=127.0.0.1 --port="$PORT"
