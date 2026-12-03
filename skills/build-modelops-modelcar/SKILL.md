---
name: build-modelops-modelcar
description: Add Hugging Face and URI model intake to jaysonzhao/ModelOps on OpenShift. Build or import the candidate into an ImageStream, use its digest in sandbox governance and export that digest to a private registry during teardown.
---

# Build and publish a ModelOps ModelCar

Implement or maintain this change in a checkout of `jaysonzhao/ModelOps`. Deliver the Tekton Tasks, build inputs, installer changes, intake changes and focused verification. This repository already has a configured Quay destination; keep credentials outside Git.

## Current repository configuration

- `model-intake-pipeline` builds or imports a per-run candidate into the internal `modelcars` ImageStream for sandbox governance. It publishes only after the sandbox gates pass and the sandbox predictor is torn down.
- `modelcar-publishing` points to `quay.io/rh-demos/modelops`. The publisher creates and verifies the version tag `<model-name>:<model-version>` and a content-addressed tag. The digest-qualified Quay reference is the promotion input. It treats a version tag as immutable: a retry can reuse it only when the raw manifest digest matches the prepared ModelCar digest.
- `deploy-all.sh` reads the Quay dockerconfigjson from `~/work/jaysonzhao-secret.yml` by default, or `MODELOPS_EXPORT_SECRET_FILE`, and creates `jaysonzhao-pull-secret`. Do not print or commit the secret.
- The staging deploy Task copies the pull secret into its target namespace and attaches it to a dedicated predictor service account when the model image is hosted on Quay.

## Locate the integration points

`b829f5b62aac514af3293d9e1af732bf80948b16` is a historical implementation baseline, not the current source of truth. Start from the checked-out branch and inspect its live definitions. Set `P=model_onboarding_pipeline/model-intake-pipeline/pipeline` and `U=model_onboarding_pipeline/model-intake-ui`. Read `$P/model-intake-pipeline.yaml`, `prepare-modelcar-task.yaml`, `publish-modelcar-task.yaml`, `compliance-artifact-scan-task.yaml`, `deploy-model-task.yaml`, `teardown-model-task.yaml`, `deploy-maas-task.yaml`, `model-registry-task.yaml`, both example PipelineRuns, `$U/app/routes/intake.py` and `deploy-all.sh`. Follow renamed files and current parameters on the checked-out branch.

The current implementation uses two Pipeline definitions. Add `prepare-modelcar` before `compliance-artifact-scan` in the sandbox Pipeline. After the sandbox gates, run `teardown-model`, verify the predictor was removed, then publish the retained ImageStream digest and create a handoff. A dispatcher creates `model-intake-promotion` only after publication is verified. Keep staging work in that promotion Pipeline.

## Define the intake contract

| Input | Configure and validate |
|---|---|
| `model-source`, `source-uri` | Add these string params. Default `model-source` to `auto` and `source-uri` to an empty string for existing YAML callers. Prefer the selected source and raw form URI. For a legacy run, resolve an explicit `modelcar-image` as OCI first, then an identifiable URI, then a bare Hugging Face ID in `model-id`. Reject contradictory explicit inputs. |
| `source-revision`, `source-sha256` | Optional HF revision and expected SHA-256 for a file/archive or a versioned file manifest. Resolve a branch or tag once to its commit. Record the resolved version or manifest hash for every adapter. |
| `model-id`, `model-name`, `model-version` | Keep the HF/tokenizer identity used for GPU sizing separate from the source locator and deployed image. Preserve the registry name/version. Choose a new `model-version` when a new prepared digest should be published; the existing version tag cannot be repointed to different content. If an S3/OCI/HTTPS request supplies a tokenizer, pass that to the advisor. Clear the sample Granite tokenizer for unrelated sources. |
| Source credentials | Select an operator-configured Secret for the source host/bucket. Bind its keys only to the downloader or OCI importer. Accept signed URLs through a Secret reference when the URL embeds credentials. |
| Export location | Use the namespaced ConfigMap `modelcar-publishing`, key `repository`, set to `quay.io/rh-demos/modelops`. The publisher adds the model name and tags the image with the model version and digest. Reject credentials, query strings, tags and digest suffixes in the configured base path. |
| Export credentials | Use the installer-provided `jaysonzhao-pull-secret` dockerconfigjson Secret. The source file defaults to `~/work/jaysonzhao-secret.yml` and can be selected with `MODELOPS_EXPORT_SECRET_FILE`. Never store secret contents in Pipeline parameters, logs or Git. Staging uses a separate namespace-local pull secret copied by the deploy Task. |

