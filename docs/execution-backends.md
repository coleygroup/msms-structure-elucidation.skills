# Configure one execution backend

Choose one `mcp.backend`: `local`, `slurm` or `kubernetes`. The same backend schedules CPU preparation, GPU prediction, CPU output publication and ranking. A cluster scheduler places those jobs on its compute nodes. Keep host paths, credentials, resource choices and measured tuning in ignored `configs/local.yaml`.

The MCP environment needs this package and its MCP extra. Scientific tasks run in `models.simulator.python` with the selected ms-pred checkout, weights, MSBuddy and RDKit. Keep FRIGID in its own environment when needed. See [setup](../.agents/skills/msms-setup/SKILL.md).

## One GPU host, local or over SSH

Set `mcp.backend: local` on the model host. `mcp.gpu_devices` selects allowed physical GPU IDs; the backend sets `CUDA_VISIBLE_DEVICES` for each GPU job. `max_concurrent_jobs` bounds simultaneous GPU jobs, while preparation, output and ranking have independent CPU budgets. Check GPU availability immediately before launching work.

For a remote host, configure `execution.mode: remote`, its SSH destination, repository and server Python, then generate the client entry:

```bash
msms-structure-elucidation mcp-config --write
```

The client starts MCP over SSH. Authentication must work without a prompt; connection timeouts and keepalives detect broken connections. A dropped client connection does not delete queued work or detached jobs. Reconnect to the same server and job root rather than recreating requests.

## One Slurm cluster

Run the MCP coordinator on the configured login/control host and set `mcp.backend: slurm`. Store requests, models, weights, the PubChem index and prediction cache at paths accessible to both CPU and GPU nodes. Verify read/write/atomic-rename access from the actual compute nodes during setup.

Configure `mcp.slurm` with the selected partition, account/QoS when needed, GPU request, CPUs, memory, finite wall time and environment setup lines. `mcp.slurm.cpu` supplies CPU-only resources and setup. Preparation and ranking never request a GPU; native prediction gets its own allocation. Use `mcp.task_slurm` only when a particular CPU stage needs different resources. The coordinator batches accounting queries and requires scheduler completion plus the runner result before success.

## One Kubernetes cluster

Set `mcp.backend: kubernetes`. The coordinator needs authorized `kubectl` access and the persistent job root mounted at the same absolute path as runner pods. Configure the actual context, namespace, pinned image, model paths and persistent storage during setup:

```yaml
mcp:
  backend: kubernetes
  job_root: <absolute-shared-job-root>
  max_concurrent_jobs: 1
  kubernetes:
    context: <context>
    namespace: <namespace>
    image: <compatible-runtime-image-at-digest>
    shared_workspace: true
    python: <scientific-python-in-image>
    deadline_seconds: 172800
    runtime_deadline_seconds: 7200
    gpus: 1
    gpu_resource: nvidia.com/gpu
    volumes: []
    volume_mounts: []
    resources:
      requests: {cpu: '4', memory: 8Gi}
      limits: {cpu: '4', memory: 8Gi}
```

Replace the empty volume lists with the persistent-volume mounts. Models and approved checkpoints must be available there; keep licensed weights and credentials out of public images. The image contains scientific dependencies and this package, or uses an explicitly configured bootstrap command. `working_dir`, `command_prefix`, `env`, `nodeSelector`, affinity and tolerations are optional host-specific settings.

The coordinator alone submits, polls, confirms and archives finite Jobs. CPU pods publish requests on shared storage without Kubernetes API credentials. GPU resources are present only in prediction Jobs. Check readiness, quota, requested CPU/RAM, storage and product affinity before submission; allocatable capacity is not idle GPU capacity.

`deadline_seconds` bounds the entire Job, including unscheduled resource waits. Optional `runtime_deadline_seconds` separately bounds each Pod's active time on its node, including bootstrap. Allow enough total time for the cluster queue while keeping allocated workers bounded. The existing total-deadline behavior is preserved when the new option is omitted. Run the coordinator as a supervised service with a lifetime covering that total budget and persistent state; the client can reconnect to saved job IDs after a transport reset.

