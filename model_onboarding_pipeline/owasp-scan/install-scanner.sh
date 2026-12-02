#!/usr/bin/env bash
set -euo pipefail
ns="${PIPELINE_NS:-vllm}"
here="$(cd "$(dirname "$0")" && pwd)"
task="$here/../model-intake-pipeline/pipeline/garak-owasp-scan-task.yaml"
image_name=modelops-owasp-scanner
source_image="image-registry.openshift-image-registry.svc:5000/vllm/$image_name:v0.15.0"
if [[ "${1:-}" == --build ]]; then
  src="$(mktemp -d)"
  trap 'rm -rf "$src"' EXIT
  cp "$here/Dockerfile" "$here/runner.py" "$here/control_profiles.py" "$here/../results-ui/owasp-llm-2025-crosswalk.json" \
    "$here/../results-ui/garak_owasp_2025.py" "$src/"
  if ! oc -n "$ns" get bc "$image_name" >/dev/null 2>&1; then
    oc -n "$ns" new-build --name="$image_name" --strategy=docker --binary --to="$image_name:v0.15.0"
  fi
  oc -n "$ns" start-build "$image_name" --from-dir="$src" --follow --wait
elif [[ -n "${1:-}" ]]; then
  echo "Usage: install-scanner.sh [--build]" >&2
  exit 2
fi
image="${OWASP_SCANNER_IMAGE:-}"
if [[ "${1:-}" == --build ]]; then
  image=""
fi
if [[ -z "$image" ]] && oc -n "$ns" get istag "$image_name:v0.15.0" >/dev/null 2>&1; then
  ref="$(oc -n "$ns" get istag "$image_name:v0.15.0" -o jsonpath='{.image.dockerImageReference}')"
  [[ "$ref" == *@sha256:* ]] && image="$ref"
fi
if [[ -z "$image" && "${1:-}" == --build ]]; then
  echo "Build completed without a resolved ImageStreamTag digest." >&2
  exit 1
fi
if [[ -n "$image" ]]; then
  [[ "$image" =~ ^[a-zA-Z0-9._:/-]+@sha256:[0-9a-f]{64}$ ]] || { echo "Expected a digest-pinned scanner pullspec" >&2; exit 1; }
else
  # Keep the registry and tag from the template and use the deployment namespace.
  image="${source_image%%/*}/$ns/${source_image##*/}"
  echo 'OWASP remains off by default. Before opting in, install-scanner.sh --build or set OWASP_SCANNER_IMAGE.' >&2
fi
oc -n "$ns" create --dry-run=client -f "$task" -o json |
  python3 -c '
import json, sys
task = json.load(sys.stdin)
for name in ("scan", "publish"):
    steps = [step for step in task["spec"]["steps"] if step["name"] == name]
    if len(steps) != 1:
        raise SystemExit("Expected one OWASP Task step named " + name)
    steps[0]["image"] = sys.argv[1]
json.dump(task, sys.stdout)
' "$image" | oc -n "$ns" apply -f -
oc -n "$ns" get task garak-owasp-scan -o json |
  python3 -c '
import json, sys
steps = json.load(sys.stdin)["spec"]["steps"]
for name in ("scan", "publish"):
    if [s["image"] for s in steps if s["name"] == name] != [sys.argv[1]]:
        raise SystemExit("Installed OWASP Task image differs for step " + name)
print("Verified scan and publish image:", sys.argv[1])
' "$image"
