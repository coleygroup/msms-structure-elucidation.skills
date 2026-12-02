"""Portable MS/MS elucidation CLI. Scientific work is delegated to ms-pred Python."""
from __future__ import annotations

import argparse
import csv
import concurrent.futures
from collections import Counter
import hashlib
import json
import math
import multiprocessing
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from msms_structure_elucidation import hostprobe
from msms_structure_elucidation.pubchem import DEFAULT_ELEMENTS
from msms_structure_elucidation.atlas import ATLAS_SOURCES, BASE_URL, AtlasNoEntry, download_mgf, validate_atlas_mgf
from msms_structure_elucidation.config import DEFAULT_MODEL, asset, choice, settings, gpu_workers_per_gpu, simulator_profile
from msms_structure_elucidation.report import write_report
from msms_structure_elucidation.spectrum import adduct_hypothesis, inspect_ms, mass_tolerance, with_adduct

_MODEL_SEMAPHORE = None


def _instrument(value: str | None) -> str | None:
    if not value:
        return None
    compact = value.upper().replace('-', '').replace(' ', '')
    if compact.startswith('ORBITRAP'):
        return 'Orbitrap'
    if 'QTOF' in compact:
        return 'QTOF'
    return {'QTOF': 'QTOF', 'ORBITRAP': 'Orbitrap', 'ITFT': 'IT-FT'}.get(compact, value)


def model_python(explicit: str | None) -> str:
    if explicit:
        path = Path(explicit).expanduser()
        # absolute(), not resolve(): resolving a venv's bin/python symlink would leave the venv.
        return str(path.absolute()) if path.exists() else shutil.which(explicit) or explicit
    if os.environ.get('MS_PRED_PYTHON'):
        return model_python(os.environ['MS_PRED_PYTHON'])
    try:
        import ms_pred  # noqa: F401
        return sys.executable
    except ImportError:
        pass
    for name in ('ms-gen', 'ms-pred'):
        conda = shutil.which('conda')
        if conda:
            probe = subprocess.run([conda, 'run', '-n', name, 'python', '-c',
                'import ms_pred; import sys; print(sys.executable)'], capture_output=True, text=True)
            if probe.returncode == 0:
                return probe.stdout.strip().splitlines()[-1]
    raise RuntimeError('ms-pred is unavailable. Set --ms-pred-python to a Python with ms_pred installed, or run bash setup_envs.sh.')


def worker(python: str, action: str, **kwargs):
    log_handle = kwargs.pop('log_handle', None)
    cwd = kwargs.pop('ms_pred_dir', None)
    if cwd:
        cwd = Path(cwd).expanduser().resolve()
        if not (cwd / 'src/ms_pred').is_dir():
            raise FileNotFoundError(f'Not an ms-pred checkout: {cwd}. Clone https://github.com/coleygroup/ms-pred and follow its README.')
    if action == 'pubchem-formula' and os.environ.get('MSMS_FEATURE_PREPARATION') == '1' and Path(python).absolute() == Path(sys.executable).absolute():
        from msms_structure_elucidation.pubchem_index import formula_candidates
        return formula_candidates(kwargs['formula'], kwargs['formula_map'], kwargs['precursor_mz'],
                                  kwargs['adduct'], kwargs['ms1_ppm'], kwargs.get('prediction_cache'))
    if action == 'simulate' and os.environ.get('MSMS_PREDICTION_CACHE_ONLY') == '1' and os.environ.get('MSMS_FEATURE_PREPARATION') == '1' and Path(python).absolute() == Path(sys.executable).absolute():
        from msms_structure_elucidation import worker as science
        values = dict(kwargs)
        values['smiles'] = json.loads(Path(values.pop('smiles_json')).read_text())
        if not values.pop('limit_images', False):
            values['top_k'] = None
        return science.simulate(**values)
    if cwd is None and Path(python).absolute() == Path(sys.executable).absolute():
        from msms_structure_elucidation import worker as science
        if action == 'rank':
            return science.rank(str(kwargs['spectrum']), str(kwargs['mgf']), kwargs['formula'],
                int(kwargs['top_k']), kwargs['experimental_unit'])
        if action == 'formula':
            return science.formula_candidates(str(kwargs['spectrum']), kwargs['experimental_unit'],
                ms1_ppm=float(kwargs.get('ms1_ppm') or 5.0), ms2_ppm=float(kwargs.get('ms2_ppm') or 10.0),
                config_path=kwargs.get('config_path'))
        if action == 'validate':
            return science.validate_smiles(json.loads(Path(kwargs['smiles_json']).read_text()), kwargs['formula'],
                                           bool(kwargs.get('keep_duplicates')), bool(kwargs.get('strip_stereo')))
        if action == 'atlas-smiles':
            return science.atlas_smiles(str(kwargs['mgf']))
        if action == 'atlas-info':
            return science.atlas_info(str(kwargs['mgf']), [int(x) for x in kwargs['energies'].split(',')],
                str(kwargs['spectrum']), kwargs['formula'], kwargs['experimental_unit'])
    cmd = ([python, '-m', 'msms_structure_elucidation.pubchem_index'] if action == 'pubchem-formula'
           else [python, '-m', 'msms_structure_elucidation.worker', action])
    for key, value in kwargs.items():
        if value is True:
            cmd.append('--' + key.replace('_', '-'))
        elif value is not None and value is not False:
            cmd += ['--' + key.replace('_', '-'), str(value)]
    env = os.environ.copy()
    env['PYTHONPATH'] = os.pathsep.join(x for x in (
        str(cwd / 'src') if cwd else None, str(Path(__file__).resolve().parents[1]), env.get('PYTHONPATH')) if x)
    if log_handle is not None:
        tail = ''
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, cwd=cwd) as process:
            while block := process.stdout.read1(4096):
                chunk = block.decode(errors='replace')
                log_handle.write(chunk)
                log_handle.flush()
                tail = (tail + chunk)[-20_000:]
            code = process.wait()
        if code:
            raise RuntimeError(f'{action} failed (exit {code}):\n{tail[-6000:]}')
        for line in reversed(tail.splitlines()):
            if line.startswith('RESULT_JSON='):
                return json.loads(line.removeprefix('RESULT_JSON='))
        raise RuntimeError(f'No worker result: {tail[-2000:]}')
    run = subprocess.run(cmd, capture_output=True, text=True, env=env, cwd=cwd)
    if run.returncode:
        raise RuntimeError(f'{action} failed (exit {run.returncode}):\n{run.stdout[-6000:]}\n{run.stderr[-6000:]}')
    for line in reversed(run.stdout.splitlines()):
        if line.startswith('RESULT_JSON='):
            return json.loads(line.removeprefix('RESULT_JSON='))
    raise RuntimeError(f'No worker result: {run.stdout[-2000:]}')


def _model_options(args, config: dict, default_model=DEFAULT_MODEL) -> dict:
    model_cfg = config.get('models', {}).get('simulator', {})
    model = getattr(args, 'model', None) or model_cfg.get('model') or default_model
    tuned = simulator_profile(model_cfg, model)
    def path_option(cli_value, env_name, configured):
        if cli_value:
            return str(Path(cli_value).expanduser().resolve())
        if env_name and os.environ.get(env_name):
            return str(Path(os.environ[env_name]).expanduser().resolve())
        return asset(configured, config)
    options = {'model': model,
        'ms_pred_dir': path_option(getattr(args, 'ms_pred_dir', None), 'MS_PRED_DIR', model_cfg.get('ms_pred_src')),
        'checkpoint': path_option(getattr(args, 'checkpoint', None), None, model_cfg.get('glacier_ckpt')),
        'gen_checkpoint': path_option(getattr(args, 'gen_checkpoint', None), None, model_cfg.get('gen_ckpt')),
        'inten_checkpoint': path_option(getattr(args, 'inten_checkpoint', None), None, model_cfg.get('inten_ckpt')),
        'cuda_devices': _devices(choice(getattr(args, 'cuda_devices', None), 'MSMS_CUDA_DEVICES', model_cfg.get('cuda_devices'))),
        'batch_size': choice(getattr(args, 'model_batch_size', None), None, tuned.get('batch_size', 128 if model == 'glacier' else 1)),
        'num_cpu_workers': choice(getattr(args, 'model_cpu_workers', None), None, tuned.get('num_cpu_workers', 4 if model == 'glacier' else 1)),
        'num_gpu_workers': choice(getattr(args, 'model_gpu_workers', None), None,
            gpu_workers_per_gpu(tuned, 1 if model == 'glacier' else 2,
                                model_cfg.get('cuda_devices') if model == 'iceberg' else None))}
    from msms_structure_elucidation.prediction_cache import cache_root
    options['prediction_cache'] = str(cache_root(getattr(args, 'prediction_cache', None) or
                                                asset(model_cfg.get('prediction_cache'), config))) \
        if model_cfg.get('reuse_predictions', True) and not getattr(args, 'no_prediction_cache', False) else None
    if model == 'glacier':
        if options['num_gpu_workers'] != 1 or tuned.get('prediction_processes_per_gpu', 1) != 1:
            raise ValueError('GLACIER uses one GPU worker and one prediction process per allocated GPU')
        options.update({key: choice(getattr(args, key, None), None, tuned.get(key, value)) for key, value in {
            'num_writers': 2, 'num_h5_chunks': 4, 'feat_cache_size': 256, 'sparse_k': 100}.items()})
    return options


def _pubchem_formula_map(args, config: dict, model_options: dict, *, required: bool = True) -> str | None:
    """Resolve an explicit index or the conventional file in the selected checkout."""
    supplied = getattr(args, 'pubchem_formula_map', None)
    configured = config.get('models', {}).get('retrieval', {}).get('pubchem_formula_map')
    path = str(Path(supplied).expanduser().resolve()) if supplied else asset(configured, config)
    if path:
        if required and not Path(path).is_file():
            raise FileNotFoundError(f'Configured PubChem formula index is missing: {path}')
        return path
    if model_options.get('ms_pred_dir'):
        discovered = Path(model_options['ms_pred_dir']) / 'data/retrieval/pubchem/pubchem_formulae_inchikey.hdf5'
        if discovered.is_file():
            return str(discovered)
    return None


def _devices(value) -> str | None:
    """CUDA_VISIBLE_DEVICES string; a YAML list such as [1] or [0, 1] becomes '1' or '0,1'."""
    if isinstance(value, (list, tuple)):
        return ','.join(str(item) for item in value) or None
    return None if value is None else str(value)