Use `mcp.kubernetes.cpu` for CPU-specific resources or placement within the same cluster. Its supplied fields replace the corresponding GPU profile fields; provide both resource requests and limits when overriding `resources`. Warm the selected runtime image during setup so GPU allocations do not spend time downloading it.

Measure cold checkpoint reads on the actual worker. When shared-storage reads dominate startup, a configured bootstrap can stage the approved checkpoint onto node-local scratch, verify its SHA-256, and use that unchanged copy. Preserve the original checkpoint identity in validation receipts. Record scheduling, image pulls, bootstrap, model startup and inference separately; an active-only utilization average does not establish efficient allocation use. Tune native CPU loaders from their input-wait and forward timings, with matching CPU requests and limits.

Successful execution requires Job `Complete`, Pod `Succeeded`, exit code zero and the runner result. Archive scheduler records and logs before deleting a Job. Retain requests, shared predictions, checkpoints and final results.

If a node rejects GPU device allocation before any scientific container starts, the backend preserves that attempt's records and retries the same logical job on another node. `infrastructure_retries` bounds these retries (two by default, zero to disable); rejected nodes are excluded for that job. Missing logs from a never-started failed container do not prevent failure accounting. Started scientific failures are not retried by this mechanism.

## Model profiles

Use the same runtime parameter names in separate model profiles:

```yaml
models:
  simulator:
    model: glacier
    python: <scientific-python>
    ms_pred_src: <native-checkout>
    prediction_cache: <shared-raw-cache>
    iceberg:
      batch_size: 128
      num_cpu_workers: 4
      gpu_workers_per_gpu: 2
    glacier:
      batch_size: 128
      num_cpu_workers: 4
      gpu_workers_per_gpu: 1
      num_writers: 2
      num_h5_chunks: 4
      feat_cache_size: 256
      sparse_k: 100
```

These are starting values, not measured throughput claims. Tune each model separately on the selected host. Interpreter, checkout, checkpoint paths, cache and standalone `cuda_devices` stay under `models.simulator`; runtime values stay under `iceberg` or `glacier`. Earlier flat ICEBERG settings are normalized when read. Earlier ICEBERG `num_gpu_workers` totals retain their device-count conversion; an explicit `gpu_workers_per_gpu` takes precedence.

## CPU preparation and GPU groups

For `G` configured concurrent GPU slots, setup starts with `2G` preparation services, `ceil(G/2)` ranking services and `G` output/cache services, rounded independently. Save measured CPU/RAM and model tuning in the host configuration. Use the authorized allocation budget rather than a login node's resources or total cluster capacity.

CPU workers infer formulas on the selected BUDDY route, retrieve candidates or suitable ICEBERG atlas spectra, check the raw cache and prepare missing work. Compatible requests share a GPU queue and preserve each structure's requested energies. Complete atlas/cache hits need no GPU allocation. Native HDF5 closes before GPU release; CPU output services validate and publish the cache, then independent CPU ranking scores each unknown.

Bulk groups target `prediction_group_spectra: 131072` unique structure/actual-energy pairs. Small requests and final remainders run below that target. `prediction_coalesce_seconds` and `prediction_coalesce_max_seconds` bound waiting for compatible preparation. GPU minibatch size is a separate model setting. Preserve weights, source, conditions, exact coverage and independent scores when tuning concurrency. See [execution settings and measurement](mcp-execution.md).

## Final delivery

Results, viewer structures, logs and receipts stay in the backend's persistent job root. The raw cache stays on the execution host or cluster. Remove successful native intermediates only after validated cache publication. Preserve final feature results and failure evidence.

If MCP runs remotely, collect final reports and results to the user's computer through its configured SSH connection before claiming local delivery. Verify terminal feature accounting, evidence reviews and the unified viewer. Use `get_jobs` to monitor saved acceptance receipts and inspect individual results with `get_job`.
