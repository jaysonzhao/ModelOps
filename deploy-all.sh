#!/usr/bin/env bash
# Deploy the full ModelOps stack onto the currently logged-in OpenShift cluster.
#
# Phases (same order as skills/SKILL.md):
#   1. S3 / MinIO
#   2. EvalHub
#   3. Model Registry
#   4. MaaS platform          (--skip-maas to omit)
#   5. Results viewer
#   6. Model Intake UI        (--skip-build to reuse an existing image)
#   7. Tekton pipeline
#
# Usage:
#   ./deploy-all.sh
#   ./deploy-all.sh --skip-maas
#   ./deploy-all.sh --skip-build --skip-maas
#   ./deploy-all.sh --auto-approve   # skip the human gate (dev only)
#   ./deploy-all.sh --help
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PIPELINE_NS="${PIPELINE_NS:-vllm}"
STAGING_NS="${STAGING_NS:-vllm-staging}"
SHARED_WORKSPACE_PVC="${SHARED_WORKSPACE_PVC:-guidellm-output-pvc}"
S3_NS="${S3_NS:-s3-storage}"
REGISTRY_NS="${REGISTRY_NS:-rhoai-model-registries}"
RHOAI_NS="${RHOAI_NS:-redhat-ods-applications}"
GPU_OP_NS="${GPU_OP_NS:-nvidia-gpu-operator}"

SKIP_MAAS=0
SKIP_BUILD=0
AUTO_APPROVE=0

log()  { printf '\n==> %s\n' "$*"; }
ok()   { printf '    %s\n' "$*"; }
warn() { printf '    WARN: %s\n' "$*" >&2; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

usage() {
  sed -n '2,20p' "$0" | sed 's/^# \?//'
  exit 0
}

need_oc() {
  command -v oc >/dev/null 2>&1 || die "oc CLI not found"
  oc whoami >/dev/null 2>&1 || die "not logged in; run oc login first"
  ok "logged in as $(oc whoami) @ $(oc whoami --show-server)"
}

ensure_ns() {
  local ns="$1"
  oc get ns "$ns" >/dev/null 2>&1 || oc create ns "$ns"
}

apply() {
  oc apply -f "$1"
}

# This installer must not silently broaden cluster access. The pipeline
# service account's required access is provisioned separately by the cluster
# administrator and verified here before use.
require_pipeline_can() {
  local description="$1"
  shift
  local result
  result="$(oc auth can-i "$@" --as="system:serviceaccount:${PIPELINE_NS}:pipeline" 2>/dev/null || true)"
  [[ "$result" == yes ]] || die "Pipeline service account lacks required preconfigured access: $description. No roles or SCC grants were added."
}

apply_pipeline_spec() {
  local name="$1" file="$2" spec_json
  spec_json="$(oc create --dry-run=client -f "$file" -o json | python3 -c '
import json, sys
spec = json.load(sys.stdin).get("spec")
if not isinstance(spec, dict):
    raise SystemExit("Pipeline manifest is missing spec")
print(json.dumps(spec, separators=(",", ":")))
')" || die "Could not read Pipeline spec from $file"
  if oc get pipeline.tekton.dev "$name" -n "$PIPELINE_NS" >/dev/null 2>&1; then
    # Merge-patch only spec. Client-side apply on older oc clients can send
    # resourceVersion 0 when updating Tekton Pipelines created by newer APIs.
    oc patch pipeline.tekton.dev "$name" -n "$PIPELINE_NS" --type=merge \
      --patch "{\"spec\":$spec_json}" >/dev/null
  else
    oc create -n "$PIPELINE_NS" -f "$file" >/dev/null
  fi
}

wait_ready_label() {
  local ns="$1" selector="$2" timeout="${3:-180s}"
  oc wait -n "$ns" --for=condition=Ready pod -l "$selector" --timeout="$timeout"
}

wait_available() {
  local ns="$1" deploy="$2" timeout="${3:-180s}"
  oc wait -n "$ns" --for=condition=Available "deployment/$deploy" --timeout="$timeout"
}

dsc_name() {
  oc get dsc -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true
}

# ---------------------------------------------------------------------------
# Phase 1: MinIO + S3 browser + buckets
# ---------------------------------------------------------------------------
phase_s3() {
  log "Phase 1: S3 storage"
  ensure_ns "$S3_NS"
  # These manifests do not set metadata.namespace; always scope them to S3_NS.
  oc apply -n "$S3_NS" -f "$ROOT/model_onboarding_pipeline/storage/minio-backend.yaml"
  oc apply -n "$S3_NS" -f "$ROOT/model_onboarding_pipeline/storage/s3ui-deployment.yaml"
  wait_ready_label "$S3_NS" app=minio 180s
  wait_ready_label "$S3_NS" app=s3-ui 180s

  oc delete job -n "$S3_NS" minio-init-buckets --ignore-not-found
  oc create -n "$S3_NS" -f - <<'EOF'
apiVersion: batch/v1
kind: Job
metadata:
  name: minio-init-buckets
spec:
  ttlSecondsAfterFinished: 300
  template:
    spec:
      restartPolicy: Never
      containers:
        - name: init
          image: registry.access.redhat.com/ubi9/python-311:latest
          command: ["python3", "-c"]
          env:
            - name: AWS_ACCESS_KEY_ID
              valueFrom:
                secretKeyRef: {name: minio-secret, key: minio_root_user}
            - name: AWS_SECRET_ACCESS_KEY
              valueFrom:
                secretKeyRef: {name: minio-secret, key: minio_root_password}
          args:
            - |
              import subprocess, sys
              subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "boto3"])
              import boto3
              from botocore.client import Config
              from botocore.exceptions import ClientError
              client = boto3.client(
                  "s3",
                  endpoint_url="http://minio-service:9000",
                  config=Config(signature_version="s3v4"),
                  region_name="us-east-1",
              )
              for bucket in ("benchmark-results", "compliance-artifact-results", "security-scan-results"):
                  try:
                      client.head_bucket(Bucket=bucket)
                  except ClientError as exc:
                      if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
                          raise
                      try:
                          client.create_bucket(Bucket=bucket)
                      except ClientError as creation_error:
                          if creation_error.response["Error"]["Code"] != "BucketAlreadyOwnedByYou":
                              raise
                      client.head_bucket(Bucket=bucket)
                  print("Verified bucket:", bucket)
