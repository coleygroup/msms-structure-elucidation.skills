# Choose formula prediction or mass filtering

When a formula or formula list is supplied, use it unless the user explicitly requests a mass-only search. Otherwise offer these two routes once for the current analysis, recommending **BUDDY top three**:

| Choice | Search |
| --- | --- |
| BUDDY top three (recommended) | Infer up to three ranked formulas with BUDDY/MSBuddy, then search candidate structures for each. |
| PubChem mass filtering | Skip formula prediction. Search the adduct-corrected neutral monoisotopic mass within the selected ppm tolerance, retain every eligible matched formula and structure, and rank them together. |

`pipeline.formula_search.strategy: buddy_top3` is a recommendation, not a user confirmation. Reuse an explicit request or a matching saved `formula_strategy` answer; otherwise ask before taking either route. Save `buddy_top3` or `pubchem_mass` with a dataset/analysis scope and input context under [pipeline preferences](pipeline-preferences.md). Save the selected `mass_tolerance` and `formula_elements` in the same scope. Do not ask again for unchanged inputs and an already selected route.

For BUDDY, use the returned ranking and search at most three distinct formulas. Record them as inferred hypotheses, not established identities. If no formula is returned, explain the outcome and offer mass filtering; do not silently switch routes. Both `run` and `batch` start formula searches with the selected model’s atlas. GLACIER is the default. Add `--model iceberg` to use ICEBERG. Add `--fresh-predictions` to predict the full PubChem candidate pool with the confirmed weights.

When a spectrum has no `>ionization` header, formula-guided searches evaluate supported singly charged adducts with BUDDY. The search uses the recorded polarity or charge sign when available and otherwise checks both polarities. Hypotheses are saved as formula–adduct pairs. If a formula was supplied, only hypotheses for that formula can resolve the adduct. A unique supported adduct is written to a separate spectrum for scoring, with the original input and inferred source recorded in `retrieval.json`. Zero or multiple supported adducts give `needs_adduct`. Confirm the adduct and add it to the spectrum header to continue. The mass-only route requires an explicit adduct so it can skip formula prediction.

With MCP connected, call `server_info` first. For a single unknown, after the user selects BUDDY, use `infer_formulas` to obtain up to three hypotheses without launching predictions. Pass the selected formulas to `retrieve_atlas` or `search_pubchem_formulas` for an atlas-first search. Set `fresh_predictions=true` in `search_pubchem_formulas` to predict the complete PubChem candidate pool. The user-selected mass-filtering route uses `search_pubchem_mass`. For multiple unknowns, generate a saved queue with written code and use `elucidate_spectra` with the selected `search` (`buddy_top3` or `mass`), following [batch queue execution](mcp-execution.md#batch-queue-execution). CPU workers apply that route and advance candidate preparation, missing GPU predictions and ranking without per-unknown agent dispatch. Poll every accepted job ID and apply the evidence-review workflow. If formula inference produces no hypothesis, retain that feature's explicit outcome and ask about a route change while unaffected queued work continues.

For direct formula-guided prediction, prefer the local [PubChem formula index](https://zenodo.org/records/18502041/files/pubchem_formulae_inchikey.hdf5?download=1) when available. Despite its filename, this HDF5 file contains SMILES/InChIKey pairs, so indexed formulas need no online structure query. Configure `models.retrieval.pubchem_formula_map`, pass `--pubchem-formula-map` to `run`/`batch`, or use the file discovered under the configured ms-pred checkout's `data/retrieval/pubchem`. Stage it where CPU preparation runs and verify its checksum during setup. Read one formula key at a time; do not enumerate the file or load a multi-gigabyte pickle. Scientific lookup uses the configured model interpreter with h5py and RDKit, a bounded HDF5 metadata cache and shared validation records.

The result retains the index path, SHA-256, dataset URL, candidate/exclusion counts and snapshot coverage. Stored InChIKeys remain available; absent PubChem CIDs are not invented. Formula/adduct mass checks apply separately to every unknown. If a formula is absent, the pipeline records that gap and uses the online formula search. Keep already completed results and their original candidate sources when adding an index during a campaign. Mass-only filtering continues to use the online mass query below.

## Mass-search elements and efficiency

The default allowed elements are **C, H, N, O, P, S, F, Cl, Br, I, Si, B and Se** (`CHNOPSClBrFISiBSe`). Override them with `--formula-elements` or the MCP `elements` argument. Keep the actual element filter, ppm window, adduct, exclusions and candidate counts in the result. Check support against the selected model/checkpoint before predicting elements outside its feature alphabet; report unsupported structures explicitly.

The search uses [PubChem's indexed monoisotopic-mass range query](https://pubchem.ncbi.nlm.nih.gov/docs/pug-rest-tutorial#by-mass), followed by property requests in batches of 500 CIDs and local element, charge, isotope and single-component filters. It does not enumerate combinations of elemental formulas. Broadening the element list adds eligible candidates to predict; it does not add a separate mass query per element. Do not hide a candidate cap or silently narrow the ppm/element settings to reduce work.

For example, after the user selects mass filtering and confirms these settings:

```bash
msms-structure-elucidation run --input sample.ms --collision-unit NCE \
  --mass-only --ms1-ppm 5 --formula-elements CHNOPSClBrFISiBSe \
  --model glacier --output-dir results/sample
```

Reuse matching PubChem candidate lists when available, preserving the original query and filters. Reuse compatible **raw predictions** across features through the [shared prediction cache](technical-guide.md#shared-predictions). Always score each unknown against its own measured spectra and review its evidence separately.