def _mgf_adduct(path: Path) -> str | None:
    """Adduct of the first spectrum in an atlas MGF."""
    try:
        with Path(path).open() as file:
            for line in file:
                if line.upper().startswith(('ADDUCT=', 'ION=')):
                    return line.split('=', 1)[1].strip()
    except OSError:
        pass
    return None


def _same_adduct(a: str, b: str) -> bool:
    norm = lambda s: s.replace(' ', '').replace(']1+', ']+').replace(']1-', ']-')
    return norm(a) == norm(b)


def _rank_atlas(python: str, atlas_model: str, **kwargs) -> dict:
    """Rank an MGF and label the shortlist with the atlas that supplied it."""
    ranked = worker(python, 'rank', **kwargs)
    for candidate in ranked['candidates']:
        candidate['source'] = ATLAS_SOURCES[atlas_model]
    return ranked


def _save(result: dict, out: Path, no_report=False) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / 'retrieval.json').write_text(json.dumps(result, indent=2, allow_nan=False))
    if not no_report:
        write_report(result, out / 'report.html')


def _simulate_shards(python: str, path: Path, mgf: Path | None, formula: str, unit: str,
                     out: Path, options: dict, instrument: str | None, shard_size: int,
                     top_k: int, smiles: list[str] | None = None,
                     prepare_only: bool = False) -> tuple[list[dict], int]:
    from msms_structure_elucidation.worker import sort_candidates
    if not options['ms_pred_dir']:
        raise FileNotFoundError('Set --ms-pred-dir or models.simulator.ms_pred_src to an ms-pred checkout for local model inference')
    required = ('checkpoint',) if options['model'] == 'glacier' else ('gen_checkpoint', 'inten_checkpoint')
    if not all(options.get(k) and Path(options[k]).is_file() for k in required):
        raise FileNotFoundError(f'{options["model"].upper()} checkpoints are required for prediction. Set them in configs/local.yaml or via CLI; see ms-pred README for public weights.')
    if smiles is None:
        if mgf is None:
            raise ValueError('Direct prediction requires a candidate SMILES list')
        smiles = worker(python, 'atlas-smiles', mgf=mgf)
    if not smiles:
        return [], 0
    if prepare_only:
        if options.get('prediction_cache') is None:
            raise ValueError('Separated preparation requires a shared prediction cache')
        from msms_structure_elucidation.preparation import record_request
        record_request(out, path, formula, unit, instrument, options, smiles, python)
        return [], 0
    shards = out / 'model_shards' / formula
    shards.mkdir(parents=True, exist_ok=True)
    leaders = []
    input_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    from msms_structure_elucidation.prediction_cache import cache_root, file_fingerprint, source_fingerprint
    root = cache_root(options.get('prediction_cache'))
    checkpoint_versions = {k: file_fingerprint(Path(options[k]), root) for k in required}
    implementation = source_fingerprint(Path(options['ms_pred_dir']) / 'src/ms_pred')
    scoring_code = hashlib.sha256(Path(__file__).with_name('worker.py').read_bytes()).hexdigest()
    for start in range(0, len(smiles), shard_size):
        chunk = smiles[start:start + shard_size]
        signature = hashlib.sha256(json.dumps([chunk, input_hash, formula, unit, instrument,
            {k: str(options.get(k)) for k in ('model', 'ms_pred_dir')},  # batch size, devices and workers do not change predictions
            checkpoint_versions, implementation, scoring_code, options.get('sparse_k', 100)], sort_keys=True).encode()).hexdigest()[:16]
        saved = shards / f'{start:08d}-{signature}.json'
        if saved.is_file() and options.get('prediction_cache', True) is not None:
            candidates = json.loads(saved.read_text())
        else:
            listing = shards / f'{start:08d}-{signature}.smiles.json'
            listing.write_text(json.dumps(chunk))
            if _MODEL_SEMAPHORE is None:
                candidates = worker(python, 'simulate', spectrum=path, smiles_json=listing,
                    formula=formula, experimental_unit=unit, output_dir=out,
                    instrument=instrument, top_k=top_k, limit_images=True,
                    force_recompute=mgf is None or options.get('prediction_cache', True) is None, **options)
            else:
                with _MODEL_SEMAPHORE:
                    candidates = worker(python, 'simulate', spectrum=path, smiles_json=listing,
                        formula=formula, experimental_unit=unit, output_dir=out,
                        instrument=instrument, top_k=top_k, limit_images=True,
                        force_recompute=mgf is None or options.get('prediction_cache', True) is None, **options)
            if len(candidates) != len(chunk):
                raise RuntimeError(f'{options["model"].upper()} returned {len(candidates)} predictions for {len(chunk)} structures')
            if mgf is None and {c['smiles'] for c in candidates} != set(chunk):
                raise RuntimeError('Prediction identities differ from the requested structures; shard was not saved')
            temp = saved.with_suffix('.tmp')
            temp.write_text(json.dumps(candidates, allow_nan=False))
            temp.replace(saved)
        if len(candidates) != len(chunk):
            raise RuntimeError(f'Incomplete prediction shard: {saved}')
        if mgf is None and {c['smiles'] for c in candidates} != set(chunk):
            raise RuntimeError(f'Prediction identities differ from the requested structures: {saved}')
        leaders = sort_candidates(leaders + candidates)[:top_k]
    return leaders, len(smiles)


def _check_search_options(args: argparse.Namespace) -> None:
    """Reject conflicting spectrum sources before any lookup or scientific work."""
    if getattr(args, 'fresh_predictions', False) and (getattr(args, 'atlas_only', False) or getattr(args, 'atlas_mgf', None)):
        raise ValueError('--fresh-predictions cannot be combined with --atlas-only or --atlas-mgf')
    if not getattr(args, 'mass_only', False):
        return
    for option in ('formula', 'formulas_file', 'atlas_only', 'atlas_mgf', 'no_pubchem', 'pubchem_fallback'):
        if getattr(args, option, None):
            raise ValueError('--mass-only cannot be combined with --' + option.replace('_', '-'))
    ppm = getattr(args, 'ms1_ppm', None)
    if ppm is not None and (not math.isfinite(ppm) or ppm <= 0):
        raise ValueError('--ms1-ppm must be positive and finite')


def _mass_formula_candidates(python: str, path: Path, group: dict, record: dict, unit: str,
                             out: Path, options: dict, instrument: str | None, shard_size: int,
                             top_k: int, prepare_only: bool = False) -> list[dict]:
    """Validate a PubChem formula group, preserve aliases, and predict every unique structure."""
    formula = group['formula']
    folder = out / 'pubchem_candidates'
    folder.mkdir(exist_ok=True)
    listing = folder / f'{formula}.input.json'
    listing.write_text(json.dumps([row['smiles'] for row in group['candidates']]))
    checked = group.get('validated_structures')
    if checked is None:
        checked = worker(python, 'validate', smiles_json=listing, formula=formula,
                         keep_duplicates=True, strip_stereo=True)
    by_input = {row['input_smiles']: row for row in checked}
    requested = {row['smiles'] for row in group['candidates']}
    if set(by_input) != requested or any(not row['formula_match'] for row in checked):
        record['rejected_structures'] = [row for row in checked if not row['formula_match']]
        raise RuntimeError(f'PubChem structures for {formula} failed complete SMILES/formula validation')
    provenance, model_identities = {}, {}
    for row in group['candidates']:
        validated = by_input[row['smiles']]
        identity = validated.get('model_inchikey') or validated['smiles']
        canonical = model_identities.setdefault(identity, validated['smiles'])
        entry = provenance.setdefault(canonical, {**row, 'smiles': canonical,
            'pubchem_smiles': [], 'pubchem_cids': [], 'pubchem_inchikeys': []})
        entry['pubchem_smiles'].append(row['smiles'])
        for key in ('pubchem_cids', 'pubchem_inchikeys'):
            entry[key] = sorted(set(entry[key]) | set(row[key]))
    manifest = folder / f'{formula}.json'
    manifest.write_text(json.dumps(list(provenance.values()), indent=2, allow_nan=False))
    record.update(candidate_manifest=str(manifest), candidate_structures=len(provenance), scored_structures=0)
    candidates, count = _simulate_shards(python, path, None, formula, unit, out, options,
                                        instrument, shard_size, top_k, sorted(provenance), prepare_only)
    for candidate in candidates:
        candidate.update({key: value for key, value in provenance[candidate['smiles']].items() if key != 'smiles'})
    record.update(scored_structures=count, status='ranked' if candidates else 'no_candidates')
    return candidates


def _pubchem_formula_group(args, config: dict, options: dict, python: str, formula: str,
                           data: dict, ppm: float, warnings: list[str]) -> dict:
    """Prefer the configured formula index and fall back to the online candidate list."""
    from msms_structure_elucidation import pubchem

    formula_map = _pubchem_formula_map(args, config, options)
    if formula_map:
        group = worker(python, 'pubchem-formula', formula=formula, formula_map=formula_map,
                       precursor_mz=data['parentmass'], adduct=data['adduct'], ms1_ppm=ppm,
                       prediction_cache=options.get('prediction_cache'), ms_pred_dir=options.get('ms_pred_dir'))
        if group is not None:
            return group
        warnings.append(f'{formula} is absent from the local PubChem snapshot; using the online formula search.')
    return pubchem.candidates_for_formula(formula, data['parentmass'], data['adduct'], ppm)


def _atlas_file(args, config: dict, out: Path, formula: str, model: str, adduct: str) -> Path:
    """Select the supplied export or download the formula into the model's cache."""
    if args.atlas_mgf:
        mgf = Path(args.atlas_mgf).resolve()
        validate_atlas_mgf(mgf, model)
        return mgf
    cache_dir = Path(getattr(args, 'atlas_cache_dir', None) or out / 'atlas').resolve()
    if model == 'glacier':
        cache_dir /= model
        supported = next((ion for ion in ('[M+H]+', '[M-H]-') if _same_adduct(adduct, ion)), None)
        if supported is None:
            raise AtlasNoEntry(f'GLACIER PubChem atlas does not offer adduct {adduct}')
        adduct = supported
    base_url = getattr(args, 'atlas_url', None) or config.get('models', {}).get('retrieval', {}).get('atlas_url', BASE_URL)
    return download_mgf(formula, adduct, cache_dir / f'{formula}_{adduct.replace("/", "_")}.mgf', base_url, model=model)


