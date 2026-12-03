# Connect the ModelOps intake in vllm to EvalHub

Start here if an intake reports that the EvalHub reader and staged-result source are unconfigured. The attached example is a Ready, multi-tenant instance in `ai-eval-demo`. Its jobs and PostgreSQL data belong to that instance. This installation gives the `vllm` intake its own EvalHub endpoint and database. A fresh database starts with zero evaluations.

## 1. Install in the intake project

Use a terminal logged into the target OpenShift cluster. You need Bash, `oc`, Python 3 and OpenSSL. The project `vllm` must exist. The cluster must serve the EvalHub v1 API through the TrustyAI operator. Check the context, storage and existing instances before making changes. Tekton v1 is needed for the intake and execution check.

```bash
oc whoami --show-server
oc get evalhubs.trustyai.opendatahub.io -A
oc get storageclass
bash install.sh
```

Run the commands from this directory. For a new instance, the installer creates a dedicated PostgreSQL 16 Deployment, Service and 8 Gi RWO PVC in `vllm`, generates the database credential, and waits for PostgreSQL and EvalHub readiness. Set `storageClassName` in `postgres.yaml` before first installation if necessary. The three providers, collection and MLflow URI come from the attachment. Update `evalhub.yaml` before installation if your MLflow endpoint differs. Keep the existing shared instance for other consumers. The installer also recognizes a compatible, independently managed `vllm/evalhub` and checks its Garak readiness.

## 2. Connect the existing report Task

Set the **owner of the evaluations** to the identity recorded by EvalHub in the original job's `resource.owner`. A service-account owner typically looks like `system:serviceaccount:PROJECT:ACCOUNT`. If the instance is empty and you are validating the installation first, use the exact smoke-test owner shown below. Reconfigure it for your real evaluation producer before starting a model intake.

```bash
# This owner is correct for the optional execution check in step 3.
export EVALUATION_OWNER='system:serviceaccount:modelops-evalhub-clients:evalhub-garak-smoke'
bash configure-reader.sh
bash verify-reader.sh
```

Setup creates the `modelops-evalhub-clients` project when needed. A RoleBinding in `vllm` grants its dedicated reader account `get` and `list` on EvalHub evaluations and providers. Placing this identity in the client project avoids the operator's default admin grant to service accounts in the single-tenant server's project. Setup checks the issued token's actual permissions and lifetime before writing the Secret.

The report Task consumes `vllm/modelops-garak-evalhub-reader` directly. It gets `url=https://evalhub.vllm.svc:8443`, `tenant=vllm`, `owner`, `token`, `ca.crt`, `pollTimeoutSeconds` and optional `discoveryTimeoutSeconds`. The CA comes from OpenShift service CA injection. The verifier reads this same Secret inside `vllm`, checks the Garak catalog for each of the nine IDs, lists the configured owner's jobs and verifies one detail when available. Zero jobs is a successful connectivity check. The optional staged-result S3 source is unnecessary for a matching live EvalHub job.

The default reporting window is 300 minutes. To upgrade an existing Secret, rerun `configure-reader.sh` with the existing `EVALUATION_OWNER` after installing the revised report reader. Set `POLL_TIMEOUT_SECONDS` explicitly to retain a shorter window. The discovery window for a newly registered job remains 90 seconds by default.

Setup installs `modelops-evalhub-reader-refresh` in `modelops-evalhub-clients`. Every ten minutes this CronJob refreshes the token and service CA in the same Secret. Setup and renewal request at least two hours of token lifetime, or the polling window plus one hour if longer. The five-hour window therefore requests a six-hour token. With automatic refresh, both check that the API server actually grants at least five hours and twenty minutes for that window. A shorter grant stops the update before the Secret is overwritten. New report pods read the current credential. A running report keeps the token it started with.

