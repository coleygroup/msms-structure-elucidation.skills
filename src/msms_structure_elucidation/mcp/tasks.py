"""Model tasks run by the MCP job runner, and compact summaries of their results.

Every task reuses the CLI's model plumbing: ms-pred work goes through `cli.worker()` in the
ms-pred interpreter, FRIGID and MIST through their skill scripts in the FRIGID interpreter.
This module imports neither ms_pred nor torch, so the MCP server can load it in a light venv.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from msms_structure_elucidation import cli
from msms_structure_elucidation.config import DEFAULT_MODEL, asset
from msms_structure_elucidation.spectrum import inspect_ms
from msms_structure_elucidation.pubchem import DEFAULT_ELEMENTS

REPO = Path(__file__).resolve().parents[3]
MIST_SCRIPT = REPO / '.agents/skills/msms-mist-fingerprint/scripts/run.py'
SUBFORMULAE_SCRIPT = REPO / '.agents/skills/msms-subformulae/scripts/run.py'
INLINE_SPECTRUM = 'spectrum.ms'
# Pipeline tasks prepare and score on CPU; their internal inference jobs acquire GPUs separately.
KINDS = {'predict_spectra': 'pipeline', 'predict_and_score_candidates': 'pipeline',
         'score_candidates': 'cpu', 'generate_structures_frigid': 'gpu',
         'predict_fingerprint_mist': 'gpu', 'retrieve_atlas': 'pipeline', 'search_pubchem_mass': 'pipeline',
         'search_pubchem_formulas': 'pipeline', 'infer_formulas': 'cpu', 'model_inference': 'gpu',
         'elucidate_feature': 'pipeline', 'prepare_feature_list': 'cpu', 'score_prepared_feature': 'cpu',
         'publish_prediction_list': 'cpu', 'publish_prediction_group': 'cpu', 'build_prediction_group':'cpu'}


def _section(config: dict, name: str) -> dict:
    return config.get('models', {}).get(name, {}) or {}


def _file(path: str | None, config: dict) -> str | None:
    """Resolve a configured asset path; None when unset or missing."""
    resolved = asset(path, config) if path else None
    return resolved if resolved and Path(resolved).exists() else None


def _interpreter(path: str | None, config: dict) -> str | None:
    """A configured interpreter path, kept unresolved so a venv's symlinked python stays in its venv."""
    if not path:
        return None
    if not Path(path).is_absolute() and len(Path(path).parts)==1:
        return shutil.which(path)
    interpreter = Path(path).expanduser()
    if not interpreter.is_absolute():
        interpreter = Path(config['_config_path']).parent / interpreter
    return str(interpreter.absolute()) if interpreter.is_file() else None


def missing_assets(task: str, config: dict, model: str = DEFAULT_MODEL, num_rounds: int = 0,
                   fresh_predictions: bool = False) -> list[str]:
    """Config keys this server still needs for a task; empty when the task can run."""
    sim, denovo = _section(config, 'simulator'), _section(config, 'denovo')
    missing = []
    if task in ('predict_spectra','predict_and_score_candidates','score_candidates','search_pubchem_mass',
                'search_pubchem_formulas','elucidate_feature','infer_formulas','retrieve_atlas'):
        if not _interpreter(sim.get('python') or os.environ.get('MS_PRED_PYTHON'), config):
            missing.append('models.simulator.python')
    if task in ('predict_spectra', 'predict_and_score_candidates', 'score_candidates', 'search_pubchem_mass') or (
            task == 'search_pubchem_formulas' and fresh_predictions):
        if not _file(sim.get('ms_pred_src'), config):
            missing.append('models.simulator.ms_pred_src')
        keys = ('glacier_ckpt',) if model == 'glacier' else ('gen_ckpt', 'inten_ckpt')
        missing += [f'models.simulator.{key}' for key in keys if not _file(sim.get(key), config)]
    if task in ('generate_structures_frigid', 'predict_fingerprint_mist'):
        if not _interpreter(denovo.get('frigid_python'), config):
            missing.append('models.denovo.frigid_python')
        keys = ('frigid_src', 'mist_ckpt') + (('dlm_ckpt',) if task == 'generate_structures_frigid' else ())
        missing += [f'models.denovo.{key}' for key in keys if not _file(denovo.get(key), config)]
        if task == 'generate_structures_frigid' and num_rounds:
            for key, fallback in (('iceberg_gen_ckpt', 'gen_ckpt'), ('iceberg_inten_ckpt', 'inten_ckpt')):
                if not (_file(denovo.get(key), config) or _file(sim.get(fallback), config)):
                    missing.append(f'models.denovo.{key}')
    return missing