def run(args):
    _check_search_options(args)
    mass_only = getattr(args, 'mass_only', False)
    path = Path(args.input).expanduser().resolve()
    if path.suffix.lower() != '.ms':
        raise ValueError('Use a .ms spectrum. For raw or mzML input, run the preprocess/feature-detect skills first.')
    data = inspect_ms(path, args.collision_unit)
    config = settings(getattr(args, 'config', None))
    model_options = _model_options(args, config)
    atlas_only = getattr(args, 'atlas_only', False)
    model = model_options['model']
    direct_formulas = not mass_only and getattr(args, 'fresh_predictions', False)
    top_k = getattr(args, 'top_k', None) or config.get('models', {}).get('retrieval', {}).get('top_k', 10)
    shard_size = getattr(args, 'model_shard_size', None) or simulator_profile(
        config.get('models', {}).get('simulator', {}), model_options['model']).get('shard_size', 256)
    if shard_size < 1 or top_k < 1:
        raise ValueError('--model-shard-size and --top-k must be positive')
    out = Path(args.output_dir).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    result = {'input': str(path), 'parentmass': data['parentmass'], 'adduct': data['adduct'],
              'peaks': data['peaks'], 'spectra': data['spectra'], 'candidates': [], 'warnings': [],
              'collision_unit': data['collision_unit'], 'header_units': data['header_units'],
              'energy_mapping': data['energy_mapping'], 'status': 'running',
              'instrument': _instrument(getattr(args, 'instrument', None) or data['metadata'].get('instrumentation') or config.get('models', {}).get('simulator', {}).get('instrument')),
              'formula_results': [], 'config': config['_config_path'],
              'model_settings': model_options, 'search_mode': 'pubchem-mass' if mass_only else
              'pubchem-formulas' if direct_formulas else 'atlas'}
    if result['search_mode'] == 'atlas':
        result['atlas_model'] = model
        result['atlas_only'] = atlas_only
    if data.get('acquisition_mode') == 'stepped':
        result.update(acquisition_mode='stepped', stepped_collision=data['stepped_collision'])
    if data['header_units'] and data['header_units'] != [args.collision_unit]:
        result['warnings'].append(
            f"Collision headers say {', '.join(data['header_units'])}; using user-supplied {args.collision_unit}.")
    tolerance = mass_tolerance(result['instrument'])
    overrides = {k: getattr(args, k, None) for k in ('ms1_ppm', 'ms2_ppm')}
    tolerance.update({k: v for k, v in overrides.items() if v is not None})
    tolerance['source'] = 'user' if any(v is not None for v in overrides.values()) else 'instrument default'
    result['mass_tolerance'] = tolerance
    if tolerance['instrument'] == 'unknown' and tolerance['source'] != 'user':
        result['warnings'].append(
            f"Instrument not recognised; using Q-TOF mass tolerances ({tolerance['ms1_ppm']:g}/{tolerance['ms2_ppm']:g} ppm). "
            'Pass --instrument or --ms1-ppm/--ms2-ppm (Orbitrap: 5/10).')
    python_option = (getattr(args, 'ms_pred_python', None) or
                     asset(config.get('models', {}).get('simulator', {}).get('python'), config))
    selected_formulas = []
    if not mass_only:
        if getattr(args, 'formulas_file', None):
            selected_formulas = [x.strip() for x in Path(args.formulas_file).read_text().splitlines()
                                 if x.strip() and not x.startswith('#')]
        elif args.formula or data['metadata'].get('formula'):
            selected_formulas = [args.formula or data['metadata']['formula']]
    python = None
    inferred = None
    buddy_options = {'experimental_unit': args.collision_unit, 'ms1_ppm': tolerance['ms1_ppm'],
                     'ms2_ppm': tolerance['ms2_ppm'], 'config_path': getattr(args, 'config', None)}
    if not data['adduct']:
        if not mass_only:
            python = model_python(python_option)
            try:
                inferred = worker(python, 'formula', spectrum=path, **buddy_options)
            except (OSError, RuntimeError, ValueError) as exc:
                result.update(status='error', adduct_inference_error=str(exc))
                _save(result, out, args.no_report)
                raise RuntimeError(f'BUDDY adduct evaluation failed: {exc} (result: {out / "retrieval.json"})') from exc
            result['adduct_hypotheses'] = inferred
            data['adduct'] = adduct_hypothesis(inferred, selected_formulas)
        if not data['adduct']:
            result.update(status='needs_adduct', formula=next(iter(selected_formulas), None),
                          next_step='provide-adduct', prediction_complete=False)
            if mass_only:
                result['warnings'].append('PubChem mass filtering needs an explicit >ionization header.')
            else:
                result['warnings'].append('BUDDY did not resolve a unique adduct. Supply an >ionization header or review the recorded formula/adduct hypotheses.')
            if getattr(args, 'prepare_only', False):
                from msms_structure_elucidation.preparation import publish
                publish(out, result, args)
            _save(result, out, args.no_report)
            print(json.dumps({'output_dir': str(out), 'status': result['status'], 'warnings': result['warnings']}))
            return 0
        path = with_adduct(path, out / 'buddy_resolved_spectrum.ms', data['adduct'])
        result.update(adduct=data['adduct'], adduct_source='BUDDY', resolved_input=str(path))
    if not mass_only and python is None:
        python = model_python(python_option)
    formulas = []
    mass_groups = {}
    if mass_only:
        from msms_structure_elucidation import pubchem
        result['formula_source'] = 'PubChem mass matches (no formula prediction)'
        if data['metadata'].get('formula'):
            result['warnings'].append('Ignoring the input >formula for the mass-only PubChem search.')
        try:
            found = pubchem.mass_candidates(data['parentmass'], data['adduct'], tolerance['ms1_ppm'],
                                            getattr(args, 'formula_elements', None) or config.get('pipeline', {}).get('formula_search', {}).get('elements', DEFAULT_ELEMENTS))
        except (OSError, ValueError, RuntimeError) as exc:
            result.update(status='error', pubchem_mass_search={'complete': False, 'error': str(exc)})
            _save(result, out, args.no_report)
            raise RuntimeError(f'PubChem mass search failed: {exc} (result: {out / "retrieval.json"})') from exc
        manifest = out / 'pubchem_candidates.json'
        manifest.write_text(json.dumps(found, indent=2, allow_nan=False))
        result['pubchem_mass_search'] = {key: value for key, value in found.items() if key != 'formulas'}
        result['pubchem_mass_search']['candidate_manifest'] = str(manifest)
        mass_groups = {group['formula']: group for group in found['formulas']}
        formulas = list(mass_groups)
        result['formula_hypotheses'] = [{'formula': group['formula'], 'structures': len(group['candidates']),
            'ppm': group['candidates'][0]['mass_error_ppm'], 'source': result['formula_source']}
            for group in found['formulas']]
    elif getattr(args, 'formulas_file', None):
        formulas = selected_formulas
        result['formula_source'] = 'user list'
    elif args.formula or data['metadata'].get('formula'):
        formulas = [args.formula or data['metadata']['formula']]
        result['formula_source'] = 'provided' if args.formula else 'input'
    else:
        try:
            if inferred is None:
                inferred = worker(python, 'formula', spectrum=path, **buddy_options)
            formulas = [x['formula'] for x in inferred[:3]]
            result['formula_hypotheses'] = inferred
            result['formula_source'] = 'MSBuddy inferred'
        except Exception as exc:
            result['warnings'].append(f'Formula inference unavailable: {exc}')
            if not getattr(args, 'pubchem_fallback', False):
                result.update(status='error', formula_inference_error=str(exc))
                _save(result, out, args.no_report)
                raise RuntimeError(f'Formula inference failed: {exc} (result: {out / "retrieval.json"})') from exc
        if not formulas and getattr(args, 'pubchem_fallback', False) and not getattr(args, 'no_pubchem', False):
            formulas = pubchem_formulas(result, data, getattr(args, 'formula_elements', None) or
                                       config.get('pipeline', {}).get('formula_search', {}).get('elements', DEFAULT_ELEMENTS))
    formulas = list(dict.fromkeys(formulas))
    if any(not re.fullmatch(r'(?:[A-Z][a-z]?\d*)+', formula) for formula in formulas):
        raise ValueError('Use neutral molecular formulas in element-count notation, for example C6H12O6')
    if getattr(args, 'atlas_mgf', None) and len(formulas) > 1:
        raise ValueError('--atlas-mgf can only be used with one formula')
    result['formula'] = formulas[0] if formulas else None
    if not formulas:
        result['status'] = 'no_candidates' if mass_only else 'needs_formula'
        result['warnings'].append('No eligible PubChem structures matched the mass window and filters.' if mass_only else
            'No formula available. Supply --formula or --formulas-file, or obtain formula hypotheses from isotope/MS1 evidence. FRIGID also requires a formula.')
        if result.get('pubchem_formula_search') == 'none':
            result['next_step'] = 'review-frigid'
        elif not mass_only:
            result['next_step'] = 'choose-formula-or-mass-search'
    candidates = []
    operational_error = None
    for formula in formulas:
        record = {'formula': formula, 'status': 'running'}
        result['formula_results'].append(record)
        try:
            mgf = None
            if not (mass_only or direct_formulas):
                try:
                    mgf = _atlas_file(args, config, out, formula, model, data['adduct'])
                    coverage = worker(python, 'atlas-info', spectrum=path, mgf=mgf, formula=formula,
                        experimental_unit=args.collision_unit,
                        energies=','.join(str(row['model_energy_ev']) for row in data['energy_mapping']))
                    record.update(atlas_mgf=str(mgf), library_structures=coverage['library_structures'],
                                  missing_energies_ev=coverage['missing_energies_ev'])
                    if not coverage['library_structures']:
                        raise AtlasNoEntry(f'No usable {model.upper()} atlas structures for {formula}')
                except AtlasNoEntry as exc:
                    if atlas_only or model == 'iceberg':
                        raise
                    mgf = None
                    record.update(reason='atlas_entry_missing', atlas_coverage=str(exc))
            if mgf is None:
                record.setdefault('reason', 'mass_only_direct_prediction' if mass_only else 'formula_direct_prediction')
                if not mass_only:
                    mass_groups[formula] = _pubchem_formula_group(args, config, model_options, python, formula,
                                                                data, tolerance['ms1_ppm'], result['warnings'])
                    record['candidate_source'] = {key: mass_groups[formula][key] for key in
                        ('source', 'coverage_scope', 'formula_index', 'formula_index_sha256', 'dataset_url',
                         'index_records', 'excluded_records') if key in mass_groups[formula]}
                record['prediction_source'] = f'local {model.upper()}'
                record['pubchem_structures'] = len(mass_groups[formula]['candidates'])
                python = python or model_python(python_option)
                candidates.extend(_mass_formula_candidates(python, path, mass_groups[formula], record,
                    args.collision_unit, out, model_options, result['instrument'], shard_size, top_k,
                    getattr(args, 'prepare_only', False)))
                continue
            atlas_adduct = _mgf_adduct(mgf)
            if model == 'glacier' and not atlas_adduct:
                raise ValueError(f'GLACIER atlas MGF has no adduct metadata: {mgf}')
            if atlas_adduct and not _same_adduct(atlas_adduct, data['adduct']):
                record['atlas_adduct'] = atlas_adduct
            if atlas_only and 'atlas_adduct' in record:
                record.update(status='no_atlas_coverage', scored_structures=0, prediction_source=ATLAS_SOURCES[model],
                              reason=f'Atlas adduct {atlas_adduct} differs from experimental adduct {data["adduct"]}')
                continue
            if coverage['missing_energies_ev'] and atlas_only:
                result['warnings'].append(f'{formula}: some atlas structures lack the required rounded-eV energies '
                                          f'{coverage["missing_energies_ev"]}. Ranking requires every supplied energy.')
            if not atlas_only and (coverage['missing_energies_ev'] or 'atlas_adduct' in record):
                record['status'] = 'model_fallback'
                record['reason'] = 'atlas_lacks_adduct' if 'atlas_adduct' in record else 'no_exact_atlas_energy'
                record['prediction_source'] = f'local {model.upper()}'
                simulated, simulated_count = _simulate_shards(python, path, mgf, formula, args.collision_unit, out,
                    model_options, result['instrument'],
                    shard_size, top_k, coverage['smiles'], getattr(args, 'prepare_only', False))
                candidates.extend(simulated)
                record['status'] = 'ranked' if simulated else 'no_model_predictions'
                record['scored_structures'] = simulated_count
            else:
                if getattr(args, 'prepare_only', False):
                    # Atlas spectra are already predicted; leave experimental ranking
                    # to the independent CPU scoring queue, just like cache hits.
                    record.update(status='prepared_atlas', scored_structures=0,
                                  prediction_source=ATLAS_SOURCES[model])
                    continue
                ranked = _rank_atlas(python, model, spectrum=path, mgf=mgf, formula=formula,
                    top_k=top_k, experimental_unit=args.collision_unit)
                record['scored_structures'] = ranked['scored_structures']
                candidates.extend(ranked['candidates'])
                record['status'] = 'ranked' if ranked['candidates'] else 'no_comparable_candidates'
                record['prediction_source'] = ATLAS_SOURCES[model]
        except Exception as exc:
            if isinstance(exc, AtlasNoEntry):
                record.update(status='no_atlas_coverage', reason=str(exc), scored_structures=0,
                              prediction_source=ATLAS_SOURCES[model])
            elif isinstance(exc, ValueError) and str(exc).startswith('Formula/adduct precursor mismatch'):
                record['status'] = 'formula_incompatible'
                record['reason'] = str(exc)
            else:
                record['status'] = 'blocked_model_assets' if isinstance(exc, FileNotFoundError) and record.get('reason') in ('no_exact_atlas_energy', 'atlas_lacks_adduct', 'atlas_entry_missing', 'mass_only_direct_prediction', 'formula_direct_prediction') else 'error'
                record['error'] = str(exc)
                operational_error = exc
                break
    _finalize_result(result, data, candidates, operational_error, mass_only, direct_formulas, formulas, mass_groups, top_k, out)
    if getattr(args, 'prepare_only', False) and not operational_error:
        from msms_structure_elucidation.preparation import publish
        publish(out, result, args)
    _save(result, out, args.no_report)
    print(json.dumps({'output_dir': str(out), 'status': result['status'], 'formula': result['formula'],
        'candidates': len(result['candidates']), 'formula_results': result['formula_results'],
        'warnings': result['warnings']}, indent=2))
    if operational_error:
        raise RuntimeError(f'{operational_error} (result: {out / "retrieval.json"})') from operational_error
    return 0


