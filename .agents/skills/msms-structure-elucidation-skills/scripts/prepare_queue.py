"""Save batch submission arguments and complete input accounting without running models."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
from pathlib import Path


def build_queue(rows: list[dict], base: Path, model: str, search: str,
                collision_unit: str | None = None, ppm: float | None = None,
                elements: str | None = None, top_k: int = 10, atlas_only: bool = False,
                fresh_predictions: bool = False) -> dict:
    """Embed ready spectra and preserve blocked/excluded rows for later reconciliation."""
    if top_k < 1 or (ppm is not None and (not math.isfinite(ppm) or ppm <= 0)):
        raise ValueError('top_k and ppm must be positive finite values')
    if atlas_only and search == 'mass':
        raise ValueError('--atlas-only uses formula search; use the atlas WebUI for mass-based atlas retrieval')
    if atlas_only and fresh_predictions:
        raise ValueError('Choose --atlas-only or --fresh-predictions')
    features, inventory = [], []
    seen = set()
    for number, row in enumerate(rows, 1):
        source = row.get('ms_path') or row.get('input') or ''
        key = str(row.get('feature_id') or Path(source).stem).strip()
        if not key or key in seen:
            raise ValueError(f'Row {number}: distinct, nonempty feature_id required ({key!r})')
        seen.add(key)
        status = row.get('status') or 'ready'
        record = {'feature_id': key, 'status': status, 'source_row': dict(row)}
        inventory.append(record)
        if status != 'ready':
            continue
        if not source:
            raise ValueError(f'{key}: ready feature has no ms_path or input')
        path = Path(source).expanduser()
        path = (base / path).resolve() if not path.is_absolute() else path.resolve()
        if path.suffix.lower() != '.ms':
            raise ValueError(f'{key}: convert the spectrum to .ms before queue preparation')
        unit = row.get('collision_unit') or collision_unit
        if unit not in ('NCE', 'eV'):
            raise ValueError(f'{key}: verified collision_unit NCE/eV required')
        raw = path.read_bytes()
        feature = {'feature_id': key, 'spectrum_ms': raw.decode('utf-8'),
                   'collision_unit': unit, 'top_k': top_k}
        for field in ('formula', 'instrument'):
            if row.get(field):
                feature[field] = row[field]
        if row.get('formulas'):
            formulas = json.loads(row['formulas'])
            if not isinstance(formulas, list) or not formulas or not all(
                    isinstance(formula, str) and formula.strip() for formula in formulas):
                raise ValueError(f'{key}: formulas must be a nonempty JSON array of formula strings')
            feature['formulas'] = formulas
        if search == 'mass' and (feature.get('formula') or feature.get('formulas')):
            raise ValueError(f'{key}: mass search must not supply explicit formulas')
        if ppm is not None:
            feature['ppm'] = ppm
        if elements is not None:
            feature['elements'] = elements
        features.append(feature)
        record.update(input_path=str(path), input_sha256=hashlib.sha256(raw).hexdigest(),
                      collision_unit=unit)
    if not inventory:
        raise ValueError('No requested features found')
    submission = {'features': features, 'model': model, 'search': search}
    if atlas_only:
        submission['atlas_only'] = True
    if fresh_predictions:
        submission['fresh_predictions'] = True
    return {'schema_version': 1, 'submission': submission,
            'inventory': inventory, 'counts': {'requested': len(inventory), 'ready': len(features),
                                             'not_ready': len(inventory) - len(features)}}


def main() -> None:
    """Generate an immutable queue payload from a converter manifest or selected .ms files."""
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--manifest', type=Path, help='CSV with feature_id, ms_path/input, status and collision_unit')
    source.add_argument('--input', type=Path, nargs='+', help='Selected .ms files; stems must be distinct')
    parser.add_argument('--model', choices=['iceberg', 'glacier'], default='glacier', help='Prediction model (default: GLACIER)')
    parser.add_argument('--search', choices=['buddy_top3', 'mass'], required=True, help='Confirmed search route')
    spectrum_source = parser.add_mutually_exclusive_group()
    spectrum_source.add_argument('--atlas-only', action='store_true', help='Rank precomputed spectra without model fallback')
    spectrum_source.add_argument('--fresh-predictions', action='store_true', help='Predict every PubChem candidate')
    parser.add_argument('--collision-unit', choices=['NCE', 'eV'], help='Verified fallback for rows missing a unit')
    parser.add_argument('--ppm', type=float, help='Confirmed precursor mass tolerance')
    parser.add_argument('--elements', help='Confirmed formula element filter')
    parser.add_argument('--top-k', type=int, default=10, help='Returned shortlist size, not a candidate search cap')
    parser.add_argument('--output', type=Path, required=True, help='New JSON file; existing queues are not overwritten')
    args = parser.parse_args()
    if args.manifest:
        manifest = args.manifest.expanduser().resolve()
        with manifest.open(newline='', encoding='utf-8-sig') as stream:
            rows = list(csv.DictReader(stream))
        base = manifest.parent
    else:
        rows = [{'ms_path': str(path.expanduser().resolve())} for path in args.input]
        base = Path.cwd()
    queue = build_queue(rows, base, args.model, args.search, args.collision_unit,
                        args.ppm, args.elements, args.top_k, args.atlas_only, args.fresh_predictions)
    queue['source_manifest'] = str(manifest) if args.manifest else None
    output = args.output.expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open('x', encoding='utf-8') as stream:
        json.dump(queue, stream, indent=2, allow_nan=False)
        stream.write('\n')
    print(json.dumps({'queue': str(output), **queue['counts']}))


if __name__ == '__main__':
    main()