def model_identity(params: dict, config: dict) -> dict:
    """Fingerprint the selected model and accessible assets for one execution backend."""
    from msms_structure_elucidation.prediction_cache import file_fingerprint, source_fingerprint
    model = params.get('model') or _section(config, 'simulator').get('model') or DEFAULT_MODEL
    if params.get('atlas_only'):
        return {'model': model, 'config': config.get('_config_digest'), 'atlas_only': True,
                'adapter': source_fingerprint(Path(__file__).parents[1])}
    options = _simulator_options(config, model, None)
    keys = ('checkpoint',) if model == 'glacier' else ('gen_checkpoint', 'inten_checkpoint')
    root = Path(config.get('mcp', {}).get('job_root', 'results/mcp_jobs')).expanduser().resolve() / 'fingerprints'
    weights = {key: file_fingerprint(Path(options[key]), root) for key in keys
               if options.get(key) and Path(options[key]).is_file()}
    native = options.get('ms_pred_dir')
    return {'model': model, 'config': config.get('_config_digest'), 'weights': weights,
            'source': source_fingerprint(Path(native) / 'src/ms_pred')
                if native and (Path(native) / 'src/ms_pred').is_dir() else None,
            'adapter': source_fingerprint(Path(__file__).parents[1]), 'sparse_k': options.get('sparse_k', 100),
            'stepped_aggregation': params.get('stepped_aggregation') or config.get('pipeline', {}).get(
                'stepped_aggregation', 'sum_then_base_peak_normalize')}


def _ms_pred_python(config: dict) -> str:
    return cli.model_python(_section(config, 'simulator').get('python') or None)


def _scientific_call(command: list[str], config: dict, log, preparation: bool = False) -> dict:
    """Run CPU science in its configured interpreter with the current package source."""
    env = {**os.environ,'CUDA_VISIBLE_DEVICES':''}
    if preparation:
        env['MSMS_FEATURE_PREPARATION'] = '1'
    native = asset(_section(config,'simulator').get('ms_pred_src'),config)
    env['PYTHONPATH'] = str(Path(__file__).parents[2])+os.pathsep+env.get('PYTHONPATH','')
    if native:
        env['PYTHONPATH'] = str(Path(native)/'src')+os.pathsep+env['PYTHONPATH']
    done = subprocess.run(command,env=env,stdout=subprocess.PIPE,stderr=log,text=True)
    log.write(done.stdout);log.flush()
    if done.returncode:
        raise RuntimeError(f'Scientific CPU task exited {done.returncode}; inspect log.txt')
    for line in reversed(done.stdout.splitlines()):
        if line.startswith('RESULT_JSON='):
            return json.loads(line.removeprefix('RESULT_JSON='))
    raise RuntimeError('Scientific CPU task produced no result')


def _simulator_options(config: dict, model: str, devices: str | None) -> dict:
    """Keep per-GPU concurrency independent of the scheduler's allocated devices."""
    options = cli._model_options(argparse.Namespace(model=model), config)
    options['cuda_devices'] = devices
    return options