def _finalize_result(result: dict, data: dict, candidates: list, operational_error, mass_only: bool,
                     direct_formulas: bool, formulas: list, mass_groups: dict, top_k: int, out: Path) -> None:
    """Publish the same ranking, accounting and peak evidence after either execution route."""
    from msms_structure_elucidation.worker import sort_candidates
    if operational_error:
        attempted = {row['formula'] for row in result['formula_results']}
        result['formula_results'].extend({'formula': formula, 'status': 'not_processed',
            'candidate_structures': len(mass_groups[formula]['candidates']) if formula in mass_groups else None,
            'reason': 'A previous formula failed; resume after resolving the error.'}
            for formula in formulas if formula not in attempted)
    result['candidates'] = sort_candidates(candidates)[:top_k]
    if result.get('atlas_model') == 'glacier':
        sources = {row.get('prediction_source') for row in result['formula_results']}
        if {ATLAS_SOURCES['glacier'], 'local GLACIER'} <= sources:
            warning = 'Ranking combines GLACIER atlas and local predictions. Unverified checkpoint equivalence can affect score comparability.'
            if warning not in result['warnings']:
                result['warnings'].append(warning)
    if result['candidates']:
        best = result['candidates'][0]
        result['formula'] = best['formula']
        result['atlas_mgf'] = next((r['atlas_mgf'] for r in result['formula_results'] if r['formula'] == best['formula'] and 'atlas_mgf' in r), None)
        scores = [c['entropy_similarity'] for c in result['candidates']]
        result['qc'] = {'experimental_collision_energies': len(data['spectra']), 'experimental_peaks': data['peaks'],
            'library_structures': sum(r.get('library_structures', 0) for r in result['formula_results']),
            'scored_structures': sum(r.get('scored_structures', 0) for r in result['formula_results']),
            'nonzero_top_scores': sum(s > 0 for s in scores), 'top_score_range': [min(scores), max(scores)],
            'top_energy_pairs': len(best['energy_alignment']),
            'top_predicted_peaks': sum(len(best['predicted_spectra'][key]) for key in
                {pair.get('prediction_key', pair.get('atlas_key')) for pair in best['energy_alignment']})}
        matched = {(str(p['ce']), p['mz']) for p in best['matched_peaks']}
        unexplained = [{'ce': ce, 'mz': mz, 'intensity': intensity} for ce, peaks in data['spectra'].items()
            for mz, intensity in peaks if (str(ce), mz) not in matched]
        result['review_evidence'] = {'best_candidate': best['smiles'], 'entropy_similarity': best['entropy_similarity'],
            'explained_intensity': best['explained_intensity'], 'matched_peak_count': len(best['matched_peaks']),
            'total_peak_count': data['peaks'], 'matched_peaks': best['matched_peaks'],
            'strongest_unexplained_peaks': sorted(unexplained, key=lambda p: p['intensity'], reverse=True)[:20],
            'weak_match_review_suggested': best['entropy_similarity'] < 0.5 or best['explained_intensity'] < 0.5 or len(best['matched_peaks']) < 10}
    result['status'] = ('blocked_model_assets' if operational_error and any(r['status'] == 'blocked_model_assets' for r in result['formula_results']) else
        'error' if operational_error else 'ranked' if candidates else
        result['status'] if result['status'] in ('needs_formula', 'needs_adduct') else 'no_atlas_coverage' if
        not mass_only and all(r['status'] == 'no_atlas_coverage' for r in result['formula_results']) else 'no_candidates')
    if mass_only or direct_formulas:
        result['prediction_complete'] = not operational_error and result['status'] != 'needs_adduct'
    if mass_only or direct_formulas or result.get('atlas_only'):
        result['scored_structures'] = sum(r.get('scored_structures', 0) for r in result['formula_results'])
    if result['status'] == 'no_atlas_coverage' and result.get('atlas_only'):
        result['warnings'].append(f'No {ATLAS_SOURCES[result["atlas_model"]]} entry matched the searched formulas and adduct.')
    elif result['status'] == 'no_atlas_coverage':
        result['next_step'] = 'iceberg-pubchem'
        result['warnings'].append(
            'No ICEBERG Atlas entry for the searched formulas. Predict their PubChem structures with ICEBERG: '
            f'review --result {out / "retrieval.json"} --proposals pubchem --model iceberg (add --formula to pick one).')

def pubchem_formulas(result: dict, data: dict, elements: str, limit: int = 3) -> list[str]:
    """When MSBuddy proposes nothing, take formulas of PubChem structures matching the precursor mass."""
    from msms_structure_elucidation import pubchem
    ppm = result['mass_tolerance']['ms1_ppm']
    try:
        found = pubchem.formulas_by_mass(data['parentmass'], data['adduct'], ppm, elements, limit=limit)
    except Exception as exc:
        result['warnings'].append(f'PubChem mass search failed: {exc}')
        return []
    if not found:
        result['pubchem_formula_search'] = 'none'
        result['warnings'].append(
            f'No {elements} formula of a PubChem structure lies within ±{ppm:g} ppm of the precursor. '
            'Review the spectrum (adduct, in-source fragment, isotope, noise) and decide whether to generate '
            'structures de novo with FRIGID (msms-denovo).')
        return []
    result['formula_hypotheses'] = found
    result['formula_source'] = found[0]['source']
    result['warnings'].append(
        f'MSBuddy proposed no formula; using PubChem mass matches ({", ".join(f["formula"] for f in found)}).')
    return [f['formula'] for f in found]


def proposal_file(args, result: dict, result_path: Path, formula: str) -> Path:
    """SMILES to review: an agent/user JSON list, or PubChem structures of the formula."""
    if args.smiles_json:
        return Path(args.smiles_json).resolve()
    from msms_structure_elucidation import pubchem
    smiles = pubchem.structures_for_formula(formula, args.max_structures)
    path = result_path.with_name(f'proposals_{args.proposals}_{formula}.json')
    path.write_text(json.dumps(smiles, indent=0))
    return path