In `$U/app/templates/intake/wizard.html`, preserve the selected source on validation errors. Extend the existing HF/S3/OCI selector for HTTPS and installed URI adapters. In `_validate_model_source_uri` and `_pipeline_params_from_form`, retain the full OCI registry/path. The baseline `_sanitize_oci_url` strips the catalog prefix and the POST handler can replace `model-id` with the tokenizer. Preserve the original URI before either transformation. Update the request detail adapter in `app/kubernetes/model_requests.py`, which currently displays every source as Hugging Face.

## Materialize the source once

| Source | Implementation |
|---|---|
| Hugging Face | Accept `org/model`, `hf://org/model` and repository URLs on the configured HF host. Resolve the revision using `HfApi().model_info(repo_id, revision=..., token=...).sha`, then call `snapshot_download` with that exact revision and a clean output directory. Include shards, their index, tokenizer, configuration and required auxiliary assets. Read gated-model tokens from a mounted file. |
| S3-compatible | Support an object, an archive or a directory-like prefix. Use the configured endpoint and Secret with the S3 SDK. Paginate prefixes, preserve relative paths, and record object versions or hashes. Stream multi-GB files. Signed HTTPS object links can use the HTTP adapter. |
| HTTP(S) | Support a single complete model file, a model archive, or a JSON file manifest. A manifest can hold `{"files":[{"path":"config.json","url":"…","sha256":"…"}]}`. Validate each resource and redirect against configured source locations. Require a manifest/archive for a multi-file model served over HTTP without directory listing semantics. |
| OCI | Resolve the supplied tag to a digest, verify the image contains a usable `/models` tree, then copy the exact image into the internal stream by digest. Use the platform-approved architectures. A bare registry reference and `oci://` / `docker://` forms should select the same image. |
| Other URI schemes | Dispatch the parsed scheme to a registered read adapter. For example, use a configured `fsspec` backend for `gs://` or `az://`. Ship the backend dependency and a fixture before advertising that scheme. Return an actionable error listing installed adapters for an unknown scheme. |

