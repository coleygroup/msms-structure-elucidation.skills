"""Freeze distinct experimental queries and complete formula datasets for queue validation.

This is an execution benchmark, not a held-out identification accuracy benchmark.
No reference structures are exposed to the ranking pipeline. Selection bounds the
formula workload; every record in each selected snapshot formula is retained.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset', type=Path, required=True)
    parser.add_argument('--formula-index', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--count', type=int, default=100)
    parser.add_argument('--min-candidates', type=int, default=100)
    parser.add_argument('--max-candidates', type=int, default=1000)
    args = parser.parse_args()
    import h5py
    args.output.mkdir(parents=True, exist_ok=False)
    spectra = args.output / 'spectra'
    spectra.mkdir()
    selected, seen, tested = [], set(), {}
    with (args.dataset / 'labels.tsv').open() as stream:
        labels = list(csv.DictReader(stream, delimiter='\t'))
    with h5py.File(args.dataset / 'spec_files.hdf5') as specs, \
            h5py.File(args.formula_index) as index, \
            h5py.File(args.output / 'formula-index.hdf5', 'w') as subset:
        for row in sorted(labels, key=lambda r:r['spec']):
            key, formula = row['inchikey'][:14], row['formula']
            if key in seen or row['ionization'] != '[M+H]+' or row['instrument'] != 'Orbitrap':
                continue
            if not re.fullmatch(r'(?:C|H|N|O|P|S)\d*(?:(?:C|H|N|O|P|S)\d*)*', formula):
                continue
            raw = specs[row['spec'] + '.ms'][0]
            raw = raw.decode() if isinstance(raw, bytes) else str(raw)
            blocks = [line for line in raw.splitlines() if line.startswith('>collision')]
            # Use measured units explicitly present in the source, never CE imputations.
            if not blocks or not all(re.fullmatch(r'>collision\s+[\d.]+\s+eV', line) for line in blocks):
                continue
            if formula not in tested:
                value = index[formula][0] if formula in index else None
                records = json.loads(value.decode() if isinstance(value, bytes) else value) if value else []
                tested[formula] = (value, len(records))
            value, count = tested[formula]
            if not args.min_candidates <= count <= args.max_candidates:
                continue
            if formula not in subset:
                subset.create_dataset(formula, data=[value], dtype=h5py.string_dtype())
            # Remove known identities while preserving all experimental peaks/energies.
            clean = '\n'.join(line for line in raw.splitlines() if not re.match(
                r'^[#>](?:formula|smiles|InChi|InChiKey|InChi\')\b', line, re.I)) + '\n'
            path = spectra / (row['spec'] + '.ms')
            path.write_text(clean)
            selected.append({'feature_id':row['spec'], 'ms_path':str(path.relative_to(args.output)),
                'formula':formula, 'collision_unit':'eV', 'instrument':'Orbitrap', 'status':'ready',
                'source_connectivity':key, 'source_spectrum_sha256':hashlib.sha256(raw.encode()).hexdigest(),
                'input_sha256':hashlib.sha256(clean.encode()).hexdigest(), 'snapshot_records':count,
                'formula_records_sha256':hashlib.sha256((value.decode() if isinstance(value,bytes) else value).encode()).hexdigest()})
            seen.add(key)
            if len(selected) == args.count:
                break
    if len(selected) != args.count:
        raise RuntimeError(f'Only {len(selected)} qualifying distinct experimental queries')
    with (args.output / 'manifest.csv').open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(selected[0]))
        writer.writeheader()
        writer.writerows(selected)
    provenance = {'scope':'execution validation; not identification accuracy', 'queries':len(selected),
        'distinct_connectivities':len(seen), 'source_dataset':str(args.dataset),
        'source_formula_index':str(args.formula_index), 'formula_selection_bounds':
        [args.min_candidates,args.max_candidates], 'candidate_cap_within_selected_formulas':None,
        'source_units':'explicit eV in every selected experimental collision block',
        'files':{str(p.relative_to(args.output)):hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in args.output.rglob('*') if p.is_file()}}
    (args.output / 'provenance.json').write_text(json.dumps(provenance,indent=2))
    print(json.dumps({k:v for k,v in provenance.items() if k!='files'}),flush=True)


if __name__ == '__main__':
    main()
