# Agent analysis by batch size

Count the complete requested unknown set before starting agent work:

| Requested unknowns | Default agent work |
|---|---|
| Fewer than 10 | Review every stable result as it arrives, including strong matches and no-candidate outcomes. Keep the existing user-choice workflow for proposals and FRIGID. |
| 10 or more | Run automated preparation, prediction, entropy ranking and reporting. Skip agent evidence review, agent proposals and FRIGID unless explicitly requested. Do not open a review queue or ask per-feature follow-up questions by default. |

Use the original analysis scope, including requested features later excluded or failed. Do not recalculate the default from remaining jobs, a worker chunk, a reviewer assignment or a selected follow-up subset. For raw inputs, settle and freeze the feature inventory before choosing the default; raw-file count is not unknown count. Delegated tasks inherit the coordinator's batch policy.

Explicit instructions or matching saved user choices override these defaults for their recorded scope. A direct request to review selected features enables those reviews without enabling reviews for the whole batch. Agent proposals and FRIGID remain optional routes selected by the user. A large-batch review opt-in alone does not select de novo or require a follow-up question. Preserve and complete any already selected proposal/de novo work; the default never cancels an explicit request.

## Configuration and registration

`pipeline.evidence_review.enabled` accepts `auto`, `true` or `false`. `auto` applies the count rule. A user-selected override takes precedence. `mode: auto|main|delegate`, reviewer counts and task sizes control how enabled reviews run; they do not enable reviews on large batches. Reuse matching saved choices without asking again.

Register the entire requested batch with the workflow guard. Its default is automatic:

```bash
msms-workflow-guard start --session-id <session> --run-id <analysis> \
  --feature-ids requested_features.json --output-dir results/analysis
```

For an explicit review override, pass `--agent-review required` or `--agent-review skip` and `--policy-evidence <user-decision-artifact>`. This records the user instruction in state. When translating a matching saved configuration override, retain that configuration/answer artifact as evidence. The standard-library checker does not read the model host's YAML configuration itself.

An override can also be recorded on the run or an identified feature in `state.json`:

```json
{
  "agent_review": {
    "mode": "required",
    "source": "user",
    "reason": "The user requested evidence review for this scope.",
    "evidence": ["results/analysis/user-decision.json"]
  }
}
```

Use `mode: auto` for the inherited default. The checker uses the full frozen feature set in `request.json`; changing a state subset does not change the cutoff. `check` and `finish` report the resolved `agent_analysis` policy, and cached checks are invalidated when the effective review policy changes.

## Completion and reporting

Disabling agent review does not relax feature accounting, acquisition/model prerequisites, candidate/prediction coverage, terminal job receipts, final reports or explicit user-selected routes. Large-batch completion needs valid ranked/no-candidate results or documented exclusions/failures for every requested feature. It does not need invented `evidence_review.json` files or fabricated user `denovo: skip` decisions.

Generate an automated summary and viewer for a batch without agent review, and label the results as automated rankings that have not received agent evidence review. Preserve existing review history without presenting stale assessments as current. When reviews are enabled, keep their complete evidence, energy coverage and source-hash checks. Register and finish any explicitly requested de novo work even when agent review is disabled.
