---
name: msms-structure-elucidation-skills
description: Coordinate end-to-end MS/MS molecular structure elucidation from spectra, feature exports, raw data or public dataset links through candidate search, spectral prediction, evidence review and an interactive report. Use when asked to elucidate unknown structures or run this skill collection.
---
# MS/MS structure elucidation

Use this skill as the entrypoint for one or many unknowns. Read the collection's [AGENTS.md](../../../AGENTS.md) and [scientific workflow](../../workflows/msms-elucidation.md) before starting. The workflow is the canonical scientific procedure; follow its input handling, model/search selection, energy handling, review and completion requirements.

Keep the full checkout, documentation and companion skills available together. If this skill was copied outside the checkout, locate the retained collection from the project's installation context and resolve repository references there. Use [msms-setup](../msms-setup/SKILL.md) for missing installation or configuration. With MCP connected, call `server_info` first and use its model tools.

## Establish scope

Accept experimental `.ms` spectra, feature-table/MGF exports, raw/mzML data, or public links with the requested files/features identified. Reuse supplied formulas, structures and acquisition context. Read [saved preferences](../../../docs/pipeline-preferences.md) and the applicable `configs/local.yaml`; reuse matching confirmations and ask only for missing or conflicting information. For a follow-up, inspect existing jobs, results, evidence reviews and saved viewer notes before launching more work. Route a narrowly scoped request directly to its relevant skill.

## Coordinate the workflow

Use GLACIER by default and ICEBERG when requested. Both models have public atlases of predicted spectra for PubChem structures, excluding exact matches to NIST library structures. Prefer the selected atlas for most searches so complete matches can be ranked on CPU without GPU inference. [Atlas retrieval](../msms-atlas-retrieval/SKILL.md)

Apply [agent analysis by batch size](../../../docs/agent-analysis-policy.md) to the full requested unknown set. Below 10 unknowns, keep the existing agent-review and user-selected follow-up workflow. At 10 or more, default to automated preparation, prediction, ranking and reporting; do not start agent reviews, proposals or FRIGID, or ask per-feature follow-up questions, unless explicitly requested. Reuse matching user choices and preserve original batch size across chunks and delegated tasks. Register the matching Stop-hook policy.

For multiple unknowns, first create or reuse written code to build a persistent queue from the requested input manifest. Use this skill's `scripts/prepare_queue.py` and the existing `elucidate_spectra` backend when available; follow [batch queue execution](../../../docs/mcp-execution.md#batch-queue-execution). CPU workers prepare formulas/candidates and look up suitable spectra in the selected atlas, GPU workers consume missing-prediction jobs, and separate CPU ranking workers score each unknown. Workers advance dependencies and take subsequent jobs automatically. Do not dispatch formula, retrieval, prediction and ranking calls yourself for each unknown or wait for one unknown before admitting another.

For a converted manifest with confirmed NCE, GLACIER and the selected BUDDY route:

```bash
python .agents/skills/msms-structure-elucidation-skills/scripts/prepare_queue.py \
  --manifest converted/manifest.csv --collision-unit NCE \
  --search buddy_top3 --output results/batch/queue.json
```

A formula-guided queue uses the selected atlas first. Apply `--atlas-only` for stored spectra only or `--fresh-predictions` for an explicit request for fresh prediction throughout. Use `--search mass --ppm <tolerance>` for direct PubChem mass filtering and fresh prediction. Submit the saved `submission` object with MCP `elucidate_spectra` after `server_info`. Preserve the inventory of every requested feature, including blocked/excluded rows. If the staged backend is unavailable, write or adapt a durable runner before launching. The legacy CLI `batch` overlaps whole-feature processes.

The agent owns scientific choices, evidence review and interpretation. Written code owns routine execution, dependency transitions, bounded retries and progress receipts. After launch, monitor the workers, review stable results as they arrive when agent review is enabled, and intervene in execution when an error or verified stall needs repair. Keep unaffected workers running while a scientific choice is pending.

Load specialized instructions as their work becomes relevant:

- Input preparation: [msms-feature-detect](../msms-feature-detect/SKILL.md), [msms-inspect](../msms-inspect/SKILL.md) or [msms-preprocess](../msms-preprocess/SKILL.md), under the workflow's conditions.
- Candidate search and prediction: [msms-atlas-retrieval](../msms-atlas-retrieval/SKILL.md) and [msms-predict](../msms-predict/SKILL.md), using the confirmed model and the workflow's formula/search policy.
- When agent review is enabled, every stable result: [msms-evidence-review](../msms-evidence-review/SKILL.md), including strong matches and no-candidate outcomes. Continuously refill available review slots from its ready-feature queue while monitoring remaining jobs; keep deeper follow-ups separate from initial review coverage.
- Optional routes selected by the user: [msms-structure-proposal](../msms-structure-proposal/SKILL.md), or [msms-subformulae](../msms-subformulae/SKILL.md) followed by [msms-denovo](../msms-denovo/SKILL.md). Follow the workflow's selection requirements, score generated candidates and apply the batch review policy to the new evidence.
- Presentation: [msms-visualize](../msms-visualize/SKILL.md), combining multiple unknowns in one report and preserving saved annotations.

Before an actual analysis, verify that [workflow completion hooks](../../../docs/workflow-hooks.md) are installed in the client analysis project; use setup to install missing handlers. Do not enable them merely for developing or maintaining the skills. Register and maintain the analysis under that guide. Keep supervising queued/running jobs under [job monitoring](../../../docs/job-monitoring.md), using the supported dispatcher. Apply the evidence-review skill's bounded delegation rules when relevant; retain responsibility for monitoring, accepted reviews and shared state.

## Deliver

Return ranked candidate records (`retrieval.json`), a current `evidence_review.json` for each feature whose agent review is enabled, and the rich interactive viewer as the primary result. Provide a verified clickable viewer URL or a shareable HTML export, labelling partial coverage. For an existing result:

```bash
msms-structure-elucidation visualize --result results/sample/retrieval.json
```

Report supported hypotheses, ambiguity, exclusions and unresolved failures. Verify feature accounting and required artifacts, then run `msms-workflow-guard finish` before claiming completion. Follow the workflow's pause/hold handling for unavailable evidence, resources or scoped user decisions.