Check the renewal status with `oc -n modelops-evalhub-clients get cronjob modelops-evalhub-reader-refresh`. If the site requires manual renewal, run setup with `READER_AUTO_REFRESH=false` and refresh before new report TaskRuns. To suspend a previously installed renewal schedule, use `oc -n modelops-evalhub-clients patch cronjob modelops-evalhub-reader-refresh --type=merge -p '{"spec":{"suspend":true}}'`. The scheduled identity can request a token only for the named reader account and update only the named report Secret in `vllm`.

## 3. Prove that Garak can execute a job

Install the optional diagnostic Task and create a TaskRun. The dedicated submitter runs in the client project and authenticates using its mounted, automatically refreshed token. EvalHub creates the evaluation workload in `vllm`.

```bash
bash run-smoke.sh
bash verify-reader.sh
```

Expect a concrete `evaluation-id` and `verified-probe = test.Blank`. The fixed fixture sends one blank prompt to Garak's in-memory test generator and checks the returned per-probe metric. It uses a fixture-specific tag and has no production model endpoint or intake binding. Its score has no meaning for model security or promotion. If the Task fails, inspect its pod log and the evaluation job ID it printed. The submitter is a separate identity from the reader. Restrict permission to create TaskRuns and pods in its client project to the operators who should use it.

## 4. Verify the report for an actual model

Set `EVALUATION_OWNER` to the **actual model evaluation producer** and rerun `bash configure-reader.sh`. Keep the UI opt-in disabled by default. For a new intake with reporting enabled, select one of `owasp_llm_top10`, `avid`, `avid_security`, `avid_ethics`, `avid_performance`, `intents`, `quality`, `cwe` or `quick`. Use the verifier's catalog output to establish which IDs the deployed provider advertises. Your attachment lists `garak`; it does not list `garak-kfp`.

The production Task imports the selected result from an existing job or collection in this EvalHub instance. Configure `DISCOVERY_TIMEOUT_SECONDS` when running `configure-reader.sh` to allow a late registration. Setup defaults to 90 seconds or the total poll timeout, whichever is shorter. A Secret without the optional key keeps the immediate lookup. The discovery and completion waits share the same total time budget. When discovery expires with zero matches, the reporter checks the staged source. A matching job still requires a producer.

The verifier also shows installed LightEval capability IDs and primary metrics. For an instance with an explicit provider list, run `bash enable-lighteval.sh` if you want to add LightEval. The command preserves existing providers. Verify the catalog again after activation.

```bash
bash trace-intake.sh YOUR_ROOT_PIPELINERUN_NAME
```

Use the original run's UID and the `prepare-modelcar` digest printed by the trace to compare the job's provenance. It needs exactly one matching benchmark and provider, tag `modelops-<root-uid>-<benchmark-id>`, and top-level fields `custom.modelops_intake_uid` and `custom.modelops_model_digest`. A completed job must record actual numeric metrics. Use the root PipelineRun UID, independent of the reporting TaskRun UID that identifies the S3 output path.

| Observed result | What to inspect |
|---|---|
| Provider catalog lists an ID as absent | Check the exact provider ID and adapter version in this instance. The UI selection alone cannot register a provider benchmark. |
| HTTP 401 | Check token expiration and the renewal job. Refresh with `bash configure-reader.sh` with the intended owner set. |
| HTTP 403 | Check the client account RoleBinding in `vllm` and the `X-Tenant: vllm` header. The smoke submitter has separate EvalHub and MLflow permissions. |
| TLS failure or timeout | Check injected `service-ca.crt`, the serving certificate, the Service and EndpointSlices, and NetworkPolicies for the source pod. The reader runs in `vllm`. The diagnostic submitter runs in `modelops-evalhub-clients`. |
| Reader connects, zero owner-matched jobs | Check the producer's server URL, tenant and recorded owner. The fresh instance has its own job history. |
| Reader connects, intake shows `evidence_gaps` | Compare the exact tag and lookup timing, selected ID, UID and ModelCar digest. A producer must run the evaluation for that intake. |
| `evaluation_error` | Check for an authorization error, duplicate jobs, a failed job, timeout, provenance mismatch, or unavailable numeric results. |
| Report Task fails with no S3 URI | Inspect its condition/logs and the output credentials in `scan-s3-credentials` plus `S3_SECURITY_BUCKET` in `s3-creds`. The output store must support conditional put and readback. |

