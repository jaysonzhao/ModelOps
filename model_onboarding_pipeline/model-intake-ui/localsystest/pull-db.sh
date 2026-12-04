#!/usr/bin/env bash
# Pull SQLite DB from the running cluster pod into localsystest/data/
# Usage: bash localsystest/pull-db.sh [namespace]
set -euo pipefail

NAMESPACE="${1:-vllm}"
DB_DIR="$(dirname "$0")/data"
LOCAL_DB="$DB_DIR/model-intake.db"
POD_DB_PATH="/data/model-intake.db"

mkdir -p "$DB_DIR"

echo "→ Looking for model-intake pod in namespace: $NAMESPACE"
POD=$(oc get pods -n "$NAMESPACE" \
  -l app=model-intake \
  --field-selector=status.phase=Running \
  -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)

if [ -z "$POD" ]; then
  # Fallback: match by name prefix
  POD=$(oc get pods -n "$NAMESPACE" \
    -o jsonpath='{.items[?(@.status.phase=="Running")].metadata.name}' \
    | tr ' ' '\n' | grep '^model-intake' | head -1 || true)
fi

if [ -z "$POD" ]; then
  echo "✗ No running model-intake pod found in namespace $NAMESPACE"
  echo "  Check with: oc get pods -n $NAMESPACE | grep model-intake"
  exit 1
fi

echo "→ Found pod: $POD"
echo "→ Copying $POD_DB_PATH → $LOCAL_DB"
oc cp "$NAMESPACE/$POD:$POD_DB_PATH" "$LOCAL_DB"
echo "✓ Done. DB saved to: $LOCAL_DB"