def _spectrum(params: dict, job_dir: Path) -> Path:
    inline = job_dir / INLINE_SPECTRUM
    path = inline if inline.is_file() else Path(params['spectrum_path'])
    if not path.is_file():
        raise FileNotFoundError(f'Spectrum not found on the server: {path}')
    return path


def _instrument(params: dict, metadata: dict, config: dict) -> str:
    """The forward-model instrument: the request, then the spectrum, then the config."""
    instrument = cli._instrument(params.get('instrument') or metadata.get('instrumentation')
                                 or _section(config, 'simulator').get('instrument'))
    if not instrument:
        raise ValueError('ICEBERG and GLACIER need an instrument: pass instrument (Orbitrap, QTOF, IT-FT or Unknown), '
                         'add >instrumentation to the spectrum, or set models.simulator.instrument')
    return instrument


def predict_spectra(params: dict, job_dir: Path, config: dict, devices: str | None, log) -> dict:
    listing = job_dir / 'smiles.json'
    listing.write_text(json.dumps(params['smiles']))
    options = _simulator_options(config, params['model'], devices)
    predictions = cli.worker(_ms_pred_python(config), 'predict', smiles_json=listing,
        collision_energies=','.join(str(value) for value in params['collision_energies']),
        collision_unit=params['collision_unit'], adduct=params['adduct'],
        instrument=_instrument(params, {}, config), fragments=bool(params.get('include_fragments')),
        **({'stepped': True} if params.get('stepped') else {}),
        **options)
    return {'model': params['model'].upper(), 'predictions': predictions}


def score_candidates(params: dict, job_dir: Path, config: dict, devices: str | None, log) -> dict:
    """Evaluate entropy similarity using complete cached predictions; never run inference."""
    if not config.get('_mcp_native_score'):
        return _scientific_call([_ms_pred_python(config), '-m', 'msms_structure_elucidation.mcp.scoring',
                                '--job', str(job_dir), '--cache-only'], config, log)
    if not _simulator_options(config, params['model'], None)['prediction_cache']:
        raise ValueError('score_candidates requires cached predictions; use predict_and_score_candidates to create them')
    previous = os.environ.get('MSMS_PREDICTION_CACHE_ONLY')
    os.environ['MSMS_PREDICTION_CACHE_ONLY'] = '1'
    try:
        result = predict_and_score_candidates(params, job_dir, config, None, log)
    finally:
        if previous is None:
            os.environ.pop('MSMS_PREDICTION_CACHE_ONLY', None)
        else:
            os.environ['MSMS_PREDICTION_CACHE_ONLY'] = previous
    return {**result, 'scoring_only': True}


