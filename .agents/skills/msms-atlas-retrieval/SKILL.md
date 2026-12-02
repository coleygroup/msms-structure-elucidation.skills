---
name: msms-atlas-retrieval
description: Search or download precomputed GLACIER or ICEBERG MS/MS spectra from the public PubChem atlas. Use for experimental spectrum matching by formula or precursor mass, or lookup by compound identifier.
---
# Public PubChem atlas retrieval

GLACIER and ICEBERG both provide public atlases of predicted MS/MS spectra for PubChem structures, excluding exact matches to NIST library structures. Use GLACIER by default and select ICEBERG when requested. Prefer stored spectra when they cover the required adduct and collision energies. Ranking then runs on CPU without GPU inference.

Use this skill to retrieve precomputed spectra or match experimental spectra against the public PubChem atlas. For fresh spectra, use `msms-predict`. For molecular fingerprint prediction or comparison, use `msms-mist-fingerprint` or `msms-fingerprint-compare`.

Read [saved pipeline answers](../../../docs/pipeline-preferences.md) and reuse the collision-energy unit, search route and intended model when their scope/context matches. Ask only for missing or conflicting choices and save the answers. For fresh prediction, confirm the exact checkpoint paths with `msms-setup`. With MCP connected, call `server_info` first and use its tools.

