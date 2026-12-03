#!/usr/bin/env bash
# Upgrade the already installed ModelOps reporter, viewer, root Pipeline and intake UI.
set -euo pipefail
if [[ $# != 2 ]]; then
  echo "Usage: bash rollout.sh PIPELINE_NAMESPACE PATCHED_MODELOPS_CHECKOUT" >&2
  exit 2
fi
ns=$1
cd "$2"
if [[ "$ns" != vllm ]]; then
  echo "The configured EvalHub service and reader setup are currently scoped to vllm (got: $ns)." >&2
  exit 1
fi
base=model_onboarding_pipeline
oc -n "$ns" get deploy benchmark-viewer model-intake -o name
oc -n "$ns" get bc benchmark-viewer model-intake-ui -o name
oc -n "$ns" get secret s3-creds scan-s3-credentials -o name
build_ui() {
  local stream=$1 directory=$2 deployment=$3 build phase deadline digest repository
  build=$(oc -n "$ns" start-build "$stream" --from-dir="$directory" -o name)
  deadline=$((SECONDS + 1800))
  while true; do
    phase=$(oc -n "$ns" get "$build" -o jsonpath='{.status.phase}')
    case "$phase" in
      Complete) break ;;
      Failed|Error|Cancelled) echo "$build ended in $phase" >&2; return 1 ;;
    esac
    if (( SECONDS >= deadline )); then
      echo "Timed out waiting for $build" >&2
      return 1
    fi
    sleep 5
  done
  digest=$(oc -n "$ns" get "$build" -o jsonpath='{.status.output.to.imageDigest}')
  repository=$(oc -n "$ns" get is "$stream" -o jsonpath='{.status.dockerImageRepository}')
  [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ && -n "$repository" ]] || { echo "No immutable build output for $build" >&2; return 1; }
  oc -n "$ns" set image "deployment/$deployment" "app=$repository@$digest"
  oc -n "$ns" rollout status "deployment/$deployment" --timeout=5m
}
build_ui benchmark-viewer "$base/results-ui" benchmark-viewer
PIPELINE_NS="$ns" bash "$base/garak-benchmarks/install-reporter.sh" --build
EVALUATION_OWNER="system:serviceaccount:${ns}:pipeline" bash "$base/evalhub/vllm/configure-reader.sh"
bash "$base/evalhub/vllm/verify-reader.sh"
python3 "$base/garak-benchmarks/upgrade-benchmark-pipeline.py" "$ns" --apply
build_ui model-intake-ui "$base/model-intake-ui" model-intake