def predict_and_score_candidates(params: dict, job_dir: Path, config: dict, devices: str | None, log) -> dict:
    """Prepare supplied candidates, predict missing spectra and rank against the unknown."""
    native_score = config.get('_mcp_native_score',False)
    if not native_score:
        return _scientific_call([_ms_pred_python(config),'-m','msms_structure_elucidation.mcp.scoring',
                                '--job',str(job_dir)],config,log)
    path = _spectrum(params, job_dir)
    data = inspect_ms(path, params['collision_unit'])
    python = _ms_pred_python(config)
    smiles, rejected = params['smiles'], []
    observed = {key: data[key] for key in ('parentmass', 'adduct', 'spectra', 'collision_unit', 'energy_mapping')}
    observed['input'] = str(path)
    if data.get('acquisition_mode') == 'stepped':
        observed.update(acquisition_mode='stepped', stepped_collision=data['stepped_collision'])
    formula = params.get('formula') or data['metadata'].get('formula')
    if not data['adduct']:
        from msms_structure_elucidation.spectrum import adduct_hypothesis, mass_tolerance, with_adduct
        from msms_structure_elucidation.worker import formula_candidates
        tolerance = mass_tolerance(_instrument(params, data['metadata'], config))
        hypotheses = formula_candidates(str(path), params['collision_unit'],
            ms1_ppm=tolerance['ms1_ppm'], ms2_ppm=tolerance['ms2_ppm'], config_path=str(job_dir / 'config.json'))
        adduct = adduct_hypothesis(hypotheses, [formula] if formula else None)
        observed['adduct_hypotheses'] = hypotheses
        if not adduct:
            return {**observed, 'status': 'needs_adduct', 'next_step': 'provide-adduct',
                    'formula': formula, 'candidates': [], 'rejected': []}
        path = with_adduct(path, job_dir / 'buddy_resolved_spectrum.ms', adduct)
        observed.update(adduct=adduct, adduct_source='BUDDY', resolved_input=str(path))
    if formula:
        listing = job_dir / 'proposed.json'
        listing.write_text(json.dumps(smiles))
        if native_score:
            from msms_structure_elucidation.worker import validate_smiles
            checked = validate_smiles(smiles,formula)
        else:
            checked = cli.worker(python, 'validate', smiles_json=listing, formula=formula)
        smiles = [row['smiles'] for row in checked if row['formula_match']]
        rejected = [row for row in checked if not row['formula_match']]
    if not smiles:
        return {**observed, 'status': 'no_candidates', 'formula': formula, 'candidates': [], 'rejected': rejected}
    listing = job_dir / 'smiles.json'
    listing.write_text(json.dumps(smiles))
    if native_score:
        from msms_structure_elucidation.worker import simulate
        options = _simulator_options(config,params['model'],devices)
        options.pop('ms_pred_dir',None)
        candidates = simulate(str(path),smiles,formula or '',experimental_unit=params['collision_unit'],
            output_dir=str(job_dir),instrument=_instrument(params,data['metadata'],config),top_k=params['top_k'],**options)
    else:
        candidates = cli.worker(python, 'simulate', spectrum=path, smiles_json=listing, formula=formula or '',
            experimental_unit=params['collision_unit'], output_dir=job_dir, instrument=_instrument(params, data['metadata'], config),
            top_k=params['top_k'], limit_images=True, **_simulator_options(config, params['model'], devices))
    result = {**observed, 'status': 'ranked' if candidates else 'no_candidates',
              'formula': formula, 'candidates': candidates, 'rejected': rejected,
              'scored_structures': len(candidates)}
    if native_score:
        from msms_structure_elucidation.visualize import write_structure_cache
        write_structure_cache(result,job_dir/'viewer_structures.json')
    return result


def retrieve_atlas(params: dict, job_dir: Path, config: dict, devices: str | None, log) -> dict:
    """Rank spectra from the selected PubChem atlas using the shared workflow service."""
    model = params.get('model') or _section(config, 'simulator').get('model') or DEFAULT_MODEL
    return _candidate_search(params, job_dir, config, devices, model, False, True)


def search_pubchem_mass(params: dict, job_dir: Path, config: dict, devices: str | None, log) -> dict:
    """Run mass or explicitly selected formula candidates using this job's allocated devices."""
    return _candidate_search(params, job_dir, config, devices, params['model'], not bool(params.get('formulas')), False)


