# Monitor jobs and review results as they arrive

Before launching the analysis, register its requested inputs/features and every launched job using [workflow completion hooks](workflow-hooks.md). Maintain the session-owned state and current evidence artifacts as work progresses; the Stop hook checks these records before normal turn completion.

Follow [agent analysis by batch size](agent-analysis-policy.md): agent review is on by default below 10 requested unknowns and off at 10 or more. References below to reviews, reviewer queues and review-driven follow-ups apply only when enabled or explicitly requested. Large batches still require continuous execution monitoring, complete automated ranking and reports; they do not trigger per-feature review/de novo questions.

## Stay with running work

Launching a job, receiving an MCP job ID or starting a detached controller is the beginning of execution. Keep monitoring queued and running jobs until the requested work and outputs are verified, or the user explicitly pauses/stops the work. A resource wait is still active work to supervise. If user input is required, state the specific blocker and continue monitoring or reviewing unaffected work.

For multiple unknowns, first generate and save the input queue with written code, following [batch queue execution](mcp-execution.md#batch-queue-execution). With MCP, call `server_info`, then submit the saved batch through `elucidate_spectra`. Its CPU workers perform the selected formula/candidate/atlas steps, GPU workers consume missing predictions, and separate CPU workers rank each unknown. For payloads requiring bounded chunks, let a written feeder publish them and save the feature-to-job receipts. Do not use the agent's turn loop to dispatch each formula, retrieval, prediction or ranking dependency. A single unknown can use an individual tool with `wait_seconds=0`.

After launch, the agent monitors progress, reviews scientific evidence, resolves scoped scientific choices and repairs execution errors or verified stalls. Healthy workers obtain subsequent work and advance dependencies without agent intervention. When MCP is unavailable, use or write a runner with the same durable stage queues; the legacy CLI `batch` is a whole-feature process pool rather than separate CPU/GPU/ranking queues.

Poll `get_jobs(job_ids=[...])` from the saved acceptance receipts for batch counts, phases, errors and result paths. Inspect an individual result with `get_job(job_id, wait_seconds=30)` as needed. A parent can be preparing on CPU, waiting for cached spectra or a GPU, or scoring on CPU. Its `prediction_job` identifies the current internal GPU stage and `prediction_jobs` lists all dispatched groups. Inspect each child's scheduler state, exit code, archived errors and cancellation confirmation; a GPU stage completing does not complete the feature. See [MCP execution stages](mcp-execution.md). Without MCP, inspect the actual process or scheduler state, recent logs, exit status, progress counters and output receipts on the execution host. Use bounded, adaptive waits rather than a tight polling loop, and keep the user informed during long waits. Check GPU occupancy when jobs are waiting for resources; a runner labelled `running` does not prove that inference is executing.

Each monitoring pass should:

1. Refresh job states and feature counts, distinguishing queued, waiting for resources, computing, completed, failed and excluded entries.
2. Identify newly published per-feature results, inspect failures or stalled progress, and verify the underlying process/log evidence when status is stale.
3. Admit newly ready feature results to the review queue, collect and check individual reviewer handoffs, publish accepted reviews and refill free reviewer slots while the remaining jobs continue.
4. Resume monitoring after review. Do not end active supervision merely because the launcher returned or a background process remains alive.

Repair recoverable failures within the authorized scope and resume only the affected work, preserving completed results, confirmed weights and scientific settings. Explain issues that need the user's input; do not silently skip failed features or overwrite their evidence.

Check `scheduler-service.json` and admission holds alongside job phases. Long CPU-ready queues with idle GPUs indicate a scheduling/preparation bottleneck. Repair an environment hold, then use `resume_admission` with its scope and validation reason before retrying affected requests. Keep one current coordinator and configuration; use supported backend recovery controls instead of adding another dispatcher or ledger. Continue reviewing completed features while a resource or backend service is unavailable.

## Start evidence review before the batch finishes

Apply the workflow's agent review as soon as a stable per-feature result is available. Do not wait for every feature, the final batch summary or the consolidated report. Alternate monitoring with review so neither activity prevents progress on the other.

Use [msms-evidence-review](../.agents/skills/msms-evidence-review/SKILL.md) for direct or delegated assessment. Prefer completed per-feature results with settled candidate and energy coverage. A readable partial result can also support a **provisional** review, but record the missing coverage and do not treat its current rank as final. Use published results or stable snapshots rather than files being written. Compare matched/unmatched peaks and leading candidates across the supplied energies using its [evidence-review checklist](../.agents/skills/msms-evidence-review/references/evidence-review.md).

When delegating, keep a bounded pool of reviewers on disjoint features/small groups and retain all energies of a feature in the same assignment. The main agent monitors model jobs and reviewer progress, supplies immutable input snapshots and provenance, checks returned reasoning, and publishes accepted drafts with `msms-workflow-guard review-check --publish`. Reviewers write only their assigned drafts and return gaps/questions to the coordinator. Do not stop supervising work after dispatch or finalize while a requested review remains pending; review directly if a task fails or delegation is unavailable. Operational defaults and overrides are under `pipeline.evidence_review`.

Follow the skill's [continuous review queue](../.agents/skills/msms-evidence-review/references/review-queue.md): persist assignments and outcomes, deduplicate unchanged evidence and refill slots individually. Prioritize ready initial assessments and required refreshes over optional deeper follow-ups. Missing essential evidence produces a provisional draft and an explicit blocked dependency; release that reviewer to another ready feature until the dependency changes. Report distinct features with current accepted reviews separately from handoff counts and follow-up work.

Write `evidence_review.json` beside each feature's result. Record its job/feature ID, source result path and hash, review time, completion/coverage state, supporting and conflicting evidence, ambiguities and recommended next action. Keep the user's selected optional route separate from that assessment. Revisit provisional reviews and refresh any review whose source ranking, candidates or energy coverage changes; do not mark the whole batch reviewed because the first few features were inspected.

For weakly supported entries, present the available evidence and ask about agent proposals, FRIGID, both or skip as described in the workflow. Ask for ready entries or identified subsets while the rest of the batch continues. Reuse applicable saved choices and keep monitoring unaffected jobs while waiting for a new answer. A provisional weak match does not by itself authorize a new model run.

When stable `retrieval.json` files are available, open or export a partial viewer for those results, clearly labelled as partial, and refresh it as more features finish. For example:

```bash
msms-structure-elucidation visualize \
  --result results/feature-001/retrieval.json results/feature-002/retrieval.json \
  --export results/review-progress.html --title 'Partial MS/MS review'
```

This is an agent-invoked progress export. The final batch exporter may still wait until the batch ends; that does not delay per-feature evidence review or require calling the progress page a final report.

## Verify completion

Before reporting the requested task as complete, verify terminal process/job states and exit statuses, reconcile every input feature with its outcome, and confirm that the required rankings, evidence reviews and final report actually exist and can be read. Distinguish successful analyses, no-candidate outcomes, exclusions and unresolved failures. Report incomplete or failed coverage explicitly. A PID, a queued job, a pilot result or a progress page is not a completion receipt.
