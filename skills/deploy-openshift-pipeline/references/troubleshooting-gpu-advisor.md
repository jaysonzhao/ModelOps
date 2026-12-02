# GPU Advisor Troubleshooting

## Discover GPU Inventory

The `gpu-advisor` task uses `image-registry.openshift-image-registry.svc:5000/openshift/cli:latest`. Verify it exists:

```bash
oc get imagestreamtag cli:latest -n openshift
```

The `pipeline` SA must have cluster-scoped `nodes` read (the `cluster-reader` ClusterRole). A namespaced `view` RoleBinding is NOT sufficient.

The intake UI maps **Shared capacity is acceptable** to both `gpu-isolation-policy=shared` and `allow-time-slicing=true`. Its preselection is controlled by `DEFAULT_GPU_ISOLATION_POLICY`; this demo deployment sets it to `shared`, while the application and pipeline fall back to `dedicated`. Dedicated and isolated choices remain available. The advisor summary reports free dedicated GPUs separately from free shared slots and gives the policy or co-resident safety reason when it blocks.

## Advisor Reports BLOCKED

Expected when the cluster lacks a free dedicated GPU, the selected isolation policy forbids sharing, or the existing GPU workloads cannot safely share the device. The pipeline defaults are `gpu-isolation-policy=dedicated` and `allow-time-slicing=false`; the intake UI may use a configured preselection. Check `gpu-advisor-summary.txt` in the shared workspace or TaskRun logs for the specific reason.

Options depend on the reported blocker:
- If the model fits one GPU but only free time-sliced slots remain, explicitly choose shared capacity in the intake UI. The UI sets both required pipeline parameters. NVIDIA time-slicing does not partition VRAM; unmanaged co-resident workloads or models that cannot start under the lower memory cap will block deployment.
- If the advisor reports a model memory limit, lower `context-length` / `concurrency`, use a smaller or quantized model, or add GPU memory.
- Point `advisor-endpoint` at a remote agent that can recommend quantization

## Remote Endpoint (advisor-endpoint)

The task calls `POST {advisor-endpoint}` with JSON containing `gpu_inventory` + model/sizing params. Expects JSON with `options` (or `deployment_options`).

On any error (timeout, non-2xx, bad JSON, empty options), the task **falls back to the local heuristic** — check logs for `ERROR calling advisor endpoint:`.

If the remote agent should always be used, a fallback is an alert. Common causes:
- Network policy blocking egress
- DNS resolution failure
- Missing/incorrect `api-key` in the `gpu-advisor-credentials` Secret
- `advisor-timeout-seconds` too low for agents doing live web research

## Logs

```bash
TASKRUN=$(oc get taskrun -n vllm -o name --sort-by=.metadata.creationTimestamp | grep gpu-advisor | tail -1)
oc logs $TASKRUN -c step-run-advisor -n vllm
```