Materialize only regular files under the model root. Check normalized paths, archive entries, links, duplicate names, byte limits and hashes before packaging. Verify shard index references and the required files for the selected serving format. A Git LFS pointer or a landing-page HTML response is an input error. Strip downloader caches, credential files and transport metadata. Produce the provenance record from sanitized source identity, resolved revision and file hashes. [Hugging Face download guide](https://huggingface.co/docs/huggingface_hub/en/guides/download)

## Build and consume the internal image

1. Create a durable `ImageStream` such as `modelcars` in the pipeline/artifact namespace. Reserve a tag `r-<parent-run-uid>` and an isolated BuildConfig per request. Resume an existing matching build on Tekton retry. Give an OCI import its own per-run tag in the same stream. Scope the image builder, importer and publisher to this project.
2. For downloaded sources use the OpenShift Docker build strategy with binary input containing only a trusted Dockerfile, a checked-in downloader and sanitized source metadata. Download the model **inside the build**. The repo's `guidellm-output-pvc` is 2 GiB and ReadWriteOnce. Size build ephemeral storage, node storage and registry quota for the uncompressed model and layer copies. Configure build/task timeouts for the expected size.
3. Set `spec.source.type: Binary`, `spec.strategy.type: Docker`, `spec.output.to.kind: ImageStreamTag` and `spec.output.to.name: modelcars:r-<parent-run-uid>`. Use `triggers: []`. Bind source credentials at a fixed path with `dockerStrategy.volumes` when needed. Supply approved digest-pinned downloader and runtime base images via build arguments. The downloader image must contain the locked adapter dependencies. Use an OS/architecture that the serving nodes and compliance policy accept. [OpenShift binary builds](https://docs.redhat.com/en/documentation/openshift_container_platform/4.20/html/builds_using_buildconfig/creating-build-inputs) · [Build volumes](https://docs.redhat.com/en/documentation/openshift_container_platform/4.22/html/builds_using_buildconfig/build-strategies)
4. Use this Dockerfile shape. Make the downloader produce readable files and searchable directories for the arbitrary runtime UID. Add accurate source/revision and license labels when known. Select a final base compatible with the cluster's ModelCar runtime, including the shell and utilities used by its injected containers. [Red Hat ModelCar build](https://developers.redhat.com/articles/2025/01/30/build-and-deploy-modelcar-container-openshift-ai) · [KServe OCI storage](https://kserve.github.io/website/docs/model-serving/storage/providers/oci)

```dockerfile
ARG FETCH_IMAGE
ARG MODEL_BASE
FROM ${FETCH_IMAGE} AS fetch
COPY fetch_model.py source.json /opt/intake/
RUN python /opt/intake/fetch_model.py --spec /opt/intake/source.json --output /work/models
FROM ${MODEL_BASE}
COPY --from=fetch /work/models/ /models/
USER 1001
```

5. Start the build with `oc start-build "$bc" -n "$artifact_ns" --from-dir="$context_dir" -o name`. Poll that exact Build to `Complete`. Treat `Failed`, `Error`, `Cancelled` and timeout as failures. Compare `.status.output.to.imageDigest` with `oc get istag "modelcars:$tag" -n "$artifact_ns" -o jsonpath='{.image.metadata.name}'`. If the Build omits the digest, cross-check the unique stream tag against the registry's raw manifest. Resolve the internal repository from `ImageStream.status.dockerImageRepository`. Write small Tekton results `internal-modelcar-ref` (bare `registry/path@sha256:…`) and `internal-modelcar-digest`. Never treat a mutable tag as a Task result.
6. Wire `$(tasks.prepare-modelcar.results.internal-modelcar-ref)` explicitly to `modelcar-image` on compliance and sandbox `deploy-model`. Give the compliance `skopeo inspect` process an internal registry authfile and trusted CA. Grant the sandbox predictor's actual service account pull access in the artifact namespace if it differs. Keep the Trivy serving-image parameter independent. In `deploy-model-task.yaml` the `valuesContent` branch exits early. Merge the verified `model.mode: uri` and `model.uri: oci://…@sha256:…` into that branch too, or reject a conflicting model URI while preserving unrelated Helm overrides.

## Publish at teardown and verify the handoff

Add a normal `publish-modelcar` Task after successful sandbox gates and teardown. Confirm the InferenceService and matching predictor pods have gone. The existing teardown can print success after its deadline or an API error. Make a lookup failure or surviving predictor a failure before staging. Retain the ImageStreamTag for controlled retries. When the destination is unconfigured, report `PublicationPending` in the UI/audit record and fail the publication gate. Record how to retry from the retained digest once configured.

For setup, run the following when the operator supplies both environment variables. `REGISTRY_AUTH_FILE` points to a private Docker config file for this destination. Render the matching optional Secret reference in the publisher so missing configuration can emit a clear status. Keep mount and copy operations in the publisher Task.

The current publisher verifies the existing version tag before copying. If the tag exists with another manifest digest, it fails with both the actual and expected digests and does not overwrite the tag or create a successful promotion handoff. This is an immutable-version conflict, not a Quay upload retry: choose a new model version for the new candidate. Reuse the original version only when the prepared digest is identical. Do not delete or retag the existing artifact to silence the mismatch.

```bash
oc -n "$PIPELINE_NS" create configmap modelcar-publishing \
  --from-literal=repository="$MODEL_REPOSITORY" --dry-run=client -o yaml | oc apply -f -
oc -n "$PIPELINE_NS" create secret generic modelcar-export-auth \
  --type=kubernetes.io/dockerconfigjson \
  --from-file=.dockerconfigjson="$REGISTRY_AUTH_FILE" \
  --dry-run=client -o yaml | oc apply -f -
```

Invoke the following copy with `SRC_REF` and `SOURCE_DIGEST` from preparation, `DEST_REPO` validated against the platform configuration, a private ephemeral `SRC_AUTH` for the internal reader, and `DEST_AUTH` pointing at the mounted `.dockerconfigjson`. Use an internal registry login with the task service account's projected token over standard input. Trust the internal service CA and configured external CA. Use a private temp directory in the Task container. This example uses Skopeo, jq and a destination repository already provisioned by the owner. If the registry restricts listing, use its authenticated manifest HEAD API to distinguish a confirmed missing manifest from an authorization or transport error. Protect content-addressed tags from concurrent replacement with the destination's immutability setting or equivalent write serialization.

```bash
set -euo pipefail
test "$SRC_REF" = "${SRC_REF%@*}@$SOURCE_DIGEST"
[[ "$SOURCE_DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]]
dest_tag="sha256-${SOURCE_DIGEST#sha256:}"
skopeo list-tags --authfile "$DEST_AUTH" "docker://$DEST_REPO" > "$TMPDIR/tags.json"
tag_state=$(jq -er --arg tag "$dest_tag" '
  if has("Tags") and (.Tags == null or (.Tags | type == "array"))
  then if ((.Tags // []) | index($tag)) == null then "absent" else "present" end
  else error("unexpected registry tag list") end' "$TMPDIR/tags.json")
if [ "$tag_state" = absent ]; then
  skopeo copy --all --preserve-digests \
    --src-authfile "$SRC_AUTH" --dest-authfile "$DEST_AUTH" \
    --digestfile "$TMPDIR/copied.digest" \
    "docker://$SRC_REF" "docker://$DEST_REPO:$dest_tag"
  test "$(cat "$TMPDIR/copied.digest")" = "$SOURCE_DIGEST"
fi
for target in "$DEST_REPO:$dest_tag" "$DEST_REPO@$SOURCE_DIGEST"; do
  skopeo inspect --authfile "$DEST_AUTH" --raw "docker://$target" > "$TMPDIR/manifest"
  actual="sha256:$(sha256sum "$TMPDIR/manifest" | cut -d ' ' -f 1)"
  test "$actual" = "$SOURCE_DIGEST"
done
printf '%s' "$DEST_REPO@$SOURCE_DIGEST" > "$RESULT_PUBLISHED_REF"
printf '%s' "$SOURCE_DIGEST" > "$RESULT_PUBLISHED_DIGEST"
```

Map the two result paths to `$(results.published-modelcar-ref.path)` and `$(results.published-modelcar-digest.path)`. Export both as Pipeline results. If the content-addressed destination tag exists on retry, run the same remote verification before reusing it. A different digest at that tag is an integrity error. Preserve the internal image and record the exact missing repository, rejected credential or copy failure without logging secret values. Provide a publication-only retry path tied to the original successful gates, run UID and immutable internal digest, without re-fetching a mutable source. [Skopeo copy semantics](https://github.com/containers/skopeo/blob/main/docs/skopeo-copy.1.md)

On a one-pipeline install, bind the verified external ref to staging `deploy-model-staging` and optional `deploy-maas`. On a split install, make it the promotion input `modelcar-image`. Give each serving namespace its own read-only registry credential. Keep the same `model-name` and `model-version` in Model Registry. Its helper creates an artifact only when a version is new. Upsert a distinct published artifact or update the matching artifact URI for that version and preserve the original source/scan metadata. A display property alone will leave the registered artifact pointing into the cluster.

## Verify the change

Add the Tasks and namespaced build permissions to the explicit list in `deploy-all.sh`. Update the two sample runs and rebuild the intake UI if changed. Verify the installer can run twice.

| Exercise | Expected evidence |
|---|---|
| Small public HF model, pinned gated fixture, S3 prefix, HTTPS manifest and prebuilt OCI | The ImageStreamTag has a digest. An arbitrary-UID container can read the required files. The sandbox InferenceService uses that internal digest. Recheck one archive path rejection and one shard checksum failure. |
| External repository unset, invalid credential, integrity mismatch | No successful publication result and no staging run/deploy. The GPU is released on the successful teardown path. The ImageStreamTag survives. Correct config and retry the same verified candidate. |
| Successful publication, private-registry pull and two concurrent requests | Compare the raw manifest digests at both registries. Check the exact external digest in staging, optional MaaS, and Model Registry. Verify unique per-request build tags and isolation of same-name releases before teardown. |
| Existing intake forms/CLI and custom Helm values | HF, OCI and S3 map to the intended source and sizing identity. Blank settings retain applicable defaults. Verify a Helm override cannot substitute a different model after compliance. |

Report the internal ImageStreamTag, internal digest, external digest-qualified pull spec and whether a real build, registry round trip and sandbox pull were exercised.
