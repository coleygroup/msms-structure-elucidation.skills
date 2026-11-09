# MCP execution

One MCP server uses one backend: `local`, `slurm` or `kubernetes`. The selected backend schedules every CPU/GPU stage. SSH connects the client to that server through `hostsetup.client_entry`. Configuration is described in [execution backend setup](../../../docs/execution-backends.md) and [stage settings](../../../docs/mcp-execution.md).

`server.py` exposes tools and accepts batches. `tasks.py` fingerprints actual model assets and invokes science in configured interpreters. `jobs.py` stores deterministic requests, phase state, results and parent/child indexes. `runner.py` executes one resource job. `backends.py` provides local/Slurm scheduling and loads `kubernetes.py` when selected.

`features.py` owns the detached driver. CPU workers publish preparation manifests, while compatible missing structure/energy predictions share a GPU queue. `batches.py` assembles native requests and validates coverage. `cpu_pool.py` reserves preparation/assembly capacity independently of output and ranking. `raw_outputs.py` decodes closed HDF5 into the validated raw cache after GPU release. `preparation.py` defines the preparation/ranking boundary; `conditions.py` retains configuration snapshots independently of disposable feature folders.

GPU concurrency uses the same parameter names under `models.simulator.iceberg` and `models.simulator.glacier`. Interpreter, checkout and cache are shared. Node GPU selection uses `mcp.gpu_devices` locally or scheduler GPU requests on clusters. Only native adapters convert per-GPU concurrency into ms-pred's total count.

`predict_spectra` performs forward prediction. `predict_and_score_candidates` obtains missing spectra and ranks an explicit comparison set. `score_candidates` evaluates cached predictions on CPU and cannot start inference. `scoring.py` keeps scoring and viewer rendering in the scientific runtime. `get_jobs` monitors batches without loading large result payloads.

`scheduling.py` maintains detached local dispatch. `admission.py` implements route canaries and scoped environment holds. CPU jobs share PubChem responses and the network request budget. The driver reconciles resources once per tick, and Slurm accounting is batched. A bounded two-thread executor handles compatibility cache publication without blocking scheduling.

Kubernetes uses explicit context/namespace, persistent shared paths and finite Jobs. The coordinator owns API credentials; scientific pods publish state. Scheduler completion, Pod/exit status and results must agree before success. Preserve requests, identities, caches, logs and final artifacts when reconnecting or repairing a stage.