def review(args):
    """Validate agent-proposed SMILES, reuse atlas matches, simulate absent structures."""
    result_path = Path(args.result).resolve()
    result = json.loads(result_path.read_text())
    if result.get('status') == 'needs_adduct':
        raise ValueError('Review requires an adduct; supply an >ionization header and rerun retrieval')
    spectrum = result.get('resolved_input') or result['input']
    config = settings(getattr(args, 'config', None))
    model = getattr(args, 'model', None) or result.get('model_settings', {}).get('model') or result.get('atlas_model')
    options = _model_options(argparse.Namespace(**{**vars(args), 'model': model}), config)
    formula = getattr(args, 'formula', None) or result.get('formula')
    if not formula:
        raise ValueError('Review needs a molecular formula; rerun retrieval with --formula')
    smiles_json = proposal_file(args, result, result_path, formula)
    proposals = json.loads(smiles_json.read_text())
    if not isinstance(proposals, list) or not all(isinstance(x, str) for x in proposals):
        raise ValueError('--smiles-json must contain a JSON array of SMILES strings')
    if not proposals:
        raise ValueError(f'No {getattr(args, "proposals", None) or "proposed"} structures found for {formula}')
    python = model_python(args.ms_pred_python)
    validated = worker(python, 'validate', smiles_json=smiles_json, formula=formula)
    valid = [c['smiles'] for c in validated if c['formula_match']]
    rejected = [c for c in validated if not c['formula_match']]
    if not valid:
        raise ValueError('No proposed SMILES matched the target formula')
    existing = list(result.get('candidates', []))
    atlas_mgf = next((r.get('atlas_mgf') for r in result.get('formula_results', []) if r['formula'] == formula), result.get('atlas_mgf'))
    if atlas_mgf and Path(atlas_mgf).exists() and not any(
            (row.get('missing_energies_ev') and not result.get('atlas_only')) or row.get('atlas_adduct')
            for row in result.get('formula_results', []) if row['formula'] == formula) \
            and _same_adduct(_mgf_adduct(Path(atlas_mgf)) or result.get('adduct', '[M+H]+'), result.get('adduct', '[M+H]+')):
        atlas = _rank_atlas(python, result.get('atlas_model', 'iceberg'), spectrum=spectrum, mgf=atlas_mgf,
                       formula=formula, top_k=100000,
                       experimental_unit=result['collision_unit'])
        atlas_candidates = atlas['candidates']
    else:
        atlas_candidates = []

    def key(candidate):
        # Stereo-insensitive identity: the public atlas stores SMILES without stereochemistry.
        inchikey = candidate.get('inchikey') or ''
        return inchikey[:14] if inchikey else candidate.get('canonical_smiles', candidate['smiles'])
    by_key = {key(c): c for c in atlas_candidates}
    connectivity = {c['smiles']: c.get('connectivity') or c['smiles'] for c in validated if c['formula_match']}
    seen = {key(c) for c in existing}
    added = []
    for smiles in valid:
        k = connectivity[smiles]
        if k in by_key and k not in seen:
            added.append(by_key[k]); seen.add(k)
    missing = []
    for smiles in valid:
        if connectivity[smiles] not in seen:
            missing.append(smiles); seen.add(connectivity[smiles])
    if missing:
        if not options['ms_pred_dir']:
            raise FileNotFoundError('Review simulation requires --ms-pred-dir or models.simulator.ms_pred_src')
        temp = result_path.parent / 'review_smiles.json'
        temp.write_text(json.dumps(missing))
        added.extend(worker(python, 'simulate', spectrum=spectrum,
            smiles_json=temp, formula=formula, output_dir=result_path.parent,
            experimental_unit=result['collision_unit'],
            instrument=_instrument(getattr(args, 'instrument', None) or result.get('instrument') or config.get('models', {}).get('simulator', {}).get('instrument')),
            **options))
    if added and result.get('next_step') == 'iceberg-pubchem':
        # The retrieval-time hint about missing atlas coverage is resolved now.
        result.pop('next_step', None)
        result['warnings'] = [w for w in result.get('warnings', []) if not w.startswith('No ICEBERG Atlas entry')]
    result['review'] = {'proposed': len(proposals), 'proposal_source': getattr(args, 'proposals', None) or 'smiles-json',
                        'formula_valid': len(valid),
                        'formula_rejected': rejected, 'atlas_reused': sum(c['source'].startswith('public') for c in added),
                        'simulated': sum(c['source'] in ('GLACIER', 'ICEBERG') for c in added),
                        'model_settings': options}
    from msms_structure_elucidation.worker import sort_candidates
    result['candidates'] = sort_candidates(existing + added)
    result_path.write_text(json.dumps(result, indent=2, allow_nan=False))
    write_report(result, result_path.parent / 'report.html')
    print(json.dumps(result['review'], indent=2))
    return 0 if valid else 2


def _feature_ids(path: str) -> set[str]:
    """Feature IDs from a text or CSV file: one per line, or the first column (a header row is skipped)."""
    rows = [line.split(',')[0].strip() for line in Path(path).expanduser().read_text().splitlines() if line.strip()]
    if rows and rows[0].lower() in ('feature_id', 'feature', 'id', 'row id'):
        rows = rows[1:]
    return set(rows)


def convert_mgf_command(args):
    from msms_structure_elucidation.mgf import convert_mgf
    manifest = convert_mgf(Path(args.input).expanduser().resolve(), Path(args.output_dir).expanduser().resolve(),
        args.collision_unit, args.energy, [Path(p).expanduser().resolve() for p in args.raw_mzxml or []] or None,
        args.instrument, args.ms2_rt_window, _feature_ids(args.feature_ids) if args.feature_ids else None,
        not args.no_ion_identity, args.ion_rt_window, args.elucidate_all_ions,
        feature_id_field=getattr(args, 'feature_id_field', None),
        stepped_energies=getattr(args, 'stepped_energies', None))
    statuses = Counter(r['status'] for r in manifest)
    print(json.dumps({'output_dir': str(Path(args.output_dir).resolve()), 'ready': statuses.pop('ready', 0),
        'needs_energy': statuses.pop('needs_energy', 0), **dict(statuses),
        'adducts': dict(Counter(r['adduct'] or 'unresolved' for r in manifest if r['status'] == 'ready'))}, indent=2))
    return 0


def _batch_feature(key, row, context: dict) -> dict:
    """Run one manifest feature; executes in a batch worker process."""
    args, out, cache = context['args'], context['out'], context['cache']
    feature_counts, formula_list_hash = context['feature_counts'], context['formula_list_hash']
    config_hash, asset_versions = context['config_hash'], context['asset_versions']
    feature, path = key
    name = ''.join(c if c.isalnum() or c in '._-' else '_' for c in feature)
    if feature_counts[feature] > 1 or name != feature:
        name += '__' + hashlib.sha256((feature + path).encode()).hexdigest()[:8]
    target = out / name
    try:
        old = json.loads((target / 'batch_state.json').read_text()) if (target / 'batch_state.json').exists() else {}
    except (OSError, ValueError):
        old = {}
    formula = None if getattr(args, 'mass_only', False) else row.get('formula') or None
    unit = row.get('collision_unit') or args.collision_unit
    if not unit:
        return {'feature_id': feature, 'status': 'needs_energy_unit', 'output_dir': str(target)}
    digest = hashlib.sha256()
    try:
        with Path(path).open('rb') as file:
            for block in iter(lambda: file.read(1024 * 1024), b''):
                digest.update(block)
    except OSError as exc:
        return {'feature_id': feature, 'status': 'error', 'output_dir': str(target), 'error': str(exc)}
    file_hash = digest.hexdigest()
    search_options = {key: getattr(args, key, None) for key in (
        'mass_only', 'ms1_ppm', 'ms2_ppm', 'formula_elements', 'no_pubchem', 'pubchem_fallback')}
    if getattr(args, 'atlas_only', False):
        search_options['atlas_only'] = True
    if getattr(args, 'fresh_predictions', False):
        search_options['fresh_predictions'] = True
    if not search_options['mass_only'] and context.get('model') == 'glacier':
        search_options.setdefault('fresh_predictions', False)
    signature = hashlib.sha256(json.dumps([file_hash, unit, formula,
        formula_list_hash, config_hash, asset_versions, args.model, args.ms_pred_dir,
        row.get('instrument') or args.instrument, args.cuda_devices, args.top_k, args.atlas_url, search_options],
        sort_keys=True).encode()).hexdigest()
    if old.get('signature') == signature and (target / 'retrieval.json').is_file() and not getattr(args, 'no_prediction_cache', False):
        previous = json.loads((target / 'retrieval.json').read_text())
        if previous.get('status') in ('ranked', 'needs_formula', 'no_atlas_coverage', 'no_candidates'):
            return {'feature_id': feature, 'status': previous['status'], 'output_dir': str(target), 'resumed': True}
    opts = argparse.Namespace(input=path, collision_unit=unit, output_dir=str(target), formula=formula,
        formulas_file=args.formulas_file, pubchem_formula_map=getattr(args, 'pubchem_formula_map', None),
        ms_pred_python=args.ms_pred_python, ms_pred_dir=args.ms_pred_dir,
        config=args.config, instrument=row.get('instrument') or args.instrument,
        cuda_devices=args.cuda_devices, model=args.model, checkpoint=args.checkpoint,
        gen_checkpoint=args.gen_checkpoint, inten_checkpoint=args.inten_checkpoint,
        model_batch_size=args.model_batch_size, model_shard_size=args.model_shard_size,
        model_cpu_workers=args.model_cpu_workers, model_gpu_workers=args.model_gpu_workers,
        prediction_cache=getattr(args, 'prediction_cache', None),
        no_prediction_cache=getattr(args, 'no_prediction_cache', False),
        **{key: getattr(args, key, None) for key in ('num_writers', 'num_h5_chunks', 'feat_cache_size', 'sparse_k')},
        atlas_mgf=None, atlas_cache_dir=str(cache), atlas_url=args.atlas_url,
        top_k=args.top_k, no_report=args.no_report, **search_options)
    try:
        run(opts)
        status = json.loads((target / 'retrieval.json').read_text())['status']
    except Exception as exc:
        status = 'error'
        error = str(exc)
    (target / 'batch_state.json').write_text(json.dumps({'signature': signature}))
    return {'feature_id': feature, 'status': status, 'output_dir': str(target), **({'error': error} if status == 'error' else {})}


def _batch_worker_init(model_semaphore) -> None:
    """Share one model-job limit across batch worker processes."""
    global _MODEL_SEMAPHORE
    _MODEL_SEMAPHORE = model_semaphore