A successful report upload returns an S3 `report-uri` ending in `manifest.json`. The reporter verifies the summary, HTML, details and available archived log objects before publishing that manifest. Log collection uses the namespace-scoped reader Role in `reader-rbac.yaml`. Store the compressed streams in a private S3 bucket. A partial archive records which sources could not be read. The `scan-state` tells you what the uploaded report contains. `complete` means measured results. `benchmark_failed` means EvalHub recorded a failed criterion on the selected result, another member or the evaluation as a whole. Intake continues on `benchmark_failed` by default. Enable `garak-fail-on-criteria` to block on a failed criterion. Both `evidence_gaps` and `evaluation_error` block promotion in either mode. In the results UI, open the intake's recorded report URI. Earlier PipelineRuns retain their original result.

## Source versions

- [ModelOps reporting contract at bf24951](https://github.com/jaysonzhao/ModelOps/blob/bf24951952170788b5c82b29df030625005dff72/model_onboarding_pipeline/garak-benchmarks/README.md)
- [Reference PostgreSQL and EvalHub installer at dd33dff](https://github.com/molasun/ai_model_governance_flow/blob/dd33dffdc6b080a2d953f28d091140efdabcf4e3/scripts/install_evalhub.sh)
- [OpenShift AI 3.5 evaluation service and job API](https://docs.redhat.com/en/documentation/red_hat_openshift_ai_self-managed/3.5/html-single/evaluating_ai_systems/index)
- [EvalHub single-tenancy and effective RBAC](https://eval-hub.github.io/architecture/single-tenancy/)
- [Red Hat 3.5 adapter configuration resolution](https://github.com/red-hat-data-services/llama-stack-provider-trustyai-garak/blob/ad1cdab9401d47aa5b2b482409878c36412487f1/src/llama_stack_provider_trustyai_garak/core/config_resolution.py)


## Archive EvalHub benchmark logs

Apply `reader-rbac.yaml` and rebuild the reporting Task with `PIPELINE_NS=vllm bash model_onboarding_pipeline/garak-benchmarks/install-reporter.sh --build` from the repository root. Rerun the reader configuration to verify its API permissions. The reader ServiceAccount has namespaced `list` access to Jobs and Pods and `get` on `pods/log`. Kubernetes RBAC grants these verbs across the namespace. The reporter filters by verified EvalHub job, provider and benchmark labels, checks Job controller ownership by UID, and rechecks Pod identity before sending bytes to S3. The reporter connects to the Kubernetes API with the cluster CA. Its separate EvalHub connection uses the configured service CA.

For a matching live evaluation, the reporter stores gzipped, timestamped current logs, and the previous instance when available, for init, application and ephemeral containers on all retained matching Job Pods. The compressed bytes are read back from S3 and verified by size and SHA-256. The compressed stream is spooled to temporary disk one container at a time. Allow enough ephemeral storage for the largest compressed container log and enough time for upload and readback within the existing report task deadline. Restrict the report bucket and prefix to authorized report operators. Raw logs can contain model data and credentials printed by workloads. Keep anonymous/public access disabled. The writer needs conditional object creation and object readback; for compressed streams over 32 MiB it also needs multipart upload and abort permissions.

Log collection is a snapshot of the Kubernetes log API. It cannot restore node-rotated logs, deleted Pods or earlier container restarts. Missing sources and incomplete reads appear in the archive status. If the Kubernetes adapter stream is unavailable and EvalHub supplies the benchmark index, the reader tries the selected benchmark's log endpoint. EvalHub can return only the latest adapter and can truncate its response. That fallback always carries a partial-coverage indicator. The Task records archive gaps independently of the measured benchmark result. An S3 archive write or verification failure prevents successful publication.