def _candidate_search(params: dict, job_dir: Path, config: dict, devices: str | None,
                      model: str, mass_only: bool, no_report: bool) -> dict:
    """Call the workflow function directly; scientific subprocesses retain their own interpreters."""
    from msms_structure_elucidation.mcp.jobs import write_json
    from msms_structure_elucidation.mcp.pipeline import group_size
    path = _spectrum(params, job_dir)
    out = job_dir / 'retrieval'
    config_path = job_dir / 'config.json'
    if not config_path.is_file():
        write_json(config_path, config)
    listing = None
    if params.get('formulas'):
        listing = job_dir / 'formulas.txt'
        listing.write_text('\n'.join(params['formulas'])+'\n')
    args = argparse.Namespace(input=str(path), collision_unit=params['collision_unit'], output_dir=str(out),
        config=str(config_path), model=model, mass_only=mass_only, formula=params.get('formula'),
        formulas_file=str(listing) if listing else None, ms_pred_python=_ms_pred_python(config),
        ms1_ppm=params.get('ppm'), ms2_ppm=params.get('ms2_ppm'),
        formula_elements=params.get('elements', DEFAULT_ELEMENTS), top_k=params.get('top_k', 10),
        instrument=params.get('instrument'), cuda_devices=devices or '',
        model_shard_size=None if params.get('atlas_only') else params.get('shard_size') or group_size(config, model),
        no_report=no_report, atlas_mgf=None, atlas_only=params.get('atlas_only', False),
        fresh_predictions=params.get('fresh_predictions', False),
        no_pubchem=False, pubchem_fallback=False)
    code = cli.run(args)
    result_path = out / 'retrieval.json'
    if code or not result_path.is_file():
        raise RuntimeError(f'Candidate search failed ({code}); see {result_path} and log.txt')
    return {**json.loads(result_path.read_text()), 'retrieval_path': str(result_path),
            'report_path': str(out / 'report.html')}


def infer_formulas(params: dict, job_dir: Path, config: dict, devices: str | None, log) -> dict:
    """Return BUDDY's top three hypotheses without candidate retrieval or spectral prediction."""
    from msms_structure_elucidation.spectrum import adduct_hypothesis, mass_tolerance
    path = _spectrum(params, job_dir)
    data = inspect_ms(path, params['collision_unit'])
    instrument = params.get('instrument') or data['metadata'].get('instrumentation')
    tolerance = mass_tolerance(instrument)
    for key in ('ms1_ppm', 'ms2_ppm'):
        if params.get(key) is not None:
            tolerance[key] = params[key]
    hypotheses = cli.worker(_ms_pred_python(config), 'formula', spectrum=path,
        experimental_unit=params['collision_unit'], ms1_ppm=tolerance['ms1_ppm'], ms2_ppm=tolerance['ms2_ppm'],
        config_path=job_dir / 'config.json', ms_pred_dir=asset(_section(config, 'simulator').get('ms_pred_src'), config))
    formula = data['metadata'].get('formula')
    applicable = [row for row in hypotheses if not formula or row['formula'] == formula]
    adduct = data['adduct'] or adduct_hypothesis(applicable)
    result = {'input': str(path), 'adduct': adduct, 'formula_hypotheses': applicable[:3] if adduct else [],
              'mass_tolerance': tolerance, 'status': 'ranked' if applicable else 'needs_formula'}
    if not data['adduct']:
        result.update(adduct_hypotheses=hypotheses)
        if not adduct:
            result.update(status='needs_adduct', next_step='provide-adduct')
        else:
            result['adduct_source'] = 'BUDDY'
    return result


def _adduct(params: dict, metadata: dict) -> str:
    adduct = params.get('adduct') or metadata.get('ionization')
    if not adduct:
        raise ValueError('Supply the adduct from BUDDY or an explicit spectrum ionization header')
    return adduct


def generate_structures_frigid(params: dict, job_dir: Path, config: dict, devices: str | None, log) -> dict:
    path = _spectrum(params, job_dir)
    metadata = inspect_ms(path, 'eV')['metadata']
    sim, denovo = _section(config, 'simulator'), _section(config, 'denovo')
    return cli.run_denovo(str(path), params['formula'], _adduct(params, metadata), job_dir / 'denovo',
        ms_pred_python=_ms_pred_python(config), frigid_python=_interpreter(denovo['frigid_python'], config),
        frigid_dir=_file(denovo['frigid_src'], config), mist_ckpt=_file(denovo['mist_ckpt'], config),
        dlm_ckpt=_file(denovo['dlm_ckpt'], config), num_rounds=params['num_rounds'], top_k=params['top_k'],
        iceberg_gen_ckpt=_file(denovo.get('iceberg_gen_ckpt'), config) or _file(sim.get('gen_ckpt'), config),
        iceberg_inten_ckpt=_file(denovo.get('iceberg_inten_ckpt'), config) or _file(sim.get('inten_ckpt'), config),
        instrument=params.get('instrument'), cuda_devices=devices or '', stdout=log)