EOF
  oc wait -n "$S3_NS" --for=condition=complete job/minio-init-buckets --timeout=180s
  ok "S3 UI: https://$(oc get route -n "$S3_NS" s3-ui-route -o jsonpath='{.spec.host}')"
}

# ---------------------------------------------------------------------------
# Phase 2: EvalHub
# ---------------------------------------------------------------------------
phase_evalhub() {
  log "Phase 2: EvalHub"
  local dsc
  dsc="$(dsc_name)"
  if [[ -z "$dsc" ]]; then
    warn "no DataScienceCluster found; skipping trustyai patch"
  else
    oc patch datasciencecluster "$dsc" --type merge -p \
      '{"spec":{"components":{"trustyai":{"managementState":"Managed","eval":{"lmeval":{"permitCodeExecution":"allow","permitOnline":"allow"}}}}}}' \
      >/dev/null
    # NeMo Guardrails CRD/controller. Ignore if this cluster's DSC schema
    # does not expose the field.
    oc patch datasciencecluster "$dsc" --type merge -p \
      '{"spec":{"components":{"trustyai":{"nemoGuardrails":{"managementState":"Managed"}}}}}' \
      >/dev/null 2>&1 || true
    oc set env deployment/trustyai-service-operator-controller-manager -n "$RHOAI_NS" \
      NEMO_GUARDRAILS=true >/dev/null 2>&1 || true
    oc rollout restart deployment trustyai-service-operator-controller-manager -n "$RHOAI_NS" 2>/dev/null || true
  fi

  apply "$ROOT/model_onboarding_pipeline/evalhub/evalhub-provider-nemo-guardrails.yaml"
  apply "$ROOT/model_onboarding_pipeline/evalhub/evalhub-provider-openshift-qa.yaml"
  apply "$ROOT/model_onboarding_pipeline/evalhub/evalhub-cr.yaml"
  oc wait -n "$RHOAI_NS" --for=condition=Ready evalhub.trustyai.opendatahub.io/evalhub --timeout=180s || \
    warn "EvalHub CR not Ready yet; continuing"
  ok "EvalHub is installed for GuideLLM. Prompt-injection gates hit live NemoGuardrails /v1/guardrail/checks (not the community EvalHub adapter image)."
  ok "OpenShift Q&A BYOP provider registered (evalhub-provider-openshift-qa); pipeline Task openshift-qa-eval scores the live /v1 endpoint."
}

# ---------------------------------------------------------------------------
# Phase 3: Model Registry
# ---------------------------------------------------------------------------
phase_registry() {
  log "Phase 3: Model Registry"
  local dsc
  dsc="$(dsc_name)"
  if [[ -n "$dsc" ]]; then
    oc patch datasciencecluster "$dsc" --type merge -p \
      "{\"spec\":{\"components\":{\"modelregistry\":{\"managementState\":\"Managed\",\"registriesNamespace\":\"$REGISTRY_NS\"}}}}" \
      >/dev/null
  fi
  ensure_ns "$REGISTRY_NS"
  apply "$ROOT/model_onboarding_pipeline/model-registry/mysql-secret.yaml"
  apply "$ROOT/model_onboarding_pipeline/model-registry/mysql-pvc.yaml"
  apply "$ROOT/model_onboarding_pipeline/model-registry/mysql-service.yaml"
  apply "$ROOT/model_onboarding_pipeline/model-registry/mysql-deployment.yaml"
  wait_ready_label "$REGISTRY_NS" name=mysql 180s
  apply "$ROOT/model_onboarding_pipeline/model-registry/modelregistry-instance.yaml"
  oc wait -n "$REGISTRY_NS" --for=condition=Available \
    modelregistry.modelregistry.opendatahub.io/modelops-registry --timeout=300s || \
    warn "ModelRegistry CR not Available yet; continuing"
  # The RHOAI operator publishes only its authenticated 8443 service port,
  # while the pipeline uses the unauthenticated in-cluster REST API on 8080.
  # Give that API a stable ClusterIP service without exposing it through a Route.
  oc apply -n "$REGISTRY_NS" -f "$ROOT/model_onboarding_pipeline/model-registry/rest-service.yaml"
  apply "$ROOT/model_onboarding_pipeline/model-registry/networkpolicy.yaml"
}

