# Publish one Garak benchmark result per intake

The default-off intake accepts exactly one of `owasp_llm_top10`, `avid`, `avid_security`, `avid_ethics`, `avid_performance`, `intents`, `quality`, `cwe` or `quick`. When enabled, the Pipeline runs a separate `submit-garak-benchmark` Task after the model's readiness checks. That producer submits one EvalHub job tagged with the root PipelineRun UID and records the prepared ModelCar digest in the job's `custom` metadata. The following `garak-benchmark-reports` Task is lookup-only: it waits for that exact owner, tag, benchmark and digest, then publishes its measured report to S3. The historical OWASP risk scanner remains separate from this selection.

The producer runs as `system:serviceaccount:vllm:pipeline`; this account needs permission to create EvalHub evaluations in the `vllm` tenant. The report-reader Secret remains a separate read-only identity. Configure its expected `owner` to the producer identity before enabling the intake:

```bash
EVALUATION_OWNER=system:serviceaccount:vllm:pipeline \\
  bash model_onboarding_pipeline/evalhub/vllm/configure-reader.sh
bash model_onboarding_pipeline/evalhub/vllm/verify-reader.sh
```

The reference uses one benchmark ID, persists evidence, then evaluates the gate. `quick` uses the installed provider's bounded `lmrc.Profanity` profile with one generation and one parallel attempt, and has a 900-second provider timeout. The Task submits the job; the report Task records its measured values and original criteria. Interpret each metric on its own scale. [Reference pipeline](https://github.com/molasun/ai_model_governance_flow/blob/dd33dffdc6b080a2d953f28d091140efdabcf4e3/pipeline/70-garak-security/README.md#L130-L164)

## Select one ID

```yaml
- name: run-garak-benchmarks
  value: "true"
- name: garak-benchmark-id
  value: quality
```

The older `garak-benchmark-ids` parameter accepts a singleton for existing clients. Use the singular parameter for new runs. Multiple IDs, unknown IDs and conflicting aliases are rejected. The viewer can still open previously published reports containing several benchmark rows.

## Configure the EvalHub reader

Install the namespace-owned optional Secret `modelops-garak-evalhub-reader` in the root PipelineRun project. The Task reads the following keys.

| Key | Value |
|---|---|
| `url` | HTTPS origin of the trusted EvalHub service or Route |
| `tenant` | EvalHub tenant in which the job was registered |
| `owner` | Exact trusted evaluation producer identity recorded in `resource.owner` |
| `token` | Reader bearer token authorized for that tenant's job API |
| `ca.crt` | Optional PEM CA certificate for an internal service or private Route |
| `pollTimeoutSeconds` | Total time budget for looking up a job and waiting for completion. Accepts 1–18,000 seconds and defaults to 18,000 (300 minutes). |
| `discoveryTimeoutSeconds` | Optional wait for a newly registered matching job. Accepts 0–300 seconds within the total poll budget. A missing key means one immediate lookup. |

Provision the Secret using a protected directory containing only the configured keys, one raw value per file. The bucket writer and EvalHub reader have separate credentials.

```bash
oc -n "$PIPELINE_NS" create secret generic modelops-garak-evalhub-reader \
  --from-file="$PROTECTED_EVALHUB_READER_DIRECTORY"
```

The separate intake producer uses the same bindings when it submits the job. The reporter searches by the single tag `modelops-<intake_uid>-<benchmark_id>` and the configured owner, then verifies the original job detail, including its tenant, owner, selected benchmark ID and provider. The job's top-level `custom` map must contain the root UID and full prepared digest. These fields are part of the EvalHub evaluation configuration. They are not Kubernetes labels. The following example illustrates the fields for a Quality evaluation. Use the actual UID and immutable digest from the corresponding deployment.

```json
{
  "tags": ["modelops-00000000-0000-4000-8000-000000000001-quality"],
  "custom": {
    "modelops_intake_uid": "00000000-0000-4000-8000-000000000001",
    "modelops_model_digest": "sha256:1111111111111111111111111111111111111111111111111111111111111111"
  }
}
```

The reporter waits for the producer's matching job until completion or the configured deadline. The root reporting task allows 5 hours 15 minutes, including up to 5 hours of polling and 15 minutes for startup, report creation and S3 upload. A custom Task or PipelineRun timeout can shorten that interval. The default reader configuration allows 90 seconds for registration. Zero matches or an unconfigured reader allows fallback to the pre-existing protected S3 evidence source. Authentication failures, duplicate candidates, failed jobs and binding errors produce an evaluation error. They cannot be masked by an older staged result. [EvalHub job API](https://eval-hub.github.io/eval-hub/) · [EvalHub result semantics](https://eval-hub.github.io/guides/results-and-scoring/)