def batch(args):
    _check_search_options(args)
    config = settings(args.config)
    config_hash = config['_config_digest']
    formula_list_hash = hashlib.sha256(Path(args.formulas_file).read_bytes()).hexdigest() if args.formulas_file else None
    model_options = _model_options(args, config)
    asset_versions = {key: (model_options[key], Path(model_options[key]).stat().st_size,
        Path(model_options[key]).stat().st_mtime_ns) for key in ('checkpoint', 'gen_checkpoint', 'inten_checkpoint')
        if model_options.get(key) and Path(model_options[key]).is_file()}
    formula_map = _pubchem_formula_map(args, config, model_options, required=False)
    if formula_map and Path(formula_map).is_file():
        stat = Path(formula_map).stat()
        asset_versions['pubchem_formula_map'] = (formula_map, stat.st_size, stat.st_mtime_ns)
    defaults = config.get('models', {}).get('batch', {})
    max_model_jobs = args.max_model_jobs or defaults.get('max_model_jobs', 1)
    min_free_gb = args.min_free_memory_gb if args.min_free_memory_gb is not None else defaults.get('min_free_memory_gb', 4)
    max_workers = args.max_workers or defaults.get('max_workers') or 'auto'
    if max_workers == 'auto':
        # Several features at once keep the GPU busy while others run formula, atlas and scoring steps.
        max_workers = hostprobe.batch_workers(hostprobe.cpu_threads(), hostprobe.ram_gb()[0],
                                              max_model_jobs, min_free_gb)
    if min(max_workers, max_model_jobs) < 1:
        raise ValueError('Batch worker counts must be positive')
    try:
        import psutil
    except ImportError as exc:
        raise RuntimeError('Batch memory checks require the batch extra: pip install .[batch]') from exc
    out = Path(args.output_dir).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    cache = out / 'atlas_cache'
    with Path(args.manifest).open(newline='') as file:
        rows = list(csv.DictReader(file))
    jobs = {}
    summary = []
    for row in rows:
        if row.get('status') and row['status'] != 'ready':
            summary.append({'feature_id': row.get('feature_id', ''), 'status': row['status'], 'output_dir': ''})
            continue
        path = row.get('ms_path') or row.get('input')
        if not path:
            continue
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            candidate = Path(args.manifest).expanduser().resolve().parent / candidate
        key = (row.get('feature_id') or candidate.stem, str(candidate.resolve()))
        jobs[key] = row
    feature_counts = Counter(feature for feature, _ in jobs)
    context = {'args': args, 'out': out, 'cache': cache, 'feature_counts': feature_counts,
               'formula_list_hash': formula_list_hash, 'config_hash': config_hash, 'asset_versions': asset_versions,
               'model': model_options['model']}
    # Processes, not threads: formula inference and atlas scoring are CPU-bound Python, and MSBuddy keeps
    # global state. Each worker loads ms-pred once and serves many features; spawn avoids forking threads.
    spawn = multiprocessing.get_context('spawn')
    with concurrent.futures.ProcessPoolExecutor(max_workers=max_workers, mp_context=spawn,
            initializer=_batch_worker_init, initargs=(spawn.BoundedSemaphore(max_model_jobs),)) as pool:
        pending = iter(jobs.items())
        active = {}
        exhausted = False
        while active or not exhausted:
            while len(active) < max_workers and not exhausted:
                available_gb = psutil.virtual_memory().available / 1024**3
                if available_gb - hostprobe.FEATURE_RAM_GB * len(active) < min_free_gb:
                    if not active:
                        for key, _ in pending:
                            summary.append({'feature_id': key[0], 'status': 'deferred_memory', 'output_dir': ''})
                        exhausted = True
                    break
                try:
                    key, row = next(pending)
                except StopIteration:
                    exhausted = True
                    break
                active[pool.submit(_batch_feature, key, row, context)] = key
            if active:
                done = next(concurrent.futures.as_completed(active))
                try:
                    summary.append(done.result())
                except Exception as exc:
                    summary.append({'feature_id': active[done][0], 'status': 'error',
                        'output_dir': '', 'error': str(exc)})
                del active[done]
    (out / 'batch_summary.json').write_text(json.dumps(summary, indent=2))
    with (out / 'batch_summary.csv').open('w', newline='') as file:
        writer = csv.DictWriter(file, fieldnames=['feature_id', 'status', 'output_dir', 'resumed', 'error'])
        writer.writeheader(); writer.writerows(summary)
    review = _batch_review_page(args, summary, out)
    print(json.dumps({'features': len(summary), 'max_workers': max_workers, 'status_counts': {s: sum(r['status'] == s for r in summary) for s in {r['status'] for r in summary}},
        'summary': str(out / 'batch_summary.csv'), 'reviewable_results': len(review.get('results', [])),
        **{k: v for k, v in review.items() if k != 'results'}}, indent=2))
    if args.serve and review.get('results'):
        visualize(argparse.Namespace(result=review['results'], ms_pred_python=args.ms_pred_python,
            port=0, atlas_mgf=None, export=None))
    return 1 if any(r['status'] == 'error' for r in summary) else 0


def _batch_review_page(args, summary: list[dict], out: Path) -> dict:
    """Final batch step: one self-contained review page across every finished feature."""
    results = sorted({str(Path(r['output_dir']) / 'retrieval.json') for r in summary
                      if r.get('output_dir') and (Path(r['output_dir']) / 'retrieval.json').is_file()})
    if not results:
        return {}
    serve = 'msms-structure-elucidation visualize --result ' + str(out / '*' / 'retrieval.json')
    info = {'results': results, 'review_viewer_command': serve}
    if args.no_review_page:
        return info
    page = out / 'review_report.html'
    try:
        code = visualize(argparse.Namespace(result=results, ms_pred_python=args.ms_pred_python, port=0,
            atlas_mgf=None, export=str(page), split_data=False, demo_reviews=False,
            title=f'MS/MS review: {out.name}'))
    except Exception as exc:  # the computed results stand; report why the page is missing
        code, error = 1, str(exc)
    else:
        error = f'visualize exited with {code}'
    if code or not page.is_file():
        print(f'Review page export failed ({error}); serve it with: {serve}', file=sys.stderr)
        return {**info, 'review_page_error': error}
    return {**info, 'review_page': str(page)}


def run_denovo(spectrum: str, formula: str, adduct: str, out_dir: Path, *, ms_pred_python: str,
               frigid_python: str, frigid_dir: str, mist_ckpt: str, dlm_ckpt: str, num_rounds: int = 0,
               top_k: int = 10, iceberg_gen_ckpt: str | None = None, iceberg_inten_ckpt: str | None = None,
               instrument: str | None = None, cuda_devices: str | None = None, stdout=None) -> dict:
    """Assign subformulae, then generate formula-constrained structures with FRIGID; returns denovo.json."""
    repo = Path(__file__).resolve().parents[2]
    frigid_py = Path(frigid_python).expanduser().absolute()
    frigid_dir = Path(frigid_dir).expanduser().resolve()
    for path in (frigid_py, frigid_dir / 'scripts/spec2mol_scaling.py', Path(mist_ckpt), Path(dlm_ckpt)):
        if not path.is_file():
            raise FileNotFoundError(f'Missing FRIGID asset: {path}. Run its setup script or supply a valid path.')
    if num_rounds:
        for path in (iceberg_gen_ckpt, iceberg_inten_ckpt):
            if not path or not Path(path).is_file():
                raise FileNotFoundError('ICEBERG refinement requires both checkpoint files')
    out_dir.mkdir(parents=True, exist_ok=True)
    subform = out_dir / 'subformulae'
    command = [ms_pred_python, str(repo / '.agents/skills/msms-subformulae/scripts/run.py'),
        '--spectrum', spectrum, '--formula', formula, '--adduct', adduct, '--output-dir', str(subform)]
    subprocess.run(command, cwd=repo, check=True, stdout=stdout, stderr=stdout)
    output = out_dir / 'denovo.json'
    command = [str(frigid_py), str(repo / '.agents/skills/msms-denovo/scripts/run.py'),
        '--spectrum', spectrum, '--formula', formula,
        '--adduct', adduct, '--subform-dir', str(subform),
        '--frigid-dir', str(frigid_dir), '--frigid-python', str(frigid_py),
        '--mist-ckpt', str(Path(mist_ckpt).resolve()),
        '--dlm-ckpt', str(Path(dlm_ckpt).resolve()),
        '--num-rounds', str(num_rounds), '--top-k', str(top_k),
        '--output', str(output)]
    if instrument:
        command += ['--instrument', instrument]
    if cuda_devices is not None:
        command += ['--cuda-devices', cuda_devices]
    if iceberg_gen_ckpt:
        command += ['--iceberg-gen-ckpt', str(Path(iceberg_gen_ckpt).resolve())]
    if iceberg_inten_ckpt:
        command += ['--iceberg-inten-ckpt', str(Path(iceberg_inten_ckpt).resolve())]
    subprocess.run(command, cwd=repo, check=True, stdout=stdout, stderr=stdout)
    return json.loads(output.read_text())


def denovo(args):
    """Run subformula assignment and the FRIGID adapter with explicit assets."""
    result_path = Path(args.result).resolve()
    result = json.loads(result_path.read_text())
    formula = result.get('formula')
    if not formula:
        raise ValueError('FRIGID requires a formula; rerun retrieval with --formula')
    if not result.get('adduct'):
        raise ValueError('FRIGID requires an adduct; supply an >ionization header and rerun retrieval')
    generated = run_denovo(result.get('resolved_input') or result['input'], formula, result['adduct'], result_path.parent,
        ms_pred_python=model_python(args.ms_pred_python), frigid_python=args.frigid_python,
        frigid_dir=args.frigid_dir, mist_ckpt=args.mist_ckpt, dlm_ckpt=args.dlm_ckpt,
        num_rounds=args.num_rounds, top_k=args.top_k, iceberg_gen_ckpt=args.iceberg_gen_ckpt,
        iceberg_inten_ckpt=args.iceberg_inten_ckpt)
    result['denovo_candidates'] = generated['candidates']
    result['denovo_source'] = 'FRIGID'
    result_path.write_text(json.dumps(result, indent=2, allow_nan=False))
    write_report(result, result_path.parent / 'report.html')
    print(json.dumps({'denovo_candidates': len(generated['candidates']),
                      'output': str(result_path.parent / 'denovo.json')}, indent=2))
    return 0