# ---------------------------------------------------------------------------
# Phase 4: MaaS (optional)
# ---------------------------------------------------------------------------
phase_maas() {
  log "Phase 4: MaaS platform"
  if oc get sub rhcl-operator -n openshift-operators >/dev/null 2>&1; then
    ok "rhcl-operator subscription already exists"
  else
    oc apply -f - <<EOF
apiVersion: operators.coreos.com/v1alpha1
kind: Subscription
metadata:
  name: rhcl-operator
  namespace: openshift-operators
spec:
  channel: stable
  installPlanApproval: Automatic
  name: rhcl-operator
  source: redhat-operators
  sourceNamespace: openshift-marketplace
EOF
  fi

  local waited=0
  until oc get crd authpolicies.kuadrant.io >/dev/null 2>&1; do
    if (( waited >= 300 )); then
      warn "Kuadrant CRDs not installed after 5m; skipping remaining MaaS steps"
      return 0
    fi
    sleep 10
    waited=$((waited + 10))
  done

  ensure_ns kuadrant-system
  oc apply -f - <<EOF
apiVersion: kuadrant.io/v1beta1
kind: Kuadrant
metadata:
  name: kuadrant
  namespace: kuadrant-system
spec: {}
EOF

  oc annotate svc authorino-authorino-authorization -n kuadrant-system \
    service.beta.openshift.io/serving-cert-secret-name=authorino-service-ca-tls --overwrite >/dev/null || true
  sleep 8
  local auth_name
  auth_name="$(oc get authorino -n kuadrant-system -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)"
  if [[ -n "$auth_name" ]]; then
    oc patch authorino "$auth_name" -n kuadrant-system --type merge -p \
      '{"spec":{"listener":{"tls":{"enabled":true,"certSecretRef":{"name":"authorino-service-ca-tls"}}}}}' \
      >/dev/null || true
  fi

  apply "$ROOT/model_onboarding_pipeline/maas/maas-db.yaml"
  wait_available "$RHOAI_NS" maas-db 180s || warn "maas-db not Available yet"
  oc create secret generic maas-db-config -n "$RHOAI_NS" \
    --from-literal=DB_CONNECTION_URL="postgresql://maas:maas-demo-password@maas-db.${RHOAI_NS}.svc.cluster.local:5432/maas" \
    --dry-run=client -o yaml | oc apply -f -

  oc apply -f - <<EOF
apiVersion: v1
kind: ConfigMap
metadata:
  name: cluster-monitoring-config
  namespace: openshift-monitoring
data:
  config.yaml: |
    enableUserWorkload: true
EOF

  oc apply -f - <<EOF
apiVersion: gateway.networking.k8s.io/v1
kind: Gateway
metadata:
  name: maas-default-gateway
  namespace: openshift-ingress
spec:
  gatewayClassName: data-science-gateway-class
  listeners:
    - name: http
      port: 80
      protocol: HTTP
EOF
  oc delete dnsrecord -n openshift-ingress -l gateway.networking.k8s.io/gateway-name=maas-default-gateway --ignore-not-found >/dev/null 2>&1 || true
  oc get dnsrecord -n openshift-ingress --no-headers 2>/dev/null | awk '/wildcard/ {print $1}' | \
    xargs -r -I{} oc delete dnsrecord {} -n openshift-ingress --ignore-not-found || true

  local dsc
  dsc="$(dsc_name)"
  if [[ -n "$dsc" ]]; then
    oc patch dsc "$dsc" --type json -p \
      '[{"op":"replace","path":"/spec/components/aigateway/modelsAsAService/managementState","value":"Managed"}]' \
      >/dev/null || warn "could not enable modelsAsService on $dsc"
  fi

  ensure_ns llm
  oc label namespace llm opendatahub.io/generated-namespace=true --overwrite >/dev/null
  oc label namespace llm maas.opendatahub.io/gateway-access=true --overwrite >/dev/null
  oc label namespace llm opendatahub.io/dashboard=true --overwrite >/dev/null
  ensure_ns models-as-a-service

  local domain
  domain="$(oc get ingresses.config/cluster -o jsonpath='{.spec.domain}')"
  oc apply -f - <<EOF
apiVersion: route.openshift.io/v1
kind: Route
metadata:
  name: maas-gateway
  namespace: openshift-ingress
spec:
  host: maas.${domain}
  to:
    kind: Service
    name: maas-default-gateway-data-science-gateway-class
  port:
    targetPort: "http"
  tls:
    termination: edge
    insecureEdgeTerminationPolicy: Redirect
EOF
  oc patch httproute maas-api-route -n "$RHOAI_NS" --type json -p '[{"op":"remove","path":"/spec/hostnames"}]' >/dev/null 2>&1 || true
  oc patch configmap -n openshift-ingress gateway-resources \
    --type merge -p '{"data":{"memory-limits":"2Gi"}}' >/dev/null 2>&1 || true
  ok "MaaS route: https://maas.${domain}/maas-api/health"
}

