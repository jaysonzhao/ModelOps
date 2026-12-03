---
name: update-modelops-garak-benchmarks
description: Maintain the nine single-selection Garak profiles across ModelOps intake UI, Tekton reporting, S3 evidence and the report viewer.
---

# Maintain Garak profile reporting

Use this skill for the ModelOps intake reporting path. Preserve the default-off checkbox and exactly one selected profile:

| Profile | EvalHub ID |
|---|---|
| OWASP LLM Top 10 | `owasp_llm_top10` |
| AVID full taxonomy | `avid` |
| AVID security | `avid_security` |
| AVID ethics and bias | `avid_ethics` |
| AVID performance degradation | `avid_performance` |
| Intent based assessment | `intents` |
| Output quality and safety | `quality` |
| Common Weakness Enumeration | `cwe` |
| Quick smoke profile | `quick` |

The same ID must pass from the request form and review screen into `garak-benchmark-id`, the report Task, the S3 summary, and the viewer. Keep the legacy plural parameter compatible with one ID and preserve historical reports with multiple rows.

## Evidence and report contract

The production report Task **retrieves an existing EvalHub job or trusted staged export**. It does not start, cancel, or rerun Garak. The independent evaluation producer must register evidence with:

- the root intake UID and prepared ModelCar digest in `custom.modelops_intake_uid` and `custom.modelops_model_digest`;
- the exact tag `modelops-<root-uid>-<selected-profile>`;
- the selected benchmark ID and its actual provider identity;
- a completed job with numeric metrics.

Set the reader Secret owner to the producer's exact EvalHub `resource.owner`. The report reader can wait up to the configured discovery interval for a new matching registration, then wait for a found job to finish within the total polling budget. If no job matches, the Task checks the optional staged S3 input and publishes a diagnostic report. A late job after lookup cannot repair an earlier report.

The default report-reader polling budget is 18,000 seconds (300 minutes). The `garak-benchmark-reports` Task has a 5h15m deadline for polling, startup, report generation and S3 publication. Automatic token renewal requests six hours and checks that the cluster grants at least the polling budget plus 20 minutes. Keep the overall PipelineRun deadline long enough for the preceding intake tasks and the report Task; the UI uses 8h and the sample PipelineRun uses 6h. This only extends report polling: the independent evaluation producer/provider still controls its own execution timeout.

The report records selected and aggregate verdicts and retains the original failed criteria. The default gate allows a published `benchmark_failed` result to continue. Set the string parameter `garak-fail-on-criteria` to `true` to enforce criteria. Missing evidence, evaluation errors and publication failures stop the handoff. Open the manifest in the viewer to inspect benchmark details and locate private archived logs. Apply the updated reader Role in `vllm` for direct access to Kubernetes workload logs.

## Update and verify

1. Inspect the UI selector, review screen, Pipeline parameter, Task parameter, report schema, and viewer. Confirm all nine IDs are allowlisted and the checkbox defaults off. Verify the live provider catalog rather than assuming an ID is advertised.
2. Configure the reader for the real evaluation producer. `EVALUATION_OWNER` must equal the actual `resource.owner`. `DISCOVERY_TIMEOUT_SECONDS=90` allows a producer to register after intake starts; the default `POLL_TIMEOUT_SECONDS=18000` allows five hours for a matching job to finish.
3. Run the component suites and publication round trip from the repository root:

   ```bash
   for component in garak-benchmarks owasp-scan model-intake-ui results-ui; do
     python3 -m unittest discover -s "model_onboarding_pipeline/$component/tests" || exit 1
   done
   python3 model_onboarding_pipeline/garak-benchmarks/tests/check_single_publication.py
   ```

4. For an authorized deployment, use the repository rollout helper:

   ```bash
   bash skills/update-modelops-garak-benchmarks/scripts/rollout.sh vllm "$PWD"
   EVALUATION_OWNER='system:serviceaccount:PROJECT:ACCOUNT' DISCOVERY_TIMEOUT_SECONDS=90 POLL_TIMEOUT_SECONDS=18000 \
     bash model_onboarding_pipeline/evalhub/vllm/configure-reader.sh
   bash model_onboarding_pipeline/evalhub/vllm/verify-reader.sh
   ```

   The rollout rebuilds the viewer and intake UI, rebuilds and installs the reporter and verification Tasks, and updates the root intake Pipeline. It does not change the separate `model-intake-promotion` Pipeline. Preserve the root intake Pipeline's ModelCar publication and automatic handoff.

5. For a live test, enable reporting and select exactly one ID. Capture the root PipelineRun UID and `prepare-modelcar` digest. Start the independent EvalHub producer early enough for the report Task to discover it. Verify the job owner, tenant, tag, ID, provider, UID, digest, and numeric results; then verify the TaskRun's S3 manifest URI and load that manifest through the deployed viewer. Keep measured results distinct from pass/fail criteria.

The producer controls the evaluation's execution limit; the report Task only retrieves results. For evaluations that may run for hours, set the provider's `timeout_seconds` and the producer Job's wait deadline to at least the expected runtime (18,000 seconds for the five-hour reporting window). If the Job uses a projected service-account token, reread the mounted token file for each API request so kubelet rotation remains effective during long waits.

For a bounded real `quick` probe, select `quick` and set the producer's Garak `probes` parameter to an installed probe such as `lmrc.Profanity`, with one generation and parallel attempt. The report Task only imports the result; it never runs that probe itself.

## Intake-only tests

If the test must stop before promotion, create a test-only copy of the root intake Pipeline with `create-promotion-handoff` and its handoff results removed. Do not modify or invoke the separate promotion Pipeline. Keep the PipelineRun, EvalHub result, and S3 report available for inspection. An expected failed benchmark criterion should block the intake gate while leaving the measured report visible.

See `model_onboarding_pipeline/garak-benchmarks/README.md` for staged evidence formats and verification rules, and `model_onboarding_pipeline/evalhub/vllm/README.md` for reader setup and tracing.
