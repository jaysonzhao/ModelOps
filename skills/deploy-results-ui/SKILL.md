---
name: deploy-results-ui
description: Deploys the ModelOps Results Viewer (Flask) for Garak security scans and GuideLLM / lm-eval benchmarks. The app lists result files from MinIO and renders summaries. Use when setting up result visualization for model onboarding.
compatibility: Requires oc CLI, OpenShift cluster, and S3 storage already deployed (configure-s3-storage).
---

# Deploy Results UI

Deploys a Flask web application that reads pipeline artifacts from MinIO and renders:

- A landing page listing Garak, NeMo Guardrails, and GuideLLM result files (no `?file=` required)
- Garak security-scan summaries (`security-scan-results`)
- Manifest-verified reports for the current `owasp_llm_top10`, `avid`, `avid_security`, `avid_ethics`, `avid_performance`, `intents`, `quality`, `cwe`, `quick` benchmark choices, including the selected ID, EvalHub provider/job, measured values, criteria, original evaluation attribution and diagnostic state
- Garak benchmark detail views with archived producer/sidecar logs when available; a `partial` archive indicates one or more container streams were captured before termination
- Historical OWASP 2025 risk reports for older direct PipelineRun callers
- NeMo Guardrails prompt_injection reports (`security-scan-results`)
- OpenShift domain Q&A token-F1 reports (`benchmark-results`)
- GuideLLM YAML summaries (`benchmark-results`)
- NeMo Guardrails EvalHub summaries (`*_guardrail_eval/guardrail_eval.summary.json`)
- GuideLLM benchmark summaries (`benchmark-results`)
- lm-eval quality tables when those files are present

## Prerequisites

S3 storage must be deployed. The viewer reads `benchmark-results` and `security-scan-results`.

## Deploy

Build from this repo (same pattern as the Model Intake UI), then apply:

```bash
oc new-build --binary --strategy=docker --name=benchmark-viewer -n vllm --to=benchmark-viewer:latest
oc start-build benchmark-viewer -n vllm --from-dir=model_onboarding_pipeline/results-ui --follow
oc apply -n vllm -f model_onboarding_pipeline/results-ui/deployment.yaml
oc rollout restart deployment/benchmark-viewer -n vllm
oc rollout status deployment/benchmark-viewer -n vllm --timeout=180s
```

The Deployment uses the mutable `:latest` ImageStream tag without an automatic image trigger. Restart it after each build so the new image is pulled; a Ready status from the previous ReplicaSet does not prove the new viewer code is running. `deploy-all.sh` already performs this restart.

`./deploy-all.sh` does this in phase 5.

## Access

```bash
BENCHMARK_ROUTE=$(oc get route benchmark-viewer -n vllm -o jsonpath='{.spec.host}')
echo "Results Viewer: https://$BENCHMARK_ROUTE"
```

Open the Route URL. You should see cards for Garak scans and GuideLLM benchmarks. Click **Open** on a card to view metrics. Benchmark report artifacts are accepted only from a committed manifest and its hash-verified siblings in the configured security bucket.

Direct links (also written onto the Model Registry entry) look like:

```
https://$BENCHMARK_ROUTE/?file=20260909_023642_granite-2b-results.yaml&bucket=benchmark-results
https://$BENCHMARK_ROUTE/?file=20260909_023202_security_scan/scan_results.summary.json&bucket=security-scan-results
```

## Verification

After the relevant pipeline tasks complete (`security-scan`, optional Garak producer/reporter, and `upload-guide-llm-results`):

1. The home page lists both result types.
2. A GuideLLM card shows tokens/sec, TTFT, and ITL.
3. A Garak card shows pass/fail, overall attack-success rate, per-profile ASR (`quality`, `avid_security`, `cwe`), and per-probe rows.
4. A selected benchmark report displays the selected ID, source provider, evaluation ID, measured metrics, original artifact URI and benchmark details. A missing or invalid evaluation shows a diagnostic state without synthetic scores.

## Gotchas

- The previous quay.io image only understood legacy GuideLLM YAML (`benchmarks[].metrics.*.total`). The pipeline now writes a flat EvalHub summary; the in-repo image handles that format.
- Prompt-injection summaries are stored as `*_security_scan/scan_results.summary.json` (without rails) and `*_guardrail_eval/guardrail_eval.summary.json` (with rails). The viewer must classify by `fileType` / `nemo_config` / `overall_accuracy`, not the `_security_scan` path — otherwise it treats string benchmark IDs as Garak objects and raises `'str' object has no attribute 'get'`.
- Garak reports live in `security-scan-results`, not `benchmark-results`. The viewer secret must include `S3_SECURITY_BUCKET`.
- Intake `quick` uses the bounded `lmrc.Profanity` profile with one generation, one parallel attempt and a 900-second provider timeout. Older provider builds may use a different quick profile; verify the actual job's probe and numeric measurements before treating completion as a valid result.
- Garak details may show a partial log archive when the EvalHub pod was still running during collection. Inspect the manifest's stream list and issues; do not describe a partial archive as a complete transcript.
- lm-eval upload is disabled by default. Re-enable those pipeline tasks to see lm-eval tables.