# ---------------------------------------------------------------------------
# Phase 5: Results viewer
# ---------------------------------------------------------------------------
phase_results_ui() {
  log "Phase 5: Results viewer"
  ensure_ns "$PIPELINE_NS"
  local ui_dir="$ROOT/model_onboarding_pipeline/results-ui"

  if [[ "$SKIP_BUILD" -eq 0 ]]; then
    oc get is benchmark-viewer -n "$PIPELINE_NS" >/dev/null 2>&1 || \
      oc create imagestream benchmark-viewer -n "$PIPELINE_NS"
    if ! oc get bc benchmark-viewer -n "$PIPELINE_NS" >/dev/null 2>&1; then
      oc new-build --binary --strategy=docker --name=benchmark-viewer \
        -n "$PIPELINE_NS" --to=benchmark-viewer:latest
    fi
    oc start-build benchmark-viewer -n "$PIPELINE_NS" --from-dir="$ui_dir" --follow
  else
    ok "skipping image build (--skip-build)"
  fi

  oc apply -n "$PIPELINE_NS" -f "$ui_dir/deployment.yaml"
  if [[ "$SKIP_BUILD" -eq 0 ]]; then
    oc rollout restart deployment/benchmark-viewer -n "$PIPELINE_NS" >/dev/null 2>&1 || true
  fi
  wait_available "$PIPELINE_NS" benchmark-viewer 180s || warn "benchmark-viewer not Available yet"
  ok "Results UI: https://$(oc get route -n "$PIPELINE_NS" benchmark-viewer -o jsonpath='{.spec.host}' 2>/dev/null || echo '(route pending)')"
}

