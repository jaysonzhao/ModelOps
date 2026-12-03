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

The intake Pipeline has two distinct EvalHub Tasks. `submit-garak-benchmark` is the producer: it submits one selected evaluation while the intake model is deployed. `garak-benchmark-reports` remains read-only and retrieves that exact job or a trusted staged export. The producer binds the job with:

- the root intake UID and prepared ModelCar digest in `custom.modelops_intake_uid` and `custom.modelops_model_digest`;
- the exact tag `modelops-<root-uid>-<selected-profile>`;
- the selected benchmark ID and its actual provider identity;
- a completed job with numeric metrics.

Set the reader Secret owner to `system:serviceaccount:vllm:pipeline`, the producer's EvalHub `resource.owner`. The report reader waits for the exact job to finish within the total polling budget. If no job matches, the Task checks the optional staged S3 input and publishes a diagnostic report. A late job after lookup cannot repair an earlier report.

The default report-reader polling budget is 18,000 seconds (300 minutes). The `garak-benchmark-reports` Task has a 5h15m deadline for polling, startup, report generation and S3 publication. Automatic token renewal requests six hours and checks that the cluster grants at least the polling budget plus 20 minutes. Keep the overall PipelineRun deadline long enough for the preceding intake tasks and the report Task; the UI uses 8h and the sample PipelineRun uses 6h. EvalHub executes jobs asynchronously; `quick` has a provider timeout of 900 seconds.

The report records selected and aggregate verdicts and retains the original failed criteria. The default gate allows a published `benchmark_failed` result to continue. Set the string parameter `garak-fail-on-criteria` to `true` to enforce criteria. Missing evidence, evaluation errors and publication failures stop the handoff. Open the manifest in the viewer to inspect benchmark details and locate private archived logs. Apply the updated reader Role in `vllm` for direct access to Kubernetes workload logs.

## Update and verify

1. Inspect the UI selector, review screen, Pipeline parameters, producer and reporter Task parameters, report schema, and viewer. Confirm all nine IDs are allowlisted, the opt-in defaults off, and exactly one ID is selected. Verify the live provider catalog rather than assuming an ID is advertised.
2. Verify that the pipeline service account can create EvalHub evaluations. Configure the reader owner as `system:serviceaccount:vllm:pipeline`; the installer configures this identity. `POLL_TIMEOUT_SECONDS=18000` allows five hours for the submitted job to finish.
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
   ```

   The rollout rebuilds the viewer and intake UI, installs the producer, reporter and verification Tasks, configures the read-only reader for `system:serviceaccount:vllm:pipeline`, and updates the root intake Pipeline. It does not change the separate `model-intake-promotion` Pipeline. Preserve the root intake Pipeline's ModelCar publication and automatic handoff.

5. Confirm the submitter Task maps both Pipeline aliases into `BENCHMARK_ID` and `BENCHMARK_IDS`, including an empty legacy value; regression-test the empty-variable case so submission cannot fail with `KeyError: BENCHMARK_IDS`.
6. For a live test, enable reporting and select exactly one ID. Capture the root PipelineRun UID and `prepare-modelcar` digest. Verify the submitted job owner, tenant, tag, ID, provider, UID and digest; then verify its numeric results, the report Task's S3 manifest URI and the published report through the deployed viewer. Keep measured results distinct from pass/fail criteria.

The producer Task only registers the evaluation; EvalHub runs it asynchronously. The report Task waits up to five hours. For `quick`, use the proven bounded configuration: one generation, one parallel attempt, `lmrc.Profanity`, and a 900-second provider timeout. The producer rereads the projected service-account token for each API request so kubelet rotation remains effective.

## Intake-only tests

If the test must stop before promotion, create a test-only copy of the root intake Pipeline with `create-promotion-handoff` and its handoff results removed. Do not modify or invoke the separate promotion Pipeline. Keep the PipelineRun, EvalHub result, and S3 report available for inspection. With the default `garak-fail-on-criteria=false`, verify a measured report with failed criteria remains visible and does not block; separately set it to `true` to verify the fail-closed criteria path. Missing, invalid, or failed EvalHub evidence must still block handoff.

See `model_onboarding_pipeline/garak-benchmarks/README.md` for staged evidence formats and verification rules, and `model_onboarding_pipeline/evalhub/vllm/README.md` for reader setup and tracing.