For an analysis without a supplied formula, follow [formula search](../../../docs/formula-search.md). Recommend BUDDY’s top three and reuse a matching user choice or ask once between that and mass filtering. For a single unknown with MCP, use `infer_formulas` after BUDDY is selected. Use `retrieve_atlas` or `search_pubchem_formulas` for atlas-first formula searches, and `search_pubchem_mass` for direct PubChem mass search with prediction. Keep the choice and its input context in the local preferences. For multiple unknowns, submit a saved queue through `elucidate_spectra` using [batch queue execution](../../../docs/mcp-execution.md#batch-queue-execution).

## Monitor progress and review early

Keep monitoring queued/running retrieval and prediction jobs, including detached runs and resource waits. With MCP, poll `get_job(job_id, wait_seconds=30)`; otherwise inspect the live process/scheduler, logs and output receipts. Use [msms-evidence-review](../msms-evidence-review/SKILL.md) on each stable per-feature result as it arrives and write its `evidence_review.json` while the remaining jobs continue. Do not wait for the full batch or consolidated report. Label incomplete coverage as provisional, revisit changed results, and verify final coverage and outputs before reporting completion. Follow [job monitoring and early review](../../../docs/job-monitoring.md).

## Choose the spectrum source

Use the confirmed model and checkpoint for gaps in coverage or explicit requests for fresh predictions. The ICEBERG atlas was generated with ICEBERG 2.1 trained on NIST'23. If a ranking combines atlas and local predictions with different or unverified weights, identify each source and explain that the scores may differ in comparability.

## Atlas lookup and retrieval

For a compound name, PubChem CID, SMILES or InChIKey, open **Explore the atlas** and select the adduct. Use **Download .ms** for a compound's spectra, **Download predicted spectra** for a formula MGF, or **Query spectra → Mass ± ppm** to search the stored library by precursor or neutral mass. [GLACIER WebUI](https://iceberg-ms.mit.edu/?model=glacier) · [ICEBERG WebUI](https://iceberg-ms.mit.edu/)

For a formula MGF from the GLACIER atlas:

```bash
curl --fail --location --get 'https://iceberg-ms.mit.edu/download_mgf' \
  --data-urlencode 'formula=C2H6O' --data-urlencode 'adduct=[M+H]+' \
  --data-urlencode 'model=glacier' --output C2H6O.glacier.mgf
```

To rank an experimental `.ms` file, pass the verified collision unit and the formula if known. Inspect raw/mzML acquisition metadata for the unit and energy settings first. Follow the [collision-energy procedure](../../../docs/collision-energy.md) and [formula search](../../../docs/formula-search.md).

```bash
msms-structure-elucidation run --input sample.ms --collision-unit eV \
  --formula C2H6O --output-dir results/sample
```

Add `--model iceberg` for the ICEBERG workflow. Use `--formulas-file` for several formulas, or `--atlas-mgf` with an offline export from the selected model for one formula. With MCP, call `retrieve_atlas` with `formula` or `formulas`, and set `model="iceberg"` for ICEBERG. For a batch, submit the arguments saved by `prepare_queue.py` to `elucidate_spectra`. Use `--atlas-only` or `atlas_only=true` for stored spectra only. Use `--fresh-predictions` or `search_pubchem_formulas(fresh_predictions=true, ...)` for fresh prediction throughout.

Match the verified adduct and all required energies at equal rounded integer eV. For stepped acquisition, require every component and score the composite once. When a formula MGF has structures but lacks a required condition, predict that pool at all verified energies with the same model. GLACIER can look up PubChem candidates for a formula and adduct without an atlas entry. For ICEBERG, report a missing entry and offer the existing PubChem prediction route. Report coverage gaps, the number of structures scored, and any checkpoint needed for fallback.

## Direct mass-only PubChem prediction

Use this route for a request to predict all PubChem mass matches, including GLACIER searches. It queries PubChem within the adduct-corrected neutral-mass window, skips formula prediction and atlas retrieval, and predicts all eligible structures for every matched formula. It is separate from the WebUI's mass-based atlas retrieval.

```bash
msms-structure-elucidation run --input sample.ms --collision-unit NCE \
  --mass-only --ms1-ppm 5 --model glacier --output-dir results/sample
```

Use the confirmed energy unit, ppm tolerance and model; select `--model iceberg` for fresh ICEBERG predictions. Configure the exact weights and model environment through `msms-setup`. With MCP, use `search_pubchem_mass` with `model`, `ppm` and `collision_unit`. The CLI `batch` command and this skill's `scripts/run.py` also accept `--mass-only`; the script takes `--spectrum` and `--output` in place of `--input` and `--output-dir`.

The default mass-search elements are C, H, N, O, P, S, F, Cl, Br, I, Si, B and Se (`CHNOPSClBrFISiBSe`); `--formula-elements` or MCP `elements` overrides them. Use one indexed mass-range search and batched CID properties, not theoretical formula enumeration. Check model support for requested elements. Reuse compatible raw predictions across unknowns with the shared prediction cache, and score each experimental spectrum separately. The route retains all eligible formulas and structures, preserves PubChem identifiers and mass errors, and ranks across formulas. `--top-k` controls the returned shortlist. Do not combine `--mass-only` with `--formula`, `--formulas-file`, `--atlas-mgf` or `--no-pubchem`; an input header formula is ignored with a warning. See the [technical guide](../../../docs/technical-guide.md#mass-only-pubchem-option) for filters, supported adducts and resumable prediction settings.

## Environment and results

If needed, clone [coleygroup/ms-pred](https://github.com/coleygroup/ms-pred) and follow its README **Install & setup** instructions for the host. Verify that the model interpreter imports `ms_pred`, `msbuddy` and `rdkit`; pass it with `--ms-pred-python` or `MS_PRED_PYTHON`. Save local paths in the uncommitted `configs/local.yaml`. `setup_envs.sh` is a CPU venv helper.

Inspect `retrieval.json`, including `formula_results`, energy pairs, source provenance and `qc`. Direct mass search also records candidate manifests, per-formula counts and `prediction_complete`. Empty searches are valid outcomes; incomplete lookups, missing required model assets and prediction failures must be reported explicitly. `no_atlas_coverage` can be followed by PubChem candidate prediction; review the spectrum and formula evidence before choosing FRIGID when no candidate formula is available.

Rank by mean entropy similarity across all supplied collision energies, excluding the precursor. Explained intensity and unmatched peaks support review; similarity is not identification probability. Flag positional isomers that these spectra cannot distinguish. For multiple unknowns, use the staged queue with the selected route and host-tuned worker/memory settings; the legacy CLI `batch` alone does not provide separate preparation, GPU and ranking queues.

Open `msms-visualize` and share its localhost URL as the primary result. The viewer supports paired-energy spectra, predicted fragments, candidate comparisons and saved review notes; the basic `report.html` provides a simpler offline report.