# ---------------------------------------------------------------------------
# Phase 6: Model Intake UI (build from this repo, then apply)
# ---------------------------------------------------------------------------
phase_intake_ui() {
  log "Phase 6: Model Intake UI"
  ensure_ns "$PIPELINE_NS"
  local ui_dir="$ROOT/model_onboarding_pipeline/model-intake-ui"
  local build output digest image="" existing
  # deployment.yaml uses 1 gunicorn worker and a 1Gi memory limit.
  # Overview/GPU Inventory list cluster pods; 256Mi + 2 workers OOMKills
  # the pod and the Route returns a blank/502 page on menu clicks.

  if [[ "$SKIP_BUILD" -eq 0 ]]; then
    oc get is model-intake-ui -n "$PIPELINE_NS" >/dev/null 2>&1 || \
      oc create imagestream model-intake-ui -n "$PIPELINE_NS"
    if ! oc get bc model-intake-ui -n "$PIPELINE_NS" >/dev/null 2>&1; then
      oc new-build --binary --strategy=docker --name=model-intake-ui \
        -n "$PIPELINE_NS" --to=model-intake-ui:latest
    fi
    build="$(oc start-build model-intake-ui -n "$PIPELINE_NS" --from-dir="$ui_dir" --wait -o name)" || \
      die "Build ${build:-model-intake-ui} did not complete successfully"
    output="$(oc get "$build" -n "$PIPELINE_NS" -o jsonpath='{.status.outputDockerImageReference}')"
    digest="$(oc get "$build" -n "$PIPELINE_NS" -o jsonpath='{.status.output.to.imageDigest}')"
    [[ "$output" =~ ^[^@]+/[^/:@]+:[^/:@]+$ && "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] || \
      die "Missing tagged output reference or SHA-256 digest on $build"
    image="${output%:*}@$digest"
  else
    existing="$(oc get deployment/model-intake -n "$PIPELINE_NS" --ignore-not-found \
      -o jsonpath='{.metadata.name}{" "}{.spec.template.spec.containers[?(@.name=="app")].image}')"
    if [[ -n "$existing" ]]; then
      image="${existing#* }"
      [[ -n "$image" ]] || die "Deployment/model-intake has no image for container app"
    fi
    ok "skipping image build (--skip-build)"
  fi

  if [[ -n "$image" ]]; then
    # Apply the selected image with the manifest, so the bundled image is
    # never briefly rolled out over an existing installation.
    (
      local overlay image_json
      overlay="$(mktemp -d)"
      trap 'rm -rf "$overlay"' EXIT
      cp "$ui_dir/deployment.yaml" "$overlay/"
      image_json="$(python3 -c 'import json, sys; print(json.dumps(sys.argv[1]))' "$image")"
      cat >"$overlay/kustomization.yaml" <<EOF
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources: [deployment.yaml]
patches:
  - target: {kind: Deployment, name: model-intake}
    patch: |-
      apiVersion: apps/v1
      kind: Deployment
      metadata: {name: model-intake}
      spec:
        template:
          spec:
            containers:
              - name: app
                image: $image_json
EOF
      oc apply -n "$PIPELINE_NS" -k "$overlay"
    )
  else
    oc apply -n "$PIPELINE_NS" -f "$ui_dir/deployment.yaml"
  fi
  oc rollout status deployment/model-intake -n "$PIPELINE_NS" --timeout=240s
  ok "Intake UI: https://$(oc get route -n "$PIPELINE_NS" model-intake -o jsonpath='{.spec.host}')"
}

# ---------------------------------------------------------------------------
# Phase 7: Tekton pipeline + RBAC
# ---------------------------------------------------------------------------
ensure_gpu_hardware_profile() {
  # deploy-model references HardwareProfile "gpu" in the RHOAI applications
  # namespace. The ODH webhook denies InferenceServices that name a missing
  # profile (this cluster's dashboard profile is "gpu", not "gpu-profile").
  if ! oc get crd hardwareprofiles.infrastructure.opendatahub.io >/dev/null 2>&1; then
    warn "HardwareProfile CRD not installed; skipping gpu profile (OpenShift AI required for model deploy)"
    return 0
  fi
  oc apply -n "$RHOAI_NS" -f "$ROOT/model_onboarding_pipeline/model-intake-pipeline/pipeline/gpu-hardware-profile.yaml"
  ok "HardwareProfile gpu in $RHOAI_NS"
}

import_pinned_image() {
  local stream="$1" source="$2" digest internal
  oc create is "$stream" -n "$PIPELINE_NS" --dry-run=client -o yaml | oc apply -f - >/dev/null
  oc import-image "$stream:latest" -n "$PIPELINE_NS" --from="$source" --confirm >/dev/null
  digest="$(oc get istag "$stream:latest" -n "$PIPELINE_NS" -o jsonpath='{.image.metadata.name}')"
  [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] || die "Could not resolve $source to an imported sha256 digest"
  internal="image-registry.openshift-image-registry.svc:5000/$PIPELINE_NS/$stream@$digest"
  printf '%s' "$internal"
}

prepare_modelcar_pipeline_assets() {
  local fetch_image base_image cli_image cli_digest skopeo_image export_secret
  local modelcar="$ROOT/model_onboarding_pipeline/modelcar"
  local pipe="$ROOT/model_onboarding_pipeline/model-intake-pipeline/pipeline"
  local dispatcher="$ROOT/model_onboarding_pipeline/model-intake-pipeline/dispatcher"

  oc create configmap modelcar-build-files -n "$PIPELINE_NS" \
    --from-file=Dockerfile="$modelcar/Dockerfile" \
    --from-file=fetch_model.py="$modelcar/fetch_model.py" \
    --from-file=prepare_context.py="$modelcar/prepare_context.py" \
    --from-file=validate_oci.py="$modelcar/validate_oci.py" \
    --from-file=record_provenance.py="$modelcar/record_provenance.py" \
    --from-file=publish_modelcar.sh="$modelcar/publish_modelcar.sh" \
    --from-file=handoff.py="$modelcar/handoff.py" \
    --from-file=requirements.lock="$modelcar/requirements.lock" \
    --dry-run=client -o yaml | oc apply -f - >/dev/null
  oc create configmap modelcar-publishing -n "$PIPELINE_NS" \
    --from-literal=repository=quay.io/rh-demos/modelops \
    --dry-run=client -o yaml | oc apply -f - >/dev/null
  oc create configmap modelops-registry-service-ca -n "$PIPELINE_NS" \
    --dry-run=client -o yaml | oc apply -f - >/dev/null
  oc annotate configmap modelops-registry-service-ca -n "$PIPELINE_NS" \
    service.beta.openshift.io/inject-cabundle=true --overwrite >/dev/null
  local ca_bundle=""
  for _ in $(seq 1 30); do
    ca_bundle="$(oc get configmap modelops-registry-service-ca -n "$PIPELINE_NS" -o jsonpath='{.data.service-ca\.crt}' 2>/dev/null || true)"
    [[ -n "$ca_bundle" ]] && break
    sleep 2
  done
  [[ -n "$ca_bundle" ]] || die "OpenShift did not inject the internal registry service CA bundle"
  oc create configmap modelops-promotion-dispatcher -n "$PIPELINE_NS" \
    --from-file=dispatch.py="$dispatcher/dispatch.py" \
    --dry-run=client -o yaml | oc apply -f - >/dev/null
  oc create is modelcars -n "$PIPELINE_NS" --dry-run=client -o yaml | oc apply -f - >/dev/null

  # These empty/default Secrets keep public-source and no-custom-values runs valid.
  oc create secret generic model-source-credentials -n "$PIPELINE_NS" \
    --from-literal=placeholder= --dry-run=client -o yaml | oc apply -f - >/dev/null
  oc create secret generic modelops-no-values -n "$PIPELINE_NS" \
    --from-literal=values.yaml= --dry-run=client -o yaml | oc apply -f - >/dev/null
  local s3_secret
  for s3_secret in scan-s3-credentials result-s3-credentials; do
    if ! oc get secret "$s3_secret" -n "$PIPELINE_NS" >/dev/null 2>&1; then
      oc get secret minio-secret -n "$S3_NS" -o json | S3_SECRET_NAME="$s3_secret" python3 -c '
import base64, json, os, sys
source=json.load(sys.stdin).get("data",{})
user=base64.b64decode(source["minio_root_user"])
password=base64.b64decode(source["minio_root_password"])
out={"apiVersion":"v1","kind":"Secret","metadata":{"name":os.environ["S3_SECRET_NAME"]},"type":"Opaque","data":{
 "accessKeyId":base64.b64encode(user).decode(),"secretAccessKey":base64.b64encode(password).decode()}}
json.dump(out,sys.stdout)
' | oc apply -n "$PIPELINE_NS" -f - >/dev/null
    fi
  done
  export_secret="${MODELOPS_EXPORT_SECRET_FILE:-$HOME/work/jaysonzhao-secret.yml}"
  if [[ -f "$export_secret" ]]; then
    oc apply -n "$PIPELINE_NS" -f "$export_secret" >/dev/null
  elif ! oc get secret jaysonzhao-pull-secret -n "$PIPELINE_NS" >/dev/null 2>&1; then
    die "Quay push Secret missing: provide MODELOPS_EXPORT_SECRET_FILE (default: ~/work/jaysonzhao-secret.yml) or create jaysonzhao-pull-secret in $PIPELINE_NS"
  fi

  fetch_image="$(import_pinned_image modelcar-fetch-base registry.access.redhat.com/ubi9/python-311:latest)"
  base_image="$(import_pinned_image modelcar-runtime-base registry.access.redhat.com/ubi9/ubi-minimal:latest)"
  cli_digest="$(oc get istag cli:latest -n openshift -o jsonpath='{.image.metadata.name}' 2>/dev/null || true)"
  [[ "$cli_digest" =~ ^sha256:[0-9a-f]{64}$ ]] || die "Could not resolve the cluster OpenShift CLI ImageStream to a sha256 digest"
  cli_image="image-registry.openshift-image-registry.svc:5000/openshift/cli@$cli_digest"
  skopeo_image="$(import_pinned_image modelcar-skopeo registry.redhat.io/rhel9/skopeo:latest)"
  export MODELOPS_FETCH_IMAGE="$fetch_image" MODELOPS_BASE_IMAGE="$base_image"
  export MODELOPS_CLI_IMAGE="$cli_image" MODELOPS_SKOPEO_IMAGE="$skopeo_image"
  ok "Pinned ModelCar build, CLI, and Skopeo images to imported digests"
}

phase_pipeline() {
  log "Phase 7: Tekton pipeline"
  apply "$ROOT/model_onboarding_pipeline/model-intake-pipeline/pipeline/sandbox-namespace.yaml"
  apply "$ROOT/model_onboarding_pipeline/model-intake-pipeline/pipeline/staging-namespace.yaml"
  oc label namespace "$PIPELINE_NS" evalhub.trustyai.opendatahub.io/tenant= --overwrite >/dev/null || true
  oc label namespace "$STAGING_NS" evalhub.trustyai.opendatahub.io/tenant= --overwrite >/dev/null || true
  sed "s/__STAGING_NAMESPACE__/${STAGING_NS}/g" \
    "$ROOT/model_onboarding_pipeline/evalhub/evalhub-tenant-callback-networkpolicy.yaml" | \
    oc apply -n "$RHOAI_NS" -f -
  ok "EvalHub callbacks allowed from staging namespace $STAGING_NS"

  ensure_gpu_hardware_profile

  apply "$ROOT/model_onboarding_pipeline/model-intake-pipeline/pipeline/gpu-sharing-rbac.yaml"
  apply "$ROOT/model_onboarding_pipeline/model-intake-pipeline/pipeline/evalhub-rbac.yaml"
  apply "$ROOT/model_onboarding_pipeline/model-intake-pipeline/pipeline/nemo-guardrails-rbac.yaml"
  if oc get crd nemoguardrails.trustyai.opendatahub.io >/dev/null 2>&1; then
    oc apply -f "$ROOT/model_onboarding_pipeline/evalhub/nemo-guardrails-config.yaml" || \
      warn "NemoGuardrails CR not applied"
  else
    warn "NemoGuardrails CRD not installed; live model wrap will be skipped"
  fi
  apply "$ROOT/model_onboarding_pipeline/model-intake-pipeline/pipeline/inferenceservice-rbac.yaml"
  oc apply -n "$PIPELINE_NS" -f "$ROOT/model_onboarding_pipeline/model-intake-pipeline/pipeline/pvc.yaml"

  oc create configmap mmlu-manifest -n "$PIPELINE_NS" \
    --from-file="$ROOT/model_onboarding_pipeline/model-intake-pipeline/pipeline/mmlu.yaml" \
    --dry-run=client -o yaml | oc apply -f -
  oc create configmap custom-mmlu -n "$PIPELINE_NS" \
    --from-file=custom-mmlu.yaml="$ROOT/model_onboarding_pipeline/model-intake-pipeline/custom-lm-eval/custom-mmlu.yaml" \
    --dry-run=client -o yaml | oc apply -f -

  oc create sa pipeline -n "$PIPELINE_NS" --dry-run=client -o yaml | oc apply -f -
  require_pipeline_can "create BuildConfigs in $PIPELINE_NS" create buildconfigs.build.openshift.io -n "$PIPELINE_NS"
  require_pipeline_can "start binary builds in $PIPELINE_NS" create buildconfigs.build.openshift.io/instantiatebinary -n "$PIPELINE_NS"
  require_pipeline_can "write ImageStreams in $PIPELINE_NS" update imagestreams.image.openshift.io -n "$PIPELINE_NS"
  require_pipeline_can "read cluster GPU nodes" list nodes
  require_pipeline_can "read pods across namespaces for GPU inventory" list pods --all-namespaces
  require_pipeline_can "run the existing pipeline SCC assignment" use scc/anyuid -n "$PIPELINE_NS"
  require_pipeline_can "submit and retrieve EvalHub evaluations" create evaluations.trustyai.opendatahub.io -n "$PIPELINE_NS"
  ok "Required pipeline permissions already exist; no broad role or SCC grants were applied"

  local pipe="$ROOT/model_onboarding_pipeline/model-intake-pipeline/pipeline"
  local dispatcher="$ROOT/model_onboarding_pipeline/model-intake-pipeline/dispatcher"
  prepare_modelcar_pipeline_assets
  PIPELINE_NS="$PIPELINE_NS" bash "$ROOT/model_onboarding_pipeline/owasp-scan/install-scanner.sh" --build
  PIPELINE_NS="$PIPELINE_NS" bash "$ROOT/model_onboarding_pipeline/garak-benchmarks/install-reporter.sh" --build
  EVALUATION_OWNER="system:serviceaccount:${PIPELINE_NS}:pipeline" \
    bash "$ROOT/model_onboarding_pipeline/evalhub/vllm/configure-reader.sh"
  bash "$ROOT/model_onboarding_pipeline/evalhub/vllm/verify-reader.sh"
  local task
  # security-scan-task.yaml is the unused Garak Task (kept for optional
  # EvalHub red-team). The pipeline wires both gates to guardrail-eval.
  for task in \
    compliance-artifact-scan-task.yaml \
    gpu-advisor-task.yaml \
    approval-gate-task.yaml \
    apply-gpu-sharing-task.yaml \
    deploy-model-task.yaml \
    prepare-modelcar-task.yaml \
    publish-modelcar-task.yaml \
    create-promotion-handoff-task.yaml \
    security-scan-task.yaml \
    guardrail-eval-task.yaml \
    openshift-qa-eval-task.yaml \
    teardown-model-task.yaml \
    grant-model-access-task.yaml \
    guidellm-benchmark-task.yaml \
    upload-guidellm-results-task.yaml \
    model-registry-task.yaml \
    deploy-maas-task.yaml
  do
    oc apply -n "$PIPELINE_NS" -f "$pipe/$task"
  done
  apply_pipeline_spec model-intake-pipeline "$pipe/model-intake-pipeline.yaml"
  apply_pipeline_spec model-intake-promotion "$pipe/model-intake-promotion.yaml"
  oc apply -n "$PIPELINE_NS" -f "$dispatcher/dispatcher.yaml"

  # Point live Pipeline defaults at this cluster: EvalHub host, console
  # domain, and the in-cluster intake Service so wait-for-approval does not
  # auto-skip (empty approval-api-url prints "Skipping human approval gate").
  local evalhub domain approval
  evalhub="$(oc get route evalhub -n "$RHOAI_NS" -o jsonpath='{.spec.host}' 2>/dev/null || true)"
  domain="$(oc get ingresses.config/cluster -o jsonpath='{.spec.domain}' 2>/dev/null || true)"
  approval="http://model-intake.${PIPELINE_NS}.svc.cluster.local:8080"
  if [[ "$AUTO_APPROVE" -eq 1 ]]; then
    approval=""
    warn "AUTO_APPROVE: pipeline default approval-api-url left empty (skips human gate)"
  fi
  oc get pipeline.tekton.dev model-intake-pipeline -n "$PIPELINE_NS" -o json | \
  EVALHUB_HOST="$evalhub" CLUSTER_DOMAIN="$domain" APPROVAL_URL="$approval" \
  PIPELINE_NAMESPACE_VALUE="$PIPELINE_NS" WORKSPACE_CLAIM="$SHARED_WORKSPACE_PVC" \
  FETCH_IMAGE="$MODELOPS_FETCH_IMAGE" BASE_IMAGE="$MODELOPS_BASE_IMAGE" \
  CLI_IMAGE="$MODELOPS_CLI_IMAGE" SKOPEO_IMAGE="$MODELOPS_SKOPEO_IMAGE" \
    python3 -c '
import json, os, sys
pipe = json.load(sys.stdin)
evalhub = os.environ.get("EVALHUB_HOST") or ""
domain = os.environ.get("CLUSTER_DOMAIN") or ""
approval = os.environ.get("APPROVAL_URL")
for param in pipe.get("spec", {}).get("params", []):
    name = param.get("name")
    if evalhub and name == "evalhub-url":
        param["default"] = evalhub
    if domain and name == "openshift-console-domain":
        param["default"] = domain
    if name == "approval-api-url":
        param["default"] = approval if approval is not None else param.get("default", "")
    defaults = {
        "pipeline-namespace": os.environ.get("PIPELINE_NAMESPACE_VALUE"),
        "workspace-claim-name": os.environ.get("WORKSPACE_CLAIM"),
        "modelcar-fetch-image": os.environ.get("FETCH_IMAGE"),
        "modelcar-base-image": os.environ.get("BASE_IMAGE"),
        "modelcar-openshift-cli-image": os.environ.get("CLI_IMAGE"),
        "modelcar-skopeo-image": os.environ.get("SKOPEO_IMAGE"),
    }
    if name in defaults and defaults[name]:
        param["default"] = defaults[name]
json.dump(pipe, sys.stdout)
' | oc replace -n "$PIPELINE_NS" -f - >/dev/null
  oc get pipeline.tekton.dev model-intake-promotion -n "$PIPELINE_NS" -o json | \
    EVALHUB_HOST="$evalhub" CLUSTER_DOMAIN="$domain" APPROVAL_URL="$approval" \
    python3 -c '
import json, os, sys
pipe=json.load(sys.stdin)
for param in pipe.get("spec",{}).get("params",[]):
    if os.environ.get("EVALHUB_HOST") and param.get("name")=="evalhub-url": param["default"]=os.environ["EVALHUB_HOST"]
    if os.environ.get("CLUSTER_DOMAIN") and param.get("name")=="openshift-console-domain": param["default"]=os.environ["CLUSTER_DOMAIN"]
    if param.get("name")=="approval-api-url": param["default"]=os.environ.get("APPROVAL_URL","")
json.dump(pipe,sys.stdout)
' | oc replace -n "$PIPELINE_NS" -f - >/dev/null
  [[ -n "$evalhub" ]] && ok "EvalHub host: $evalhub"
  if [[ -n "$approval" ]]; then
    ok "Human approval: $approval"
  else
    ok "Human approval: skipped (empty approval-api-url)"
  fi

  ok "Tasks: $(oc get tasks.tekton.dev -n "$PIPELINE_NS" --no-headers 2>/dev/null | wc -l | tr -d ' ')"
  ok "Pipeline: $(oc get pipeline.tekton.dev -n "$PIPELINE_NS" --no-headers 2>/dev/null | awk '{print $1}')"
  ok "Security gates: same prompt_injection allow/block test via /v1/guardrail/checks"
  ok "  security-scan            = passthrough rails, min-accuracy 0 (baseline)"
  ok "  security-scan-guardrail  = DeBERTa rails, min-accuracy 0.80"
  ok "  openshift-qa-eval        = 5 static OpenShift Q&A, token F1 (edd-demo BYOP)"
  ok "Deploy + scan tasks retry 3 times (registry.access.redhat.com 502 / image pull flakes)"
}

print_summary() {
  local domain intake results s3
  domain="$(oc get ingresses.config/cluster -o jsonpath='{.spec.domain}' 2>/dev/null || true)"
  intake="$(oc get route -n "$PIPELINE_NS" model-intake -o jsonpath='{.spec.host}' 2>/dev/null || true)"
  results="$(oc get route -n "$PIPELINE_NS" benchmark-viewer -o jsonpath='{.spec.host}' 2>/dev/null || true)"
  s3="$(oc get route -n "$S3_NS" s3-ui-route -o jsonpath='{.spec.host}' 2>/dev/null || true)"
  log "Deploy complete"
  [[ -n "$intake"  ]] && ok "Model Intake UI : https://$intake"
  [[ -n "$results" ]] && ok "Results viewer  : https://$results"
  [[ -n "$s3"      ]] && ok "S3 browser      : https://$s3"
  [[ -n "$domain" && "$SKIP_MAAS" -eq 0 ]] && ok "MaaS API        : https://maas.${domain}/maas-api/health"
  if [[ "$AUTO_APPROVE" -eq 0 ]]; then
    ok "Approve runs at : https://${intake:-model-intake}/ (pipeline polls http://model-intake.${PIPELINE_NS}.svc.cluster.local:8080)"
  fi
  ok "Submit a run from the Intake UI, or: oc create -n $PIPELINE_NS -f $ROOT/model_onboarding_pipeline/model-intake-pipeline/pipeline/model-intake-pipelinerun.yaml"
}

# ---------------------------------------------------------------------------
main() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --skip-maas)  SKIP_MAAS=1 ;;
      --skip-build) SKIP_BUILD=1 ;;
      --auto-approve) AUTO_APPROVE=1 ;;
      -h|--help)    usage ;;
      *)            die "unknown argument: $1 (try --help)" ;;
    esac
    shift
  done

  need_oc
  phase_s3
  phase_evalhub
  phase_registry
  if [[ "$SKIP_MAAS" -eq 0 ]]; then
    phase_maas
  else
    log "Phase 4: MaaS skipped (--skip-maas)"
  fi
  phase_results_ui
  phase_intake_ui
  phase_pipeline
  print_summary
}

main "$@"
