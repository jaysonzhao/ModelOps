---
name: update-modelops-garak-benchmarks
description: Maintain ModelOps intake selection, Tekton import, S3 publication, and results viewing for the owasp_llm_top10, avid, intents, quality, and cwe Garak benchmarks.
---

# Maintain ModelOps Garak benchmark reporting

The intake wizard publishes reports for completed evaluations. It defaults to off. Allow each of the five IDs individually and in any combination. Reject an empty enabled selection. Keep the review screen, root PipelineRun parameters and report rows in the same canonical order.

1. Review `model_onboarding_pipeline/garak-benchmarks/README.md` for the provider catalog, source Secret, normalization and immutable S3 output. Preserve the actual provider, evaluation ID and metric values, including zero.
2. Use the root PipelineRun UID and the digest emitted by `prepare-modelcar` to identify the evaluation. Verify the exported EvalHub job against its independent binding and stage the resulting JSON in the protected source prefix before the reporting Task starts.
3. Use `run-garak-benchmarks` and `garak-benchmark-ids` for the root Pipeline. Preserve legacy OWASP run details and report links. Wait for benchmark publication before sandbox teardown when selected.
4. Build the reporter with `model_onboarding_pipeline/garak-benchmarks/install-reporter.sh --build`. Rebuild the results viewer and the intake UI from the same checkout. Keep the reporter and viewer pointed at the same operator-configured security bucket.
5. Update an existing live root Pipeline with `scripts/install_root_pipeline.py`. Run it first without `--apply` to review the resourceVersion-guarded server dry run; it preserves cluster-specific params while adding the benchmark Task and suppressing the legacy scan when benchmark reporting is selected. Add `--apply` only after the server accepts the exact patch.
6. Run the unittest suites in `model-intake-ui/tests`, `garak-benchmarks/tests`, `owasp-scan/tests`, and `results-ui/tests`, all under `model_onboarding_pipeline`. Run `scripts/check_benchmark_roundtrip.py <checkout>` for all 31 selections plus a mixed missing/reported HTTP S3-to-viewer round trip. Verify the default-off form, absent source record, invalid bindings and a measured zero. The viewer and request detail page should open only the appropriate manifest and its verified siblings.

Select `owasp_llm_top10` to report what that benchmark measured. Keep any existing OWASP 2025 control assessments and their historical evidence in their own report format.
