# ModelOps

End-to-end LLM onboarding on OpenShift AI. The public intake entry point starts a sandbox run; after verified Quay publication, a dispatcher starts a separate promotion run using the published digest.

## Pipeline flow

1. **Sandbox (`model-intake-pipeline`, namespace `vllm`)** — Fetch the selected Hugging Face or supported URI source into a per-run ModelCar ImageStreamTag, scan compliance and the serving image, assess GPU placement, deploy and run the shared prompt-injection test with and without NeMo Guardrails, optionally run the OWASP LLM 2025 Garak assessment, then tear down the sandbox model.
2. **Publish and hand off** — Publish `quay.io/rh-demos/modelops/<model-name>:<model-version>` and a digest tag, verify the manifest digest, and write an integrity-checked promotion handoff. The ImageStream is an internal build/governance input; publication targets Quay.
3. **Promotion (`model-intake-promotion`, namespace `vllm`)** — The dispatcher automatically creates a child PipelineRun using the digest-qualified Quay reference and the original request parameters. The run performs GPU planning, human approval, staging deployment, GuideLLM benchmarking, registry update, and optional MaaS deployment.

The intake UI includes an optional Garak assessment with selectable profiles: factual reliability, PromptInject, DAN jailbreak, and supplemental profanity. The option is off by default; factual reliability is preselected when enabled. The bounded profiles record their selected probes in the report, and only supported probe evidence counts toward OWASP coverage. Unmeasured risks remain **Not assessed**.

## Deploy

Run from a host logged in to the target OpenShift cluster:

```bash
./deploy-all.sh
# Optional:
./deploy-all.sh --skip-maas
./deploy-all.sh --skip-maas --skip-build
```

The installer reads the Quay `dockerconfigjson` from `~/work/jaysonzhao-secret.yml` by default. Set `MODELOPS_EXPORT_SECRET_FILE` to use another protected local file. The installer applies the secret as `jaysonzhao-pull-secret`; the publishing destination is configured as `quay.io/rh-demos/modelops`. Keep credential files outside the repository.

For an OWASP-enabled request, select the scan and one or more profiles in the intake form, or set `run-garak-owasp: 'true'` and `garak-owasp-profiles: 'factual,promptinject,dan'` on the root PipelineRun. The scan uses the deployed scanner image and writes its selected profiles, summary, HTML report, and manifest to the configured security results bucket. `profanity` is supplemental and does not count toward OWASP Top 10 coverage.

## Implementation skills

See [skills/README.md](skills/README.md) for the feature skills and deployment skills. The three feature skills cover ModelCar build and publication, the sandbox/promotion split, and the optional OWASP assessment.
