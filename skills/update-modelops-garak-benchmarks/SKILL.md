---
name: update-modelops-garak-benchmarks
description: Maintain ModelOps intake selection, Tekton import, S3 publication, and results viewing for the owasp_llm_top10, avid, intents, quality, and cwe Garak benchmarks.
---

# Maintain single-benchmark reporting

Keep benchmark reporting off by default. An enabled intake accepts exactly one of `owasp_llm_top10`, `avid`, `intents`, `quality` and `cwe`. All five follow the same retrieval, publication and promotion rules.

1. Keep the intake form, review screen, root `garak-benchmark-id`, Task input and report ID aligned. Support an old `garak-benchmark-ids` parameter carrying one ID. Historical reports may still contain several rows.
2. Follow `model_onboarding_pipeline/garak-benchmarks/README.md` to match an existing EvalHub job or a verified staged record to the intake UID and prepared ModelCar digest.
3. Build and install the updated reporter and verification Tasks. Rebuild the viewer and intake UI from the same checkout.
4. From the repository root, use `python3 model_onboarding_pipeline/garak-benchmarks/upgrade-benchmark-pipeline.py <namespace>` for a server dry run. Add `--apply` for an authorized upgrade.
5. Run the four test suites in `model-intake-ui/tests`, `garak-benchmarks/tests`, `owasp-scan/tests` and `results-ui/tests`. Run `model_onboarding_pipeline/garak-benchmarks/tests/check_single_publication.py` with the local HTTP S3 test dependency.
6. Compare the selected ID against the published row, job ID, source and metric. A missing or errored result publishes a diagnostic and blocks handoff after cleanup. The S3 manifest is written last. Errors preventing verified publication fail the reporting Task.