def visualize(args):
    """Open the separate, localhost-only fragment review skill."""
    python = model_python(args.ms_pred_python)
    command = [python, '-m', 'msms_structure_elucidation.visualize',
               '--result', *[str(Path(r).expanduser().resolve())
                             for r in ([args.result] if isinstance(args.result, str) else args.result)],
               '--port', str(args.port)]
    if args.atlas_mgf:
        command.extend(['--atlas-mgf', str(Path(args.atlas_mgf).expanduser().resolve())])
    if getattr(args, 'export', None):
        command.extend(['--export', str(Path(args.export).expanduser().resolve())])
        for flag in ('split_data', 'demo_reviews'):
            if getattr(args, flag, False):
                command.append('--' + flag.replace('_', '-'))
        if getattr(args, 'title', None):
            command.extend(['--title', args.title])
    env = os.environ.copy()
    env['PYTHONPATH'] = str(Path(__file__).resolve().parents[1]) + os.pathsep + env.get('PYTHONPATH', '')
    try:
        return subprocess.run(command, env=env).returncode
    except KeyboardInterrupt:
        return 0


def setup_command(args):
    from msms_structure_elucidation.hostsetup import setup
    config = {} if args.remote else settings(None)
    options = _model_options(args, config) if config else {}
    report = setup(args, options, model_python, config.get('models', {}).get('batch', {}))
    if args.json:
        print('SETUP_JSON=' + json.dumps(report, allow_nan=False))
    else:
        print(json.dumps(report, indent=2))
    return 0


def mcp_command(args):
    from msms_structure_elucidation.mcp.__main__ import main as serve
    argv = [flag for name in ('backend', 'config', 'job_root') if getattr(args, name)
            for flag in ('--' + name.replace('_', '-'), getattr(args, name))]
    return serve(argv)


def mcp_config_command(args):
    from msms_structure_elucidation.config import LOCAL_CONFIG, read_yaml
    from msms_structure_elucidation.hostsetup import client_entry, write_client_config
    execution = read_yaml(LOCAL_CONFIG).get('execution') if LOCAL_CONFIG.is_file() else None
    entry = client_entry(execution, args.python)
    if args.write:
        path = Path(args.write).expanduser().resolve()
        write_client_config(path, args.name, entry)
        print(f'Wrote {args.name} to {path}; reload MCP servers in the client to use it.')
    print(json.dumps({'mcpServers': {args.name: entry}}, indent=2))
    return 0


