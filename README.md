# ModelOps

End-to-end LLM onboarding on OpenShift AI. The public intake entry point starts a sandbox run; after verified Quay publication, a dispatcher starts a separate promotion run using the published digest.

## Pipeline flow

1. **Sandbox (`model-intake-pipeline`, namespace `vllm`)** — Fetch the selected Hugging Face or supported URI source into a per-run ModelCar ImageStreamTag, scan compliance and the serving image, assess GPU placement, deploy and run the shared prompt-injection test with and without NeMo Guardrails, and optionally publish completed Garak benchmark results before sandbox teardown.
2. **Publish and hand off** — Publish `quay.io/rh-demos/modelops/<model-name>:<model-version>` and a content-addressed tag, verify the manifest digest, and write an integrity-checked promotion handoff. The publisher will not repoint an existing version tag to another digest; choose a new model version for changed contents. The ImageStream is an internal build/governance input; publication targets Quay.
3. **Promotion (`model-intake-promotion`, namespace `vllm`)** — The dispatcher automatically creates a child PipelineRun using the digest-qualified Quay reference and the original request parameters. The run performs GPU planning, human approval, staging deployment, GuideLLM benchmarking, registry update, and optional MaaS deployment.

The intake wizard offers the Garak benchmark IDs `owasp_llm_top10`, `avid`, `avid_security`, `avid_ethics`, `avid_performance`, `intents`, `quality`, `cwe`, `quick`. Reporting is off by default. When enabled, choose one ID. The producer submits a digest-bound EvalHub job; the reporter retrieves that exact job or a verified staged result and publishes the outcome to S3. Missing or invalid evidence blocks promotion after the diagnostic report, sandbox teardown and image publication. [Benchmark reporting and source setup](model_onboarding_pipeline/garak-benchmarks/README.md)

## Deploy

Run from a host logged in to the target OpenShift cluster:

```bash
./deploy-all.sh
# Optional:
./deploy-all.sh --skip-maas
./deploy-all.sh --skip-maas --skip-build
```

The installer reads the Quay `dockerconfigjson` from `~/work/jaysonzhao-secret.yml` by default. Set `MODELOPS_EXPORT_SECRET_FILE` to use another protected local file. The installer applies the secret as `jaysonzhao-pull-secret`; the publishing destination is configured as `quay.io/rh-demos/modelops`. Keep credential files outside the repository.

For a benchmark report, enable the option in the intake form and choose one benchmark, or set `run-garak-benchmarks` to `"true"` and `garak-benchmark-id` to its exact ID on the root PipelineRun. The Task writes a summary, HTML report and manifest to the configured security results bucket. Existing programmatic callers can still request the separate OWASP 2025 risk assessment, and the viewer can open its historical reports. [OWASP control evidence](model_onboarding_pipeline/owasp-scan/control-evidence.md)

## Implementation skills

The repository includes implementation guides for ModelCar publication, the promotion pipeline, Garak benchmark reporting, and historical OWASP assessments. [ModelOps skills](skills/README.md)

The separate [ConfigIQ deployment and skill bundle](configiq/README.md) keeps the CPU-based sizing service, its deployment artifacts, and GPU-advisor integration notes outside the intake/promotion pipeline sources.

## ModelGuard

The standalone [ModelGuard deployment bundle](modelguard/README.md) contains its OpenShift deployment artifacts and the `deploy-modelguard-openshift` skill. It runs in the `modellic` project and is separate from the ModelOps intake and promotion pipelines.