_READ_MIST = '''import h5py, json, sys
with h5py.File(sys.argv[1]) as h5:
    probs = h5['fp_probs'][()]
    print('RESULT_JSON=' + json.dumps([round(float(p), 5) for p in probs[0]] if len(probs) else None))
'''


def predict_fingerprint_mist(params: dict, job_dir: Path, config: dict, devices: str | None, log) -> dict:
    path = _spectrum(params, job_dir)
    metadata = inspect_ms(path, 'eV')['metadata']
    adduct, denovo = _adduct(params, metadata), _section(config, 'denovo')
    frigid_python = _interpreter(denovo['frigid_python'], config)
    subform = job_dir / 'subformulae'
    subprocess.run([_ms_pred_python(config), str(SUBFORMULAE_SCRIPT), '--spectrum', str(path), '--formula',
                    params['formula'], '--adduct', adduct, '--output-dir', str(subform)],
                   cwd=REPO, check=True, stdout=log, stderr=subprocess.STDOUT)
    output = job_dir / 'mist_fingerprint.hdf5'
    command = [frigid_python, str(MIST_SCRIPT), '--spectrum', str(path), '--formula', params['formula'],
               '--subform-dir', str(subform), '--adduct', adduct, '--fp-threshold', str(params['threshold']),
               '--frigid-dir', _file(denovo['frigid_src'], config), '--mist-ckpt', _file(denovo['mist_ckpt'], config),
               # MIST runs torch in-process, where the job's visible GPU is always device 0.
               '--cuda-devices', '0' if devices else '',
               '--output', str(output), '--failure-log', str(job_dir / 'mist_failures.log')]
    if params.get('instrument'):
        command += ['--instrument', params['instrument']]
    subprocess.run(command, cwd=REPO, check=True, stdout=log, stderr=subprocess.STDOUT)
    read = subprocess.run([frigid_python, '-c', _READ_MIST, str(output)], capture_output=True, text=True, check=True)
    probs = json.loads(read.stdout.strip().splitlines()[-1].removeprefix('RESULT_JSON='))
    if probs is None:
        failures = (job_dir / 'mist_failures.log').read_text().strip()
        raise RuntimeError(f'MIST produced no fingerprint: {failures or "see log.txt"}')
    return {'formula': params['formula'], 'adduct': adduct, 'threshold': params['threshold'],
            'fingerprint_bits': len(probs), 'probabilities': probs,
            'on_bits': [bit for bit, p in enumerate(probs) if p >= params['threshold']],
            'hdf5': str(output)}


RUNNERS = {'predict_spectra': predict_spectra, 'score_candidates': score_candidates,
           'predict_and_score_candidates': predict_and_score_candidates,
           'retrieve_atlas': retrieve_atlas, 'generate_structures_frigid': generate_structures_frigid,
           'predict_fingerprint_mist': predict_fingerprint_mist, 'search_pubchem_mass': search_pubchem_mass,
           'infer_formulas': infer_formulas, 'search_pubchem_formulas': search_pubchem_mass}


def run(task: str, params: dict, job_dir: Path, config: dict, devices: str | None, log) -> dict:
    if task in ('prepare_feature_list', 'publish_prediction_list', 'publish_prediction_group', 'score_prepared_feature'):
        if task=='publish_prediction_group':
            command = [_ms_pred_python(config), '-m', 'msms_structure_elucidation.mcp.raw_outputs',
                       '--publish-job',str(job_dir)]
        else:
            action = 'score' if task == 'score_prepared_feature' else 'prepare'
            command = [_ms_pred_python(config), '-m', 'msms_structure_elucidation.mcp.features', action]
            command += ['--job', str(job_dir)] if action == 'prepare' else ['--prepared', params['prepared']]
        return _scientific_call(command,config,log,preparation=True)
    if task == 'model_inference':
        from msms_structure_elucidation.mcp.pipeline import inference
        return inference(params, job_dir, config, devices, log)
    return RUNNERS[task](params, job_dir, config, devices, log)