def _search_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the shared candidate-source and mass-tolerance options to run and batch."""
    parser.add_argument('--mass-only', action='store_true',
                        help='search all eligible PubChem mass matches, skip formula prediction and atlas retrieval, and predict every candidate')
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--atlas-only', action='store_true',
                        help='rank precomputed PubChem spectra without local prediction')
    source.add_argument('--fresh-predictions', action='store_true',
                        help='predict the PubChem candidate pool with the selected model weights')
    parser.add_argument('--ms1-ppm', type=float,
                        help='positive precursor/neutral-mass search tolerance in ppm (Q-TOF 10, Orbitrap 5 by default)')
    parser.add_argument('--ms2-ppm', type=float,
                        help='fragment tolerance for MSBuddy; unused with --mass-only')
    parser.add_argument('--formula-elements', default=None,
                        help=f'elements allowed in PubChem mass matches (default {DEFAULT_ELEMENTS})')
    parser.add_argument('--no-pubchem', action='store_true',
                        help='disable the PubChem fallback after MSBuddy; incompatible with --mass-only')
    parser.add_argument('--pubchem-fallback', action='store_true',
                        help='explicitly allow PubChem formula fallback when BUDDY finds no formula')


def main(argv=None):
    parser = argparse.ArgumentParser(prog='msms-structure-elucidation')
    sub = parser.add_subparsers(dest='command', required=True)
    workflow = sub.add_parser('workflow', help='register, inspect and finalize a session-scoped analysis', add_help=False)
    workflow.add_argument('workflow_args', nargs=argparse.REMAINDER)
    energy_inspector = sub.add_parser('inspect-energy', help='inspect scan-specific acquisition energies in mzML')
    energy_inspector.add_argument('--input', required=True)
    energy_inspector.add_argument('--precursor-mz', type=float)
    energy_inspector.add_argument('--rt-seconds', type=float)
    energy_inspector.add_argument('--rt-window', type=float, default=30)
    preferences = sub.add_parser('preferences', help='show pipeline settings or save user-confirmed answers')
    preferences.add_argument('--config', help='config file to read/update; default uncommitted configs/local.yaml')
    preferences.add_argument('--set', nargs=2, action='append', metavar=('KEY', 'VALUE'),
                             help='save a dotted setting key and JSON value or unquoted string; repeatable')
    preferences.add_argument('--answer', nargs=2, action='append', metavar=('QUESTION', 'VALUE'),
                             help='record a user answer or verified acquisition setting; repeatable')
    preferences.add_argument('--source', choices=['user', 'metadata'], default='user',
                             help='answer provenance; metadata needs exact acquisition evidence in context')
    preferences.add_argument('--scope', default='project', help='project or a stable dataset/spectrum label')
    preferences.add_argument('--context-json', default='{}',
                             help='JSON object identifying the inputs, host or weights to which answers apply')
    preferences.add_argument('--get', help='look up a confirmed question in the exact scope and context')
    command = sub.add_parser('run', help='rank atlas candidates or predict all PubChem mass matches for a .ms spectrum')
    command.add_argument('--input', required=True)
    command.add_argument('--collision-unit', required=True, choices=['NCE', 'eV'],
                         help='verified unit of all experimental collision labels')
    command.add_argument('--output-dir', required=True)
    command.add_argument('--prepare-only', action='store_true', help='CPU preparation only; publish prediction requests without running a model')
    command.add_argument('--formula', help='neutral molecular formula; otherwise inferred with MSBuddy')
    command.add_argument('--formulas-file', help='one neutral formula per line; all are searched')
    command.add_argument('--pubchem-formula-map', help='local PubChem formula-to-SMILES/InChIKey HDF5 snapshot')
    command.add_argument('--ms-pred-python', help='Python interpreter with ms_pred, msbuddy, RDKit')
    command.add_argument('--ms-pred-dir', help='ms-pred source checkout used as model working directory')
    command.add_argument('--config', help='shared YAML settings (default configs/default.yaml)')
    command.add_argument('--instrument', help='model instrument; otherwise .ms >instrumentation, then config')
    command.add_argument('--cuda-devices', help='GPU IDs, for example 0; or MSMS_CUDA_DEVICES')
    command.add_argument('--model', choices=['iceberg', 'glacier'], default=None,
                         help='select the model and its atlas for formula searches (default: GLACIER)')
    command.add_argument('--checkpoint')
    command.add_argument('--gen-checkpoint')
    command.add_argument('--inten-checkpoint')
    command.add_argument('--model-batch-size', type=int)
    command.add_argument('--model-cpu-workers', type=int, help='ms-pred num_cpu_workers')
    command.add_argument('--gpu-workers-per-gpu', '--model-gpu-workers', dest='model_gpu_workers', type=int, help='parallel prediction workers per allocated GPU')
    command.add_argument('--model-shard-size', type=int)
    command.add_argument('--atlas-mgf', help='local formula MGF for offline use')
    command.add_argument('--atlas-cache-dir', help='shared atlas cache, useful in batch runs')
    command.add_argument('--atlas-url')
    command.add_argument('--top-k', type=int)
    command.add_argument('--no-report', action='store_true')
    _search_arguments(command)
    reviewer = sub.add_parser('review', help='validate candidate SMILES and rerank via atlas or a local model')
    reviewer.add_argument('--result', required=True, help='retrieval.json from run')
    proposal_source = reviewer.add_mutually_exclusive_group(required=True)
    proposal_source.add_argument('--smiles-json', help='JSON array of proposed SMILES')
    proposal_source.add_argument('--proposals', choices=['pubchem'],
                                 help='predict PubChem structures of the formula (formula not in the ICEBERG Atlas)')
    reviewer.add_argument('--max-structures', type=int, default=500,
                          help='cap on --proposals structures (default 500)')
    reviewer.add_argument('--ms-pred-python')
    reviewer.add_argument('--ms-pred-dir')
    reviewer.add_argument('--config')
    reviewer.add_argument('--formula', help='target formula if result contains several hypotheses')
    reviewer.add_argument('--instrument')
    reviewer.add_argument('--cuda-devices')
    reviewer.add_argument('--model-batch-size', type=int)
    reviewer.add_argument('--model-cpu-workers', type=int, help='ms-pred num_cpu_workers')
    reviewer.add_argument('--gpu-workers-per-gpu', '--model-gpu-workers', dest='model_gpu_workers', type=int, help='parallel prediction workers per allocated GPU')
    reviewer.add_argument('--model', choices=['glacier', 'iceberg'], help='model override for additional predictions')
    reviewer.add_argument('--checkpoint', help='GLACIER checkpoint')
    reviewer.add_argument('--gen-checkpoint', help='ICEBERG generation checkpoint')
    reviewer.add_argument('--inten-checkpoint', help='ICEBERG intensity checkpoint')
    converter = sub.add_parser('convert-mgf', help='convert GNPS/MZmine MS2 entries to .ms and a batch manifest')
    converter.add_argument('--input', required=True)
    converter.add_argument('--output-dir', required=True)
    converter.add_argument('--collision-unit', required=True, choices=['NCE', 'eV'])
    converter.add_argument('--stepped-energies', type=float, nargs='+',
                           help='verified components of one stepped acquisition, in --collision-unit; not separate scans')
    converter.add_argument('--energy', type=float, help='confirmed energy override for entries without MS2 energy')
    converter.add_argument('--raw-mzxml', '--raw-spectra', nargs='+',
                           help='mzML/mzXML files or folders; activation energy is read from referenced MS2 scans, or from '
                                'MS2 scans matching the precursor and retention time in the SOURCE_FILE run')
    converter.add_argument('--feature-id-field', type=str.upper,
                           choices=['FEATURE_ID', 'SPECTRUMID', 'TITLE', 'SCANS'],
                           help='MGF header to use as feature ID; use SCANS for GNPS2 Everything Bagel row IDs')
    converter.add_argument('--feature-ids', help='file of feature IDs to convert (one per line or first CSV column); '
                                                 'ion identity still uses every feature in the MGF')
    converter.add_argument('--no-ion-identity', action='store_true',
                           help='skip adduct, multimer and in-source fragment annotation from co-eluting features')
    converter.add_argument('--ion-rt-window', type=float, default=3.0,
                           help='seconds within which features count as co-eluting for ion identity (default 3)')
    converter.add_argument('--elucidate-all-ions', action='store_true',
                           help='also convert in-source fragments, multimers and adducts the models do not support')
    converter.add_argument('--ms2-rt-window', type=float, default=30.0,
                           help='seconds around RTINSECONDS for precursor-matched MS2 scans (default 30)')
    converter.add_argument('--instrument')
    batcher = sub.add_parser('batch', help='run a feature manifest with shared atlas cache and bounded model jobs')
    batcher.add_argument('--manifest', required=True)
    batcher.add_argument('--output-dir', required=True)
    batcher.add_argument('--collision-unit', choices=['NCE', 'eV'], help='fallback when manifest has no unit')
    batcher.add_argument('--formulas-file')
    batcher.add_argument('--pubchem-formula-map', help='local PubChem formula-to-SMILES/InChIKey HDF5 snapshot')
    batcher.add_argument('--ms-pred-python')
    batcher.add_argument('--ms-pred-dir')
    batcher.add_argument('--config')
    batcher.add_argument('--instrument')
    batcher.add_argument('--cuda-devices')
    batcher.add_argument('--model', choices=['iceberg', 'glacier'])
    batcher.add_argument('--checkpoint')
    batcher.add_argument('--gen-checkpoint')
    batcher.add_argument('--inten-checkpoint')
    batcher.add_argument('--model-batch-size', type=int)
    batcher.add_argument('--model-cpu-workers', type=int, help='ms-pred num_cpu_workers')
    batcher.add_argument('--gpu-workers-per-gpu', '--model-gpu-workers', dest='model_gpu_workers', type=int, help='parallel prediction workers per allocated GPU')
    batcher.add_argument('--model-shard-size', type=int)
    batcher.add_argument('--atlas-url')
    batcher.add_argument('--top-k', type=int)
    _search_arguments(batcher)
    batcher.add_argument('--max-workers', type=int,
                         help='features processed at once (default: models.batch.max_workers, or auto from CPU threads and RAM)')
    batcher.add_argument('--max-model-jobs', type=int)
    batcher.add_argument('--min-free-memory-gb', type=float)
    batcher.add_argument('--no-report', action='store_true')
    batcher.add_argument('--no-review-page', action='store_true',
                         help='skip the final combined review_report.html (msms-visualize export)')
    batcher.add_argument('--serve', action='store_true',
                         help='after the batch, serve the interactive review viewer for every feature')
    generator = sub.add_parser('denovo', help='run optional FRIGID fallback for a retrieval result')
    generator.add_argument('--result', required=True)
    generator.add_argument('--ms-pred-python')
    generator.add_argument('--frigid-dir', required=True)
    generator.add_argument('--frigid-python', required=True)
    generator.add_argument('--mist-ckpt', required=True)
    generator.add_argument('--dlm-ckpt', required=True)
    generator.add_argument('--iceberg-gen-ckpt')
    generator.add_argument('--iceberg-inten-ckpt')
    generator.add_argument('--num-rounds', type=int, default=0)
    generator.add_argument('--top-k', type=int, default=10)
    cpu_plan = sub.add_parser('plan-cpu', help='plan CPU feature concurrency from explicit core/RAM budgets; read-only')
    cpu_plan.add_argument('--cpu-budget', type=float, required=True, help='cores available to CPU feature parents after headroom')
    cpu_plan.add_argument('--memory-budget-gb', type=float, required=True, help='GiB available to all resident CPU parents')
    cpu_plan.add_argument('--cpus-per-job', type=float, required=True, help='cores used or reserved by each feature job')
    cpu_plan.add_argument('--memory-per-job-gb', type=float, required=True, help='measured peak GiB per parent plus headroom')
    cpu_plan.add_argument('--max-jobs', type=int, help='optional explicit resident-job cap')
    installer = sub.add_parser('setup', help='probe this or a remote host, tune model inference, save configs/local.yaml')
    installer.add_argument('--ms-pred-python', help='interpreter with ms_pred for the benchmark')
    installer.add_argument('--ms-pred-dir', help='ms-pred checkout; saved to configs/local.yaml')
    installer.add_argument('--gen-checkpoint', help='ICEBERG generator; saved to configs/local.yaml')
    installer.add_argument('--inten-checkpoint', help='ICEBERG intensity model; saved to configs/local.yaml')
    installer.add_argument('--model', choices=['iceberg', 'glacier'])
    installer.add_argument('--checkpoint', help='GLACIER checkpoint')
    installer.add_argument('--benchmark-smiles', help='JSON array of representative unique SMILES, held fixed across tuning trials')
    installer.add_argument('--no-benchmark', action='store_true', help='save heuristic settings without timing inference')
    installer.add_argument('--json', action='store_true', help='print one SETUP_JSON= line')
    installer.add_argument('--remote', help='ssh destination (user@host or ~/.ssh/config alias) that runs the models')
    installer.add_argument('--remote-repo', help='this repository checked out on the remote host')
    installer.add_argument('--remote-python', help='remote interpreter with this package installed (default python3)')
    installer.add_argument('--remote-prefix', help='shell text run before remote commands, for example '
                           '"source ~/miniforge3/bin/activate ms-pred &&" or "srun --gres=gpu:1"')
    installer.add_argument('--ssh-option', action='append', help='extra ssh -o option; repeatable')
    installer.add_argument('--frigid-python', help='FRIGID environment interpreter; saved to configs/local.yaml')
    installer.add_argument('--frigid-dir', help='FRIGID checkout; saved to configs/local.yaml')
    installer.add_argument('--mist-checkpoint', help='MIST encoder checkpoint; saved to configs/local.yaml')
    installer.add_argument('--dlm-checkpoint', help='FRIGID DLM checkpoint; saved to configs/local.yaml')
    installer.add_argument('--scheduler', choices=['slurm'],
                           help='models run through a scheduler; without --slurm-partition, list partitions only')
    installer.add_argument('--slurm-partition')
    installer.add_argument('--slurm-account')
    installer.add_argument('--slurm-qos')
    installer.add_argument('--slurm-gpus', help='sbatch --gpus value for model jobs, such as 1 or <type>:1')
    installer.add_argument('--slurm-cpus', help='sbatch --cpus-per-task for model jobs')
    installer.add_argument('--slurm-mem', help='sbatch --mem for model jobs, such as 64G')
    installer.add_argument('--slurm-time', help='sbatch --time limit, such as 04:00:00')
    installer.add_argument('--slurm-cpu-cpus', help='--cpus-per-task for CPU-only jobs')
    installer.add_argument('--slurm-cpu-mem', help='--mem for CPU-only jobs')
    installer.add_argument('--slurm-requeue', action='store_true', help='submit with --requeue (preemptible partitions)')
    installer.add_argument('--slurm-setup', action='append',
                           help='shell line run at the start of each job, such as environment activation; repeatable')
    installer.add_argument('--slurm-arg', action='append', help='extra sbatch argument; repeatable')
    installer.add_argument('--mcp-job-root', help='MCP job directory root on the model host, such as a project or '
                                                 'scratch file system; saved to configs/local.yaml')
    serve = sub.add_parser('mcp', help='serve the model tools over MCP stdio on this host')
    serve.add_argument('--backend', choices=['local', 'slurm', 'kubernetes'], help='job backend; default mcp.backend')
    serve.add_argument('--config', help='workflow config; default configs/default.yaml with configs/local.yaml')
    serve.add_argument('--job-root', help='job directory root; default mcp.job_root')
    client = sub.add_parser('mcp-config', help='print or write the .mcp.json entry for the configured model host')
    client.add_argument('--name', default='msms-structure-elucidation', help='server name in .mcp.json')
    client.add_argument('--python', help='server interpreter for a local server (default: this interpreter)')
    client.add_argument('--write', nargs='?', const='.mcp.json', help='merge the entry into this .mcp.json')
    viewer = sub.add_parser('visualize', help='open a local interactive fragment review webpage')
    viewer.add_argument('--result', required=True, nargs='+',
                        help='retrieval.json produced by run or review; pass several to review all unknowns on one page')
    viewer.add_argument('--atlas-mgf', help='atlas MGF for legacy results without saved fragment IDs')
    viewer.add_argument('--ms-pred-python', help='Python with ms_pred, RDKit, and Flask')
    viewer.add_argument('--port', type=int, default=0, help='localhost port; 0 chooses a free port')
    viewer.add_argument('--export', help='write one self-contained read-only review page (HTML) and exit')
    viewer.add_argument('--split-data', action='store_true',
                        help='with --export: put the data in <name>.data.json.gz beside the page (for hosts with size limits)')
    viewer.add_argument('--demo-reviews', action='store_true',
                        help='with --export: let viewers try the review controls; notes stay in their browser')
    viewer.add_argument('--title', help='with --export: page title')
    for prediction_parser in (command, reviewer, batcher):
        prediction_parser.add_argument('--prediction-cache', help='shared raw prediction cache on the model host')
        prediction_parser.add_argument('--no-prediction-cache', action='store_true', help='recompute raw predictions')
        prediction_parser.add_argument('--num-writers', type=int, help='GLACIER HDF5 writers per prediction process')
        prediction_parser.add_argument('--num-h5-chunks', type=int, help='GLACIER HDF5 chunk files')
        prediction_parser.add_argument('--feat-cache-size', type=int, help='GLACIER feature cache budget per process')
        prediction_parser.add_argument('--sparse-k', type=int, help='GLACIER peaks retained per predicted spectrum')
    args = parser.parse_args(argv)
    try:
        if args.command == 'plan-cpu':
            from msms_structure_elucidation.mcp.cpu import plan_concurrency
            print(json.dumps(plan_concurrency(args.cpu_budget, args.memory_budget_gb, args.cpus_per_job,
                                             args.memory_per_job_gb, args.max_jobs), indent=2))
            return 0
        if args.command == 'workflow':
            from msms_structure_elucidation.workflow_guard import main as workflow_main
            return workflow_main(args.workflow_args)
        if args.command == 'inspect-energy':
            from msms_structure_elucidation.energy_metadata import inspect_energy
            print(json.dumps(inspect_energy(Path(args.input), args.precursor_mz, args.rt_seconds, args.rt_window), indent=2))
            return 0
        if args.command == 'preferences':
            from msms_structure_elucidation.preferences import command as preferences_command
            return preferences_command(args)
        return {'run': run, 'review': review, 'denovo': denovo,
                'visualize': visualize, 'convert-mgf': convert_mgf_command,
                'batch': batch, 'setup': setup_command, 'mcp': mcp_command,
                'mcp-config': mcp_config_command}[args.command](args)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f'Error: {exc}\n')

if __name__ == '__main__':
    sys.exit(main())
