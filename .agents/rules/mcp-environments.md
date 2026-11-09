---
trigger: always_on
---
# Portable Python environments

The CLI and report use the Python standard library. Scientific scoring uses an interpreter with `ms_pred`, `msbuddy`, and RDKit. Pass `--ms-pred-python` or set `MS_PRED_PYTHON`; `bash setup_envs.sh` creates a local venv when needed. Model skills may use independent Python interpreters. Never mutate a user-provided clone or require a particular environment manager.

The MCP server (`python -m msms_structure_elucidation.mcp`) needs only `mcp` and this package; install them in a small venv such as `.cache/mcp-venv`. It reaches the model environments only through the interpreter paths in `configs/local.yaml` (`models.simulator.python`, `models.denovo.frigid_python`). Host names, scheduler partitions, GPU types and paths belong in that uncommitted file, never in code, skills or `configs/default.yaml`.

Use one execution backend for all stages. Keep scientific interpreters, model checkouts, checkpoints, the PubChem index and prediction cache accessible on that host or cluster. Slurm/Kubernetes CPU and GPU jobs share the persistent job root. CPU scoring prepares viewer structures; GPU jobs release allocations before output decoding and ranking. Preserve caches and final artifacts, and collect remote results through the configured SSH connection before claiming local delivery.