def _top_peaks(peaks: list, limit: int) -> list:
    rows = sorted(peaks, key=lambda row: row[1], reverse=True)[:limit]
    return [[round(row[0], 5), round(row[1], 4), *row[2:]] for row in sorted(rows, key=lambda row: row[0])]


def _candidate(row: dict) -> dict:
    keep = ('smiles', 'formula', 'source', 'entropy_similarity', 'explained_intensity', 'collision_energies', 'name',
            'pubchem_cids', 'pubchem_inchikeys', 'pubchem_smiles', 'mass_error_ppm', 'monoisotopic_mass')
    summary = {key: row[key] for key in keep if key in row}
    if 'matched_peaks' in row:
        summary['matched_peaks'] = len(row['matched_peaks'])
    return summary


def summarize(task: str, result: dict, params: dict) -> dict:
    """A compact view of a task result for the MCP client; the full result stays in result.json."""
    if task == 'predict_spectra':
        limit = params.get('max_peaks', 50)
        rows = []
        for prediction in result['predictions']:
            peaks = prediction.get('annotated_peaks') or prediction['predicted_spectra']
            rows.append({'smiles': prediction['smiles'], 'adduct': prediction['adduct'],
                         'peak_columns': ['mz', 'intensity', 'fragment_formula', 'fragment_smiles']
                         if prediction.get('annotated_peaks') else ['mz', 'intensity'],
                         'spectra': {ce: _top_peaks(values, limit) for ce, values in peaks.items()}})
        return {'model': result['model'], 'collision_unit': params['collision_unit'], 'predictions': rows}
    if task in ('score_candidates', 'predict_and_score_candidates'):
        return {'status': result.get('status'), 'formula': result['formula'],
                'scored_structures': len(result['candidates']), 'scoring_only': task == 'score_candidates',
                'candidates': [_candidate(row) for row in result['candidates'][:params.get('top_k', 10)]],
                'rejected': result['rejected'],
                **{key: result[key] for key in ('next_step', 'adduct', 'adduct_source', 'adduct_hypotheses')
                   if key in result}}
    if task in ('retrieve_atlas', 'search_pubchem_mass', 'search_pubchem_formulas', 'elucidate_feature', 'score_prepared_feature'):
        evidence = dict(result.get('review_evidence') or {})
        evidence.pop('matched_peaks', None)
        evidence['strongest_unexplained_peaks'] = evidence.get('strongest_unexplained_peaks', [])[:10]
        return {'status': result['status'], 'formula': result.get('formula'), 'warnings': result.get('warnings', []),
                'formula_results': result.get('formula_results', []), 'next_step': result.get('next_step'),
                'candidates': [_candidate(row) for row in result.get('candidates', [])], 'review_evidence': evidence,
                **{key: result[key] for key in ('atlas_model', 'pubchem_mass_search', 'prediction_complete', 'scored_structures',
                                               'adduct', 'adduct_source', 'adduct_hypotheses',
                                               'retrieval_path', 'report_path') if key in result}}
    if task == 'predict_fingerprint_mist':
        ranked = sorted(range(len(result['probabilities'])), key=lambda bit: result['probabilities'][bit], reverse=True)
        return {key: result[key] for key in ('formula', 'adduct', 'threshold', 'fingerprint_bits', 'on_bits', 'hdf5')} | {
            'top_bits': [[bit, result['probabilities'][bit]] for bit in ranked[:50]]}
    if task == 'prepare_feature_list':
        return {key:len(result.get(key,[])) for key in
                ('prepared_features','processed_features','scored_jobs','held_features','held_scores')}
    return result
