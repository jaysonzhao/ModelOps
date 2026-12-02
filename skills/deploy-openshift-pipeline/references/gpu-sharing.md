# GPU Time-Slicing Details

Time-slicing shares GPU compute and does not partition VRAM. The pipeline defaults to dedicated placement; time-slicing requires both `gpu-isolation-policy=shared` and `allow-time-slicing=true`. Use MIG or dedicated GPUs for production workloads.

The intake form's default is controlled by `DEFAULT_GPU_ISOLATION_POLICY`. This demo deployment preselects `shared` for its time-sliced GPU pool; users can still choose dedicated or isolated placement. The underlying Pipeline defaults remain dedicated with time-slicing disabled.

## How It Works

1. `gpu-advisor` detects models already on the GPU. It recommends time-slicing only after the run explicitly opts into shared isolation and every co-resident workload can be safely managed.
2. It generates `time-slicing-config.yaml` (a device-plugin ConfigMap with `replicas: N`) and `clusterpolicy-patch.json`.
3. It computes a fair per-model `--gpu-memory-utilization` split (e.g., two 2B models on one L4 → `0.45` each).
4. `apply-gpu-sharing` applies the ConfigMap, patches the ClusterPolicy, waits for the node to advertise `N` `nvidia.com/gpu` replicas, and redeploys co-resident models at the lower split. It stops if a co-resident InferenceService does not become Ready.
5. `deploy-model` pins the new model to the GPU node named in the approved sharing plan. A plan that cannot fit, or contains an unmanaged co-resident GPU workload that needs a memory cap, blocks deployment.

In explicit shared mode, the advisor prefers an already time-sliced node with a free logical replica and no current model. It reuses the existing device-plugin configuration and pins the deployment to that node.

## Demo Workflow

Run the pipeline twice to see it:
- **Run 1**: Model A onboards to an empty GPU → dedicated deployment.
- **Run 2**: Model B onboards. A occupies the GPU → explicitly approve shared isolation, apply 2-way time-slicing, lower A's `--gpu-memory-utilization`, then place B on that same node.

## Revert to Dedicated GPUs

```bash
oc patch clusterpolicy gpu-cluster-policy --type merge \
  -p '{"spec":{"devicePlugin":{"config":{"name":"","default":""}}}}'
oc delete configmap modelops-time-slicing -n nvidia-gpu-operator --ignore-not-found
# Redeploy models at higher --gpu-memory-utilization as needed.
```

## Notes

- Time-slicing is **cluster-wide and persists** after the pipeline completes.
- `gpu-isolation-policy: dedicated` is the default and blocks deployment if there is no free dedicated GPU. To share, set both `gpu-isolation-policy: shared` and `allow-time-slicing: true`.
- NVIDIA time-slicing does not cap VRAM. Every co-resident model must have enough physical memory available for its configured cap; non-KServe workloads that need a cap block the plan.
- `max-time-slices` (default: 8) is the upper bound on replicas per GPU.