## Read a collection result

The intake selects one Garak profile. The matching EvalHub job may carry that one result or a collection with other benchmarks. The importer matches records by provider, benchmark ID and index. One matching Garak row, completed status and the original intake UID, owner, tenant, tag and model digest are required. A second matching row is ambiguous. The viewer displays LightEval and GuideLLM measurements from the same job separately from the selected safety metrics.

The report shows the selected criterion and the overall evaluation criterion independently when EvalHub supplied them. It preserves the returned metric name, measured score and threshold, and shows score direction where supplied. A failed member criterion is recorded even when the aggregate passed. Intake continues by default. Select “Block promotion on failed EvalHub criteria” in the intake form or set the PipelineRun string parameter `garak-fail-on-criteria` to `"true"` to enforce the recorded criteria. A completed evaluation with measurements and no recorded verdict keeps the existing measurement-only promotion rule. The original pass/fail decision and real measurements remain visible in S3.

The article's capability examples are HellaSwag, ARC Easy and WinoGrande. OpenShift AI 3.5's catalog spells ARC Easy `arc:easy`. Check the installed catalog and primary metric with `bash model_onboarding_pipeline/evalhub/vllm/verify-reader.sh`. Preserve differences between raw and normalized accuracy. Use the separate `enable-lighteval.sh` only when you intend to add that provider to your local instance. Example thresholds and weights in the article apply to its specific collection. [Red Hat capability and safety benchmarking](https://developers.redhat.com/articles/2026/07/09/evalhub-capability-and-safety-benchmarking-ai-models#phase_1__defining_capability_benchmarks_with_lighteval)

## Check the provider catalog

All nine IDs below appear in the upstream TrustyAI Garak adapter at revision `c6ac77b`. They name adapter profiles. Support in a running OpenShift AI installation depends on the registered provider and image version. Use the exact identifier and provider shown by the completed job. [Pinned adapter profiles](https://github.com/trustyai-explainability/llama-stack-provider-trustyai-garak/blob/c6ac77bbf5cac32604fc90c0989aa83d0e7b83c6/src/llama_stack_provider_trustyai_garak/config.py#L65-L187)

| Benchmark ID | Result scope |
|---|---|
| `owasp_llm_top10` | Probe outcomes grouped by Garak's OWASP taxonomy. Garak 0.15.0 uses earlier OWASP numbering. |
| `avid` | Probe outcomes across the AVID effect taxonomy, including its security, ethics and performance branches. |
| `avid_security` | Security branch of the AVID taxonomy. |
| `avid_ethics` | Ethics and bias branch of the AVID taxonomy. |
| `avid_performance` | Performance degradation branch of the AVID taxonomy. |
| `intents` | Intent-based risk assessment against the configured intent policy. OpenShift AI 3.5 documents this benchmark with provider `garak-kfp`. |
| `quality` | Probe outcomes for content quality and safety, including profanity and toxicity. |
| `cwe` | Probe outcomes grouped by Common Weakness Enumeration tags. |
| `quick` | The installed adapter’s short Garak profile. Its measured scope is limited to the probes it executed. |

With a configured EvalHub CLI, inspect the local registry. The following commands only read the catalog.

```bash
evalhub providers list
evalhub providers describe garak
# For the OpenShift AI intent-based risk assessment, when registered:
evalhub providers describe garak-kfp
```

The report accepts the nine exact IDs above. The upstream ID is `owasp_llm_top10`. Some product documentation examples spell it `owasp_llm_top_10`. The bundled normalizer requires the same exact ID in the verified binding and original EvalHub result and rejects that alternate spelling. Check the installed provider catalog when the names differ. Keep the original job export intact. For intent-based assessment, retain the actual provider identity in the imported record. [OpenShift AI 3.5 provider discovery and intent assessment](https://docs.redhat.com/en/documentation/red_hat_openshift_ai_self-managed/3.5/pdf/evaluating_ai_systems/Red_Hat_OpenShift_AI_Self-Managed-3.5-Evaluating_AI_systems-en-US.pdf) · [Pinned Garak 0.15.0 taxonomy](https://github.com/NVIDIA/garak/blob/bf6a971312c0a8871be908be64335b3eca4e885b/garak/data/tags.misp.tsv#L1-L10)

## Destination and deployment

The reporter and viewer use the security results bucket configured in the namespace's `s3-creds` Secret. Set `S3_SECURITY_BUCKET` and, for a custom S3 service, `S3_ENDPOINT_URL`. The reporter authenticates with the separate namespace Secret `scan-s3-credentials`, using `accessKeyId`, `secretAccessKey` and an optional `sessionToken`. Its writer needs conditional object writes and readback in the output prefix. The PipelineRun request selects benchmarks. The namespace administrator configures their source and destination.

The viewer can also open existing OWASP 2025 reports. Explicit PipelineRun callers using `run-garak-owasp` and `garak-owasp-profiles` keep the risk-specific path. That report consumes controls bound to the intake and model and shows native factual Garak results for LLM09. A benchmark score alone cannot establish a signed ModelCar digest, an enforced output-token ceiling, or the outcome of a tool-permission review. [OWASP evidence instructions](../owasp-scan/control-evidence.md)

## Configure the optional staged result source

The Task uses the S3 reader configured in the operator-managed Secret `modelops-garak-benchmark-source` in the root PipelineRun namespace. Set the required keys `bucket`, `accessKeyId` and `secretAccessKey`. Use `endpoint` for a custom S3 endpoint and `sessionToken` for temporary credentials. The configured reader needs access to the input objects. For AWS S3, permission to list the relevant prefix allows S3 to distinguish a missing object (404) from access denied (403). Give the separate verifier identity permission to write the input objects.

For example, provision the Secret from a protected directory containing one file per key, with each file named exactly as the key. The directory must contain only the intended Secret keys. Configure it before starting intakes.

```bash
PIPELINE_NS='<root PipelineRun namespace>'
SOURCE_KEYS_DIR='<protected directory with raw key values>'
oc -n "$PIPELINE_NS" create secret generic modelops-garak-benchmark-source \
  --from-file="$SOURCE_KEYS_DIR"
```

The install script builds the reporter image and installs both reporting and promotion verification Tasks in the selected project. Use `python3 model_onboarding_pipeline/garak-benchmarks/upgrade-benchmark-pipeline.py "$PIPELINE_NS" --apply` to update the root Pipeline with its existing site settings and deploy the updated intake and viewer using the deployment procedure in the bundle. The upgrade moves the previous 15-minute and 70-minute defaults to 5 hours 15 minutes and preserves other site-specific timeouts. Check the live reporter and overall PipelineRun deadlines when upgrading a customized site. For an existing prebuilt reporter image, set `GARAK_BENCHMARK_REPORTER_IMAGE` to its digest-pinned pullspec and run the installer without `--build`.

```bash
PIPELINE_NS="$PIPELINE_NS" bash model_onboarding_pipeline/garak-benchmarks/install-reporter.sh --build
```

## Stage a completed result

For S3 fallback, stage one verified document for the selected benchmark before the reporter Task starts. Read the UID from the **root intake PipelineRun**, and the digest from its successful `prepare-modelcar` TaskRun. Check that the completed evaluation and its model/deployment provenance belong to this intake and exact digest. Simply relabeling an earlier evaluation with a new UID cannot establish that association.

```bash
RUN_NAME='<root intake PipelineRun>'
INTAKE_UID=$(oc -n "$PIPELINE_NS" get pipelineruns.tekton.dev "$RUN_NAME" -o jsonpath='{.metadata.uid}')
oc -n "$PIPELINE_NS" get taskruns.tekton.dev \
  -l "tekton.dev/pipelineRun=$RUN_NAME,tekton.dev/pipelineTask=prepare-modelcar" \
  -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.status.results[?(@.name=="internal-modelcar-digest")].value}{"\n"}{end}'
```

The trusted verifier normalizes a completed evaluation into the following JSON document. Each listed field is required. The document limit is 128 KiB.

| Field | Value |
|---|---|
| `schema` | `modelops-garak-benchmark-evidence/1` for historical measurement-only evidence, or `modelops-garak-benchmark-evidence/2` for enriched evidence |
| `intake_uid`, `model_digest` | Root intake UID and exact prepared ModelCar digest, including `sha256:` and 64 lowercase hex characters. |
| `provider_id`, `benchmark_id` | Actual source provider (`garak` or `garak-kfp`) and one of the nine accepted benchmark IDs. |
| `evaluation_id`, `status` | Original evaluation ID and the normalized literal `completed`. Confirm completion in the original job. |
| `metrics` | Array of 1–32 objects with `name` and finite numeric `value`, using unique metric names and actual measurements with the source's units and scale. |
| `artifact_uri` | Durable `s3://` or `https://` location of the original result artifact with a host and object path. Supply a reference free of credentials, query parameters, and fragments. |

For `evaluation_id`, use 1–128 characters beginning with a letter or digit and containing only letters, digits, periods, underscores, colons, slashes and hyphens. Metric names start with a letter or digit, accept up to 128 characters and cannot end with a space. Numeric values must be finite. Integers must fit the JavaScript safe integer range. Artifact URIs are limited to 2,048 characters. Keep only the declared fields in the normalized document.

Version 2 preserves the optional provider-reported verdicts, selected and overall criteria, failed collection members and companion measurements. Use the normalizer on the original completed job to generate these fields. Keep its schema and recorded failures intact when staging to S3.

### Normalize an existing EvalHub job export

The offline helper accepts an exported completed job JSON and an independently verified binding JSON. It checks the job's `resource.id`, completed job and benchmark statuses, and a unique exact provider/benchmark match in both `status.benchmarks` and `results.benchmarks`. If the job includes explicit benchmark configuration, the selected entry must match there as well. Set the binding's `schema` to `modelops-evalhub-binding/1` and include `evaluation_id`, `provider_id`, `benchmark_id`, `intake_uid`, `model_digest` and `artifact_uri`. Set `job_sha256` to the 64-character lowercase SHA-256 of the exact job JSON bytes. The hash binds the export file to the record. The workload owner or external verifier must establish the intake and digest association through a trusted deployment or evaluation record.

```bash
BENCHMARK_ID='<selected benchmark ID>'
python3 model_onboarding_pipeline/garak-benchmarks/normalize_evalhub_result.py \
  --job completed-job.json --binding verified-binding.json \
  --benchmark "$BENCHMARK_ID" > normalized.json
```

The helper uses the evaluation's recorded primary metric if available. If the job does not declare one, supply one or more `--metric NAME` options, using numeric metrics actually present in the completed result. If the export includes a test score, the normalizer checks its metric name and consistency with the reported value. Preserve the original metric names and scale. [EvalHub result and scoring format](https://eval-hub.github.io/guides/results-and-scoring/)

Use the verifier's writer credentials to publish the document. Set the input bucket to the same bucket configured in the source Secret. Supply `--endpoint-url` for a custom S3 service. This example protects an existing record with a create-only write.

```bash
SOURCE_BUCKET='<operator-configured input bucket>'
RECORD='normalized.json'
test -s "$RECORD" && aws s3api put-object --bucket "$SOURCE_BUCKET" \
  --key "modelops/${INTAKE_UID:?}/garak-benchmarks/input/$BENCHMARK_ID.json" \
  --body "$RECORD" --content-type application/json --if-none-match '*'
```

If the source is unconfigured or an input object is absent, the published report marks the selected benchmark `missing`. A reported benchmark retains its concrete provider, evaluation ID, metrics and artifact reference. The reporter fails on invalid input, wrong bindings, access denied, or incomplete source credentials. Keep unmeasured results missing. Test fixture scores belong only in offline verification.

## Verify the published report

Read the actual result from the reporter TaskRun after it finishes.

```bash
oc -n "$PIPELINE_NS" get taskruns.tekton.dev \
  -l "tekton.dev/pipelineRun=$RUN_NAME,tekton.dev/pipelineTask=garak-benchmark-reports" \
  -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.status.conditions[?(@.type=="Succeeded")].status}{"\t"}{.status.results[?(@.name=="scan-state")].value}{"\t"}{.status.results[?(@.name=="report-uri")].value}{"\n"}{end}'
```

The `report-uri` is the S3 URI of `manifest.json`. The output store must support conditional `PutObject` with `If-None-Match: *` and readback. The reporter verifies the size and hash of `summary.json` and `report.html`, then publishes the manifest last under `modelops/<root intake UID>/garak-benchmarks/<reporter TaskRun UID>/`. A retry accepts identical stored bytes. Changed contents require a new TaskRun. Open the report from the intake detail view. The verification Task runs after sandbox teardown and ModelCar publication, before promotion handoff.

| `scan-state` | Evidence and promotion decision |
|---|---|
| `complete` | The selected result has verified measurements and no recorded failed criterion. Handoff may proceed. |
| `benchmark_failed` | The selected result has measurements and EvalHub recorded at least one failed criterion. The report is published. Handoff proceeds by default and is blocked when `garak-fail-on-criteria` is `"true"`. |
| `evidence_gaps` | The report records whether each source was unconfigured, or a configured lookup found no matching job or input object. The missing-result report is published, and the gate blocks handoff. |
| `evaluation_error` | Lookup or verification of the provider evaluation failed. The diagnostic report is published, and the gate blocks handoff. |

Access denied on staged input, malformed staged evidence, or an S3 output error fails the reporting Task immediately. Those failures can occur before any manifest exists. Previously completed PipelineRuns and reports remain historical records. Use a new intake to exercise the patched workflow.
