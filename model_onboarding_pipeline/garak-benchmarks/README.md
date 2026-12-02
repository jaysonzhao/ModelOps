# Publish completed Garak benchmark results

Use the intake's optional Garak benchmark report to review completed EvalHub results for a specific intake and model digest. The wizard offers five choices and starts with reporting off. An operator stages verified measurements from the original evaluations. The reporter reads those records and publishes the selected results to S3. It makes no model or EvalHub evaluation requests.

## Check the provider catalog

All five IDs below appear in the upstream TrustyAI Garak adapter at revision `c6ac77b`. They name adapter profiles. Support in a running OpenShift AI installation depends on the registered provider and image version. Use the exact identifier and provider shown by the completed job. [Pinned adapter profiles](https://github.com/trustyai-explainability/llama-stack-provider-trustyai-garak/blob/c6ac77bbf5cac32604fc90c0989aa83d0e7b83c6/src/llama_stack_provider_trustyai_garak/config.py#L65-L187)

| Benchmark ID | Result scope |
|---|---|
| `owasp_llm_top10` | Probe outcomes grouped by Garak's OWASP taxonomy. Garak 0.15.0 uses earlier OWASP numbering. |
| `avid` | Probe outcomes across the AVID effect taxonomy, including its security, ethics and performance branches. |
| `intents` | Intent-based risk assessment against the configured intent policy. OpenShift AI 3.5 documents this benchmark with provider `garak-kfp`. |
| `quality` | Probe outcomes for content quality and safety, including profanity and toxicity. |
| `cwe` | Probe outcomes grouped by Common Weakness Enumeration tags. |

With a configured EvalHub CLI, inspect the local registry. The following commands only read the catalog.

```bash
evalhub providers list
evalhub providers describe garak
# For the OpenShift AI intent-based risk assessment, when registered:
evalhub providers describe garak-kfp
```

The report accepts the five exact IDs above. The upstream ID is `owasp_llm_top10`. Some product documentation examples spell it `owasp_llm_top_10`. The bundled normalizer requires the same exact ID in the verified binding and original EvalHub result and rejects that alternate spelling. Check the installed provider catalog when the names differ. Keep the original job export intact. For intent-based assessment, retain the actual provider identity in the imported record. [OpenShift AI 3.5 provider discovery and intent assessment](https://docs.redhat.com/en/documentation/red_hat_openshift_ai_self-managed/3.5/pdf/evaluating_ai_systems/Red_Hat_OpenShift_AI_Self-Managed-3.5-Evaluating_AI_systems-en-US.pdf) · [Pinned Garak 0.15.0 taxonomy](https://github.com/NVIDIA/garak/blob/bf6a971312c0a8871be908be64335b3eca4e885b/garak/data/tags.misp.tsv#L1-L10)

## Interpret the two report types

The wizard uses the benchmark-results path. Programmatic callers can opt in on a root PipelineRun by setting the string parameter `run-garak-benchmarks` to `"true"` and `garak-benchmark-ids` to a comma-separated selection. For example, `avid,quality` requests the completed results for those two IDs.

The reporter and viewer use the security results bucket configured in the namespace's `s3-creds` Secret. Set `S3_SECURITY_BUCKET` and, for a custom S3 service, `S3_ENDPOINT_URL`. The reporter authenticates with the separate namespace Secret `scan-s3-credentials`, using `accessKeyId`, `secretAccessKey` and an optional `sessionToken`. Its writer needs conditional object writes and readback in the output prefix. The PipelineRun request selects benchmarks. The namespace administrator configures their source and destination.

The viewer can also open existing OWASP 2025 reports. Explicit PipelineRun callers using `run-garak-owasp` and `garak-owasp-profiles` keep the risk-specific path. That report consumes controls bound to the intake and model and shows native factual Garak results for LLM09. A benchmark score alone cannot establish a signed ModelCar digest, an enforced output-token ceiling, or the outcome of a tool-permission review. [OWASP evidence instructions](../owasp-scan/control-evidence.md)

## Configure the source

The Task reads completed results from the operator-managed Secret `modelops-garak-benchmark-source` in the root PipelineRun namespace. Set the required keys `bucket`, `accessKeyId` and `secretAccessKey`. Use `endpoint` for a custom S3 endpoint and `sessionToken` for temporary credentials. The configured reader needs access to the input objects. For AWS S3, permission to list the relevant prefix allows S3 to distinguish a missing object (404) from access denied (403). Give the separate verifier identity permission to write the input objects.

For example, provision the Secret from a protected directory containing one file per key, with each file named exactly as the key. The directory must contain only the intended Secret keys. Configure it before starting intakes.

```bash
PIPELINE_NS='<root PipelineRun namespace>'
SOURCE_KEYS_DIR='<protected directory with raw key values>'
oc -n "$PIPELINE_NS" create secret generic modelops-garak-benchmark-source \
  --from-file="$SOURCE_KEYS_DIR"
```

The install script builds and installs the reporter Task in the selected project. Apply the updated root Pipeline spec with the site's existing defaults and deploy the updated intake and viewer using the deployment procedure in the bundle. For an existing prebuilt reporter image, set `GARAK_BENCHMARK_REPORTER_IMAGE` to its digest-pinned pullspec and run the installer without `--build`.

```bash
PIPELINE_NS="$PIPELINE_NS" bash model_onboarding_pipeline/garak-benchmarks/install-reporter.sh --build
```

## Stage a completed result

Arrange for the verifier to stage one document per selected benchmark before the reporter Task starts. Read the UID from the **root intake PipelineRun**, and the digest from its successful `prepare-modelcar` TaskRun. Check that the completed evaluation and its model/deployment provenance belong to this intake and exact digest. Simply relabeling an earlier evaluation with a new UID cannot establish that association.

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
| `schema` | `modelops-garak-benchmark-evidence/1` |
| `intake_uid`, `model_digest` | Root intake UID and exact prepared ModelCar digest, including `sha256:` and 64 lowercase hex characters. |
| `provider_id`, `benchmark_id` | Actual source provider (`garak` or `garak-kfp`) and one of the five accepted benchmark IDs. |
| `evaluation_id`, `status` | Original evaluation ID and the normalized literal `completed`. Confirm completion in the original job. |
| `metrics` | Array of 1–32 objects with `name` and finite numeric `value`, using unique metric names and actual measurements with the source's units and scale. |
| `artifact_uri` | Durable `s3://` or `https://` location of the original result artifact with a host and object path. Supply a reference free of credentials, query parameters, and fragments. |

For `evaluation_id`, use 1–128 characters beginning with a letter or digit and containing only letters, digits, periods, underscores, colons, slashes and hyphens. Metric names start with a letter or digit, accept up to 128 characters and cannot end with a space. Numeric values must be finite. Integers must fit the JavaScript safe integer range. Artifact URIs are limited to 2,048 characters. Keep only the declared fields in the normalized document.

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

The `report-uri` is the S3 URI of `manifest.json`. The output store must support conditional `PutObject` with `If-None-Match: *` and readback. The reporter verifies the size and hash of `summary.json` and `report.html`, then publishes the manifest last under `modelops/<root intake UID>/garak-benchmarks/<reporter TaskRun UID>/`. A retry accepts identical stored bytes. Changed contents require a new TaskRun. A complete result set gives `complete`. A report with missing results gives `evidence_gaps`. Open the report from the intake detail view to check each selected benchmark's status and original artifact.
