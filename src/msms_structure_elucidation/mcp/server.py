"""MCP server exposing ms-pred (ICEBERG, GLACIER), FRIGID, MIST and atlas predictions.

It runs on a CPU coordinator, optionally reached over SSH. Every model stage uses
the same selected local, Slurm or Kubernetes execution backend. Tools
wait up to `wait_seconds`, then return either the result or a job id for `get_job`.
"""
from __future__ import annotations

import asyncio
import argparse
import functools
import hashlib
import math
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Annotated, Literal

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from msms_structure_elucidation import pubchem
from msms_structure_elucidation.config import DEFAULT_MODEL, settings, gpu_workers_per_gpu, simulator_profile
from msms_structure_elucidation.mcp import tasks
from msms_structure_elucidation.mcp.backends import make_backend
from msms_structure_elucidation.mcp.jobs import ACTIVE, FINISHED, JobStore, read_json
from msms_structure_elucidation.spectrum import inspect_ms

INSTRUCTIONS = (
    'MS/MS structure elucidation models. Inspect supplied raw/mzML acquisition metadata first for '
    'energy values, NCE/eV units and stepped acquisition; ask the user only when metadata is unresolved or conflicting. Spectra are ms-pred .ms text '
    '(>compound, >parentmass, >ionization, >formula, then >collision <energy> blocks of "m/z intensity" lines). '
    'For one stepped acquisition, include >stepped_collision_energies with its component list and one observed collision block; prediction merges components before normalization. '
    'Model tools may return a job id instead of a result; poll it with get_job. Call server_info first to see '
    'which models this server has configured. Without a supplied formula, recommend BUDDY top three and '
    'ask once whether to use that route or PubChem mass filtering unless the user already chose. '
    'For multiple unknowns, first use written code to save the input queue, then submit its features '
    'with elucidate_spectra and the confirmed model/search route; monitor accepted IDs with get_jobs. CPU preparation, GPU prediction '
    'and CPU ranking workers advance dependencies automatically; the agent monitors, reviews evidence '
    'and fixes errors instead of dispatching stages for each unknown. For a single unknown, use '
    'infer_formulas for BUDDY, retrieve_atlas or search_pubchem_formulas to search the selected model atlas first (GLACIER by default), and '
    'search_pubchem_mass for the chosen mass-only route. Reuse compatible raw predictions across '
    'unknowns, but score and review each experimental spectrum separately. predict_spectra is forward prediction; '
    'score_candidates evaluates complete cached predictions on CPU without inference. Use '
    'predict_and_score_candidates to obtain missing predictions and rank an explicit comparison pool automatically.')

server = MCPServer('msms-structure-elucidation', instructions=INSTRUCTIONS)
_RUNTIME: dict = {}

Unit = Annotated[Literal['NCE', 'eV'], Field(description='User-confirmed unit of the collision energies; ask if unknown')]
SpectrumText = Annotated[str | None, Field(description='Experimental spectrum as .ms text')]
SpectrumPath = Annotated[str | None, Field(description='Path of a .ms file on the server host, instead of spectrum_ms')]
Wait = Annotated[int | None, Field(description='Seconds to wait for the result before returning a job id; '
                                               'default from the server config')]
Model = Annotated[Literal['iceberg', 'glacier'] | None, Field(description='Model override; uses the configured model or GLACIER by default')]


def tool(function):
    """Register a tool; expected failures reach the client as their message rather than a generic error."""
    @functools.wraps(function)
    async def wrapper(*args, **kwargs):
        try:
            return await function(*args, **kwargs)
        except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
            raise ToolError(str(exc)) from exc
    return server.tool()(wrapper)


def configure(backend: str | None = None, config: str | None = None, job_root: str | None = None) -> None:
    """Load settings and the job backend; children inherit MSMS_CONFIG."""
    if config:
        os.environ['MSMS_CONFIG'] = str(Path(config).expanduser().resolve())
    loaded = settings(None)
    loaded.setdefault('mcp', {})['backend'] = backend or loaded.get('mcp', {}).get('backend') or 'local'
    loaded['_mcp_python'] = sys.executable
    loaded['_mcp_dispatcher'] = {'host': socket.gethostname(), 'pid': os.getpid()}
    mcp_settings = loaded.get('mcp', {})
    root = Path(job_root or mcp_settings.get('job_root') or 'results/mcp_jobs').expanduser()
    if not root.is_absolute():
        root = tasks.REPO / root
    store = JobStore(root)
    _RUNTIME.update(config=loaded, store=store,
                    backend=make_backend(backend or mcp_settings.get('backend') or 'local', store, loaded),
                    wait_seconds=int(mcp_settings.get('wait_seconds', 600)))


def _runtime() -> dict:
    if not _RUNTIME:
        configure()
    return _RUNTIME


def _selected_model(model: str | None = None) -> str:
    return model or _runtime()['config'].get('models', {}).get('simulator', {}).get('model') or DEFAULT_MODEL


def _spectrum_inputs(params: dict, spectrum_ms: str | None, spectrum_path: str | None,
                     unit: str = 'eV') -> dict[str, str]:
    """Validate the spectrum now, so a malformed one fails before any job starts."""
    if bool(spectrum_ms) == bool(spectrum_path):
        raise ValueError('Pass exactly one of spectrum_ms (the .ms text) or spectrum_path (a file on the server)')
    if spectrum_path:
        path = Path(spectrum_path).expanduser().resolve()
        inspect_ms(path, unit)
        params['spectrum_path'] = str(path)
        params['spectrum_sha256'] = hashlib.sha256(path.read_bytes()).hexdigest()
        return {}
    with tempfile.TemporaryDirectory() as tmp:
        probe = Path(tmp) / tasks.INLINE_SPECTRUM
        probe.write_text(spectrum_ms)
        inspect_ms(probe, unit)
    return {tasks.INLINE_SPECTRUM: spectrum_ms}


def _require(task: str, **options) -> None:
    missing = tasks.missing_assets(task, _runtime()['config'], **options)
    if missing:
        raise ValueError(f'{task} is not configured on this server; missing {", ".join(missing)}. '
                         'Rerun `msms-structure-elucidation setup` on the model host (see the msms-setup skill).')


def _response(job_id: str, detail: str = 'summary') -> dict:
    runtime = _runtime()
    store = runtime['store']
    status = runtime['backend'].poll(job_id)
    request = store.request(job_id)
    out = {'job_id': job_id, 'task': request['task'], 'state': status['state'], 'job_dir': str(store.path(job_id))}
    if request['params'].get('feature_id'):
        out['feature_id'] = request['params']['feature_id']
    metrics = read_json(store.path(job_id) / 'gpu-metrics.json') or read_json(store.path(job_id) / 'collected/gpu-metrics.json')
    if metrics:
        out['gpu_metrics'] = metrics
    for key in ('devices', 'slurm_job_id', 'host', 'started', 'finished', 'phase', 'phase_seconds',
                'prediction_job', 'prediction_jobs', 'preparation_job', 'scoring_job', 'output_jobs', 'worker_job',
                'kubernetes_job', 'scheduler_reason', 'cancel_requested'):
        if status.get(key):
            out[key] = status[key]
    if status.get('admission_hold'):
        out['admission_hold'] = status['admission_hold']
    if status['state'] in ACTIVE and status.get('scheduler_state'):
        out['scheduler_state'] = status['scheduler_state']
    if status['state'] == 'done':
        if detail != 'status':
            result = store.result(job_id)
            out['result'] = result if detail == 'full' else tasks.summarize(request['task'], result, request['params'])
        out['result_path'] = str(store.path(job_id) / 'result.json')
    elif status['state'] == 'failed':
        out['error'] = status.get('error')
        out['log_tail'] = store.log_tail(job_id, 3000)
    elif status['state'] in ACTIVE:
        out['next'] = f'call get_job(job_id="{job_id}", wait_seconds=...) for the result'
    return out


async def _wait(job_id: str, wait_seconds: int, ctx: Context | None) -> None:
    backend = _runtime()['backend']
    deadline = time.monotonic() + max(0, wait_seconds)
    start = time.monotonic()
    while time.monotonic() < deadline:
        status = await asyncio.to_thread(backend.poll, job_id)
        if status['state'] not in ACTIVE:
            return
        if ctx is not None:
            await ctx.report_progress(time.monotonic() - start, wait_seconds)
        await asyncio.sleep(min(3.0, max(0.0, deadline - time.monotonic())))


def _model_identity(params: dict, config: dict) -> dict:
    """Fingerprint scientific inputs outside the MCP event loop."""
    return tasks.model_identity(params, config)


async def _submit(task: str, params: dict, inputs: dict, wait_seconds: int | None, ctx: Context | None) -> dict:
    runtime = _runtime()
    config = runtime['config']
    if tasks.KINDS[task] == 'pipeline':
        params = {**params, '_model_identity': await asyncio.to_thread(_model_identity, params, config)}
    job_id, reused = await asyncio.to_thread(runtime['store'].create, task, params, inputs,
                                            kind=tasks.KINDS[task], config=config)
    if not reused:
        await asyncio.to_thread(runtime['backend'].submit, job_id)
    await _wait(job_id, runtime['wait_seconds'] if wait_seconds is None else wait_seconds, ctx)
    response = await asyncio.to_thread(_response, job_id)
    response['reused_earlier_job'] = reused
    return response


@tool
async def server_info() -> dict:
    """Where this server runs, its job backend and GPUs, and which models are configured."""
    runtime = _runtime()
    config = runtime['config']
    from msms_structure_elucidation.mcp.cpu import workload
    backend = runtime['backend']
    cpu_rows = await asyncio.to_thread(runtime['store'].active)
    cpu_rows = [{**row, 'execution_backend': runtime['store'].launch(row['job_id']).get('backend'),
                 'awaiting_scheduler_confirmation': runtime['store'].scheduler_pending(row['job_id'], row)}
                for row in cpu_rows]
    cpu_workload = workload(cpu_rows, config, getattr(backend, 'cpu', backend))
    default_model = _selected_model()
    models = {task: {'ready': not missing, 'missing': missing}
              for task in tasks.KINDS for missing in [tasks.missing_assets(task, config, model=default_model)]}
    for task in ('predict_spectra', 'predict_and_score_candidates', 'score_candidates', 'search_pubchem_mass', 'search_pubchem_formulas'):
        for model in ('iceberg', 'glacier'):
            missing = tasks.missing_assets(task, config, model=model)
            models[f'{task}({model})'] = {'ready': not missing, 'missing': missing}
    return {**await asyncio.to_thread(backend.describe), 'job_root': str(runtime['store'].root),
            'cpu_workload': cpu_workload, 'default_model': default_model,
            'gpu_controls': {
                'scope': 'The selected execution backend.',
                'node_devices': config.get('mcp', {}).get('gpu_devices'),
                'workers_per_gpu': {model: gpu_workers_per_gpu(
                    simulator_profile(config.get('models', {}).get('simulator', {}), model),
                    1 if model == 'glacier' else 2,
                    config.get('models', {}).get('simulator', {}).get('cuda_devices') if model == 'iceberg' else None)
                    for model in ('iceberg', 'glacier')},
                'allocation': 'The backend selects allowed GPU IDs and sets CUDA_VISIBLE_DEVICES per job.'},
            'readiness_scope': 'Configured assets only; validate the actual production route before bulk execution',
            'config': config.get('_local_config_path') or config['_config_path'], 'models': models,
            'collision_energy_rule': 'Inspect raw/mzML acquisition metadata first; reuse verified settings for matching inputs. Ask only if values, NCE/eV units or stepped mode remain unresolved or conflicting.'}


@tool
async def plan_cpu_concurrency(
        cpu_budget: Annotated[float, Field(description='CPU cores budgeted for feature parents, after headroom', gt=0)],
        memory_budget_gb: Annotated[float, Field(description='RAM GiB budgeted for resident feature parents', gt=0)],
        cpus_per_job: Annotated[float, Field(description='CPU cores per feature job, including its subprocesses', gt=0)],
        memory_per_job_gb: Annotated[float, Field(description='Per-parent peak RAM GiB plus headroom', gt=0)],
        max_jobs: Annotated[int | None, Field(description='Optional explicit resident-job cap', gt=0)] = None) -> dict:
    """Plan independent CPU feature concurrency from explicit resource budgets; changes no configuration or jobs."""
    from msms_structure_elucidation.mcp.cpu import plan_concurrency
    return plan_concurrency(cpu_budget, memory_budget_gb, cpus_per_job, memory_per_job_gb, max_jobs)


@tool
async def elucidate_spectra(
        features: Annotated[list[dict], Field(description='Features with unique feature_id, spectrum_ms or spectrum_path, '
            'collision_unit (NCE/eV), optional formula/formulas, instrument and top_k', min_length=1)],
        model: Model = None,
        search: Annotated[Literal['buddy_top3', 'mass'], Field(description='Saved user-selected candidate search route')] = 'buddy_top3',
        atlas_only: Annotated[bool, Field(description='Use only precomputed spectra without model fallback')] = False,
        fresh_predictions: Annotated[bool, Field(description='Predict the PubChem candidate pool without using atlas spectra')] = False) -> dict:
    """Accept a batch immediately; the backend balances CPU lists, groups predictions and scores each feature."""
    runtime = _runtime()
    model = _selected_model(model)
    if not runtime['config'].get('mcp', {}).get('feature_pipeline', False):
        raise ValueError('Enable mcp.feature_pipeline for backend-owned feature preparation')
    if atlas_only and search == 'mass':
        raise ValueError('atlas_only uses formula search; use the atlas WebUI for mass-based atlas retrieval')
    if atlas_only and fresh_predictions:
        raise ValueError('Choose atlas_only or fresh_predictions')
    feature_task = 'retrieve_atlas' if atlas_only else 'search_pubchem_mass' if search == 'mass' else 'elucidate_feature'
    _require('search_pubchem_mass' if search == 'mass' else 'search_pubchem_formulas', model=model,
             fresh_predictions=fresh_predictions)
    identity = await asyncio.to_thread(_model_identity, {'model': model, 'atlas_only': atlas_only}, runtime['config'])

    def accept() -> list[dict]:
        pending = []
        seen = set()
        # Validate every input before publishing any job.
        for feature in features:
            allowed = {'feature_id', 'spectrum_ms', 'spectrum_path', 'collision_unit',
                       'formula', 'formulas', 'instrument', 'top_k', 'ppm', 'elements'}
            if set(feature) - allowed:
                raise ValueError('Unknown feature settings: ' + ', '.join(sorted(set(feature) - allowed)))
            key = str(feature.get('feature_id', ''))
            if not key or key in seen:
                raise ValueError('Supply distinct, nonempty feature_id values')
            seen.add(key)
            unit = feature.get('collision_unit')
            if unit not in ('NCE', 'eV'):
                raise ValueError(f'{key}: explicit collision_unit NCE/eV required')
            params = {k:feature[k] for k in ('formula','formulas','instrument','top_k','ppm','elements') if k in feature}
            params.update(feature_id=key, model=model, collision_unit=unit, _model_identity=identity)
            if atlas_only:
                params['atlas_only'] = True
            if fresh_predictions:
                params['fresh_predictions'] = True
            params.setdefault('top_k', 10)
            if not isinstance(params['top_k'], int) or isinstance(params['top_k'], bool) or params['top_k'] < 1:
                raise ValueError('top_k must be positive')
            if 'ppm' in params and (not isinstance(params['ppm'], (int, float)) or
                    isinstance(params['ppm'], bool) or not math.isfinite(params['ppm']) or params['ppm'] <= 0):
                raise ValueError(f'{key}: ppm must be positive and finite')
            if params.get('formula') and params.get('formulas'):
                raise ValueError(f'{key}: supply formula or formulas, not both')
            formulas = params.get('formulas', [])
            if not isinstance(formulas, list):
                raise ValueError(f'{key}: formulas must be a list')
            if 'formulas' in params and not formulas:
                raise ValueError(f'{key}: formulas must not be empty')
            for formula in formulas + ([params['formula']] if params.get('formula') else []):
                if not isinstance(formula, str) or not re.fullmatch(r'(?:[A-Z][a-z]?\d*)+', formula):
                    raise ValueError(f'{key}: invalid neutral formula')
            if 'elements' in params and (not isinstance(params['elements'], str) or
                    not re.fullmatch(r'(?:[A-Z][a-z]?)+', params['elements'])):
                raise ValueError(f'{key}: invalid element filter')
            if search == 'mass' and (params.get('formula') or params.get('formulas')):
                raise ValueError('Mass-only search must not supply formulas')
            inputs = _spectrum_inputs(params, feature.get('spectrum_ms'), feature.get('spectrum_path'), unit)
            pending.append((feature_task, params, inputs))
        jobs = []
        from msms_structure_elucidation.mcp.features import QUEUE_LOCK
        from msms_structure_elucidation.prediction_cache import file_lock
        # An already-running owner must also wait until the complete batch is visible.
        with file_lock(runtime['store'].root / QUEUE_LOCK):
            for task, params, inputs in pending:
                job, reused = runtime['store'].create(task, params, inputs, 'pipeline', runtime['config'])
                if not runtime['store'].launch(job):
                    runtime['store'].set_launch(job, backend=getattr(runtime['backend'],'feature_launch_name','feature-pipeline'))
                jobs.append({'feature_id': params['feature_id'], 'job_id': job, 'reused_earlier_job': reused})
        runtime['backend'].pump()
        return jobs

    return {'accepted': await asyncio.to_thread(accept), 'next': 'Poll feature job IDs with get_job; preparation and dispatch run in the backend.'}


@tool
async def resume_admission(scope: str, reason: str) -> dict:
    """Reopen an environment-held queue after repair; run one real route canary before expanding."""
    from msms_structure_elucidation.mcp.admission import Admission
    runtime = _runtime()
    admission = Admission(runtime['store'], runtime['config'])
    return await asyncio.to_thread(admission.resume, scope, reason)


@tool
async def predict_spectra(
        ctx: Context,
        smiles: Annotated[list[str], Field(description='Molecules to simulate', min_length=1)],
        collision_energies: Annotated[list[float], Field(description='Collision energies to predict', min_length=1)],
        collision_unit: Unit,
        adduct: Annotated[str, Field(description='Precursor adduct, such as [M+H]+')] = '[M+H]+',
        instrument: Annotated[str | None, Field(description='Orbitrap, QTOF, IT-FT or Unknown; '
                                                         'default models.simulator.instrument')] = None,
        model: Model = None,
        include_fragments: Annotated[bool, Field(description='Annotate peaks with fragment formula and SMILES')] = True,
        stepped: Annotated[bool, Field(description='Combine component energies into one stepped prediction before normalization')] = False,
        max_peaks: Annotated[int, Field(description='Strongest peaks returned per energy', ge=1)] = 50,
        wait_seconds: Wait = None) -> dict:
    """Forward-predict MS/MS spectra (and fragment assignments) for SMILES with ICEBERG or GLACIER."""
    model = _selected_model(model)
    _require('predict_spectra', model=model)
    params = {'smiles': smiles, 'collision_energies': collision_energies, 'collision_unit': collision_unit,
              'adduct': adduct, 'instrument': instrument, 'model': model,
              'include_fragments': include_fragments, 'max_peaks': max_peaks, 'stepped': stepped}
    return await _submit('predict_spectra', params, {}, wait_seconds, ctx)


@tool
async def score_candidates(
        ctx: Context,
        smiles: Annotated[list[str], Field(description='Candidate structures to rank', min_length=1)],
        collision_unit: Unit,
        spectrum_ms: SpectrumText = None, spectrum_path: SpectrumPath = None,
        formula: Annotated[str | None, Field(description='Neutral formula; candidates with another formula are rejected. '
                                                         'Default: >formula in the spectrum')] = None,
        instrument: Annotated[str | None, Field(description='Instrument; default from the spectrum or config')] = None,
        model: Model = None, top_k: Annotated[int, Field(ge=1)] = 10,
        wait_seconds: Wait = None) -> dict:
    """CPU entropy scoring of all supplied candidates using cached spectra; missing predictions fail without inference."""
    model = _selected_model(model)
    _require('score_candidates', model=model)
    params = {'smiles': smiles, 'collision_unit': collision_unit, 'formula': formula, 'instrument': instrument,
              'model': model, 'top_k': top_k}
    inputs = _spectrum_inputs(params, spectrum_ms, spectrum_path, collision_unit)
    return await _submit('score_candidates', params, inputs, wait_seconds, ctx)


@tool
async def predict_and_score_candidates(
        ctx: Context,
        smiles: Annotated[list[str], Field(description='Complete candidate pool to predict and rank', min_length=1)],
        collision_unit: Unit,
        spectrum_ms: SpectrumText = None, spectrum_path: SpectrumPath = None,
        formula: Annotated[str | None, Field(description='Target neutral formula; default from the spectrum')] = None,
        instrument: str | None = None, model: Model = None,
        top_k: Annotated[int, Field(ge=1)] = 10, wait_seconds: Wait = None) -> dict:
    """Automatically predict missing candidate spectra, then rank every supplied structure by entropy similarity."""
    model = _selected_model(model)
    _require('predict_and_score_candidates', model=model)
    params = {'smiles': smiles, 'collision_unit': collision_unit, 'formula': formula, 'instrument': instrument,
              'model': model, 'top_k': top_k}
    inputs = _spectrum_inputs(params, spectrum_ms, spectrum_path, collision_unit)
    return await _submit('predict_and_score_candidates', params, inputs, wait_seconds, ctx)


@tool
async def retrieve_atlas(
        ctx: Context,
        collision_unit: Unit, spectrum_ms: SpectrumText = None, spectrum_path: SpectrumPath = None,
        formula: Annotated[str | None, Field(description='Neutral formula; otherwise inferred with MSBuddy')] = None,
        instrument: Annotated[str | None, Field(description='Instrument; default from the spectrum or config')] = None,
        top_k: Annotated[int, Field(ge=1)] = 10, wait_seconds: Wait = None,
        model: Model = None,
        formulas: Annotated[list[Annotated[str, Field(pattern=r'^(?:[A-Z][a-z]?\d*)+$')]] | None,
                            Field(min_length=1, description='Selected neutral formulas; alternative to formula')] = None,
        atlas_only: Annotated[bool, Field(description='Use only precomputed spectra without model fallback')] = False) -> dict:
    """Rank against the selected PubChem atlas, using the same model for fallback prediction."""
    model = _selected_model(model)
    _require('retrieve_atlas', model=model)
    if formula and formulas:
        raise ValueError('Supply formula or formulas')
    params = {'collision_unit': collision_unit, 'formula': formula, 'instrument': instrument,
              'top_k': top_k, 'model': model}
    if atlas_only:
        params['atlas_only'] = True
    if formulas is not None:
        params['formulas'] = formulas
    inputs = _spectrum_inputs(params, spectrum_ms, spectrum_path, collision_unit)
    return await _submit('retrieve_atlas', params, inputs, wait_seconds, ctx)


@tool
async def infer_formulas(
        ctx: Context, collision_unit: Unit,
        spectrum_ms: SpectrumText = None, spectrum_path: SpectrumPath = None,
        instrument: str | None = None,
        ms1_ppm: Annotated[float | None, Field(gt=0, allow_inf_nan=False)] = None,
        ms2_ppm: Annotated[float | None, Field(gt=0, allow_inf_nan=False)] = None,
        wait_seconds: Wait = None) -> dict:
    """Infer up to three BUDDY/MSBuddy formulas without searching structures or predicting spectra."""
    _require('infer_formulas')
    params = {'collision_unit':collision_unit, 'instrument':instrument, 'ms1_ppm':ms1_ppm, 'ms2_ppm':ms2_ppm}
    inputs = _spectrum_inputs(params, spectrum_ms, spectrum_path, collision_unit)
    return await _submit('infer_formulas', params, inputs, wait_seconds, ctx)


@tool
async def search_pubchem_formulas(
        ctx: Context, collision_unit: Unit,
        formulas: Annotated[list[Annotated[str, Field(pattern=r'^(?:[A-Z][a-z]?\d*)+$')]],
                            Field(min_length=1, description='Selected neutral formula hypotheses')],
        spectrum_ms: SpectrumText = None, spectrum_path: SpectrumPath = None,
        instrument: str | None = None,
        top_k: Annotated[int, Field(ge=1)] = 10,
        shard_size: Annotated[int | None, Field(ge=1)] = None,
        wait_seconds: Wait = None, model: Model = None,
        fresh_predictions: Annotated[bool, Field(description='Predict the PubChem candidate pool without using atlas spectra')] = False) -> dict:
    """Search selected formulas, preferring precomputed spectra from the selected model atlas."""
    model = _selected_model(model)
    _require('search_pubchem_formulas', model=model, fresh_predictions=fresh_predictions)
    params = {'collision_unit':collision_unit, 'model':model, 'formulas':formulas,
              'instrument':instrument, 'top_k':top_k, 'shard_size':shard_size}
    if fresh_predictions:
        params['fresh_predictions'] = True
    inputs = _spectrum_inputs(params, spectrum_ms, spectrum_path, collision_unit)
    return await _submit('search_pubchem_formulas', params, inputs, wait_seconds, ctx)


@tool
async def search_pubchem_mass(
        ctx: Context,
        collision_unit: Unit,
        ppm: Annotated[float, Field(gt=0, allow_inf_nan=False, description='Mass tolerance in ppm about the adduct-corrected neutral monoisotopic mass')],
        spectrum_ms: SpectrumText = None, spectrum_path: SpectrumPath = None,
        elements: Annotated[str, Field(pattern=r'^(?:[A-Z][a-z]?)+$', description='Allowed elements; default CHNOPSClBrFISiBSe')] = 'CHNOPSClBrFISiBSe',
        instrument: Annotated[str | None, Field(description='Instrument; default from spectrum or config')] = None,
        top_k: Annotated[int, Field(ge=1)] = 10,
        shard_size: Annotated[int | None, Field(ge=1, description='Candidate structures per resumable prediction shard')] = None,
        wait_seconds: Wait = None, model: Model = None) -> dict:
    """Search every eligible PubChem mass match, skip formula prediction and atlas retrieval, predict all candidates and rank across formulas."""
    model = _selected_model(model)
    _require('search_pubchem_mass', model=model)
    params = {'collision_unit': collision_unit, 'model': model, 'ppm': ppm, 'elements': elements,
              'instrument': instrument, 'top_k': top_k, 'shard_size': shard_size}
    inputs = _spectrum_inputs(params, spectrum_ms, spectrum_path, collision_unit)
    return await _submit('search_pubchem_mass', params, inputs, wait_seconds, ctx)


@tool
async def generate_structures_frigid(
        ctx: Context,
        formula: Annotated[str, Field(description='Neutral molecular formula of the unknown')],
        spectrum_ms: SpectrumText = None, spectrum_path: SpectrumPath = None,
        adduct: Annotated[str | None, Field(description='Default: >ionization in the spectrum')] = None,
        instrument: Annotated[str | None, Field(description='Instrument label passed to FRIGID')] = None,
        top_k: Annotated[int, Field(ge=1)] = 10,
        num_rounds: Annotated[int, Field(description='ICEBERG refinement rounds; 0 is FRIGID-base', ge=0)] = 0,
        wait_seconds: Wait = None) -> dict:
    """Generate formula-constrained candidate structures de novo from a spectrum with FRIGID."""
    _require('generate_structures_frigid', num_rounds=num_rounds)
    params = {'formula': formula, 'adduct': adduct, 'instrument': instrument, 'top_k': top_k, 'num_rounds': num_rounds}
    inputs = _spectrum_inputs(params, spectrum_ms, spectrum_path)
    return await _submit('generate_structures_frigid', params, inputs, wait_seconds, ctx)


@tool
async def predict_fingerprint_mist(
        ctx: Context,
        formula: Annotated[str, Field(description='Neutral molecular formula of the unknown')],
        spectrum_ms: SpectrumText = None, spectrum_path: SpectrumPath = None,
        adduct: Annotated[str | None, Field(description='Default: >ionization in the spectrum')] = None,
        instrument: Annotated[str | None, Field(description='Instrument label passed to MIST')] = None,
        threshold: Annotated[float, Field(description='Bit probability counted as on', gt=0, lt=1)] = 0.172,
        wait_seconds: Wait = None) -> dict:
    """Predict a 4096-bit molecular fingerprint from a spectrum with FRIGID's MIST encoder."""
    _require('predict_fingerprint_mist')
    params = {'formula': formula, 'adduct': adduct, 'instrument': instrument, 'threshold': threshold}
    inputs = _spectrum_inputs(params, spectrum_ms, spectrum_path)
    return await _submit('predict_fingerprint_mist', params, inputs, wait_seconds, ctx)


@tool
async def get_job(ctx: Context, job_id: str, wait_seconds: Annotated[int, Field(ge=0)] = 0,
                  detail: Literal['summary', 'full'] = 'summary') -> dict:
    """State of a job, waiting up to wait_seconds; returns its result once done."""
    await _wait(job_id, wait_seconds, ctx)
    return await asyncio.to_thread(_response, job_id, detail)


@tool
async def get_jobs(job_ids: Annotated[list[str], Field(min_length=1)], include_results: bool = False) -> dict:
    """Monitor a saved batch in one call, returning counts, stage waits, errors and terminal result paths."""
    def snapshot() -> dict:
        rows = [_response(job, 'summary' if include_results else 'status') for job in dict.fromkeys(job_ids)]
        return {'jobs': rows, 'counts': dict(Counter(row['state'] for row in rows)),
                'phases': dict(Counter(row.get('phase', row['state']) for row in rows)),
                'terminal': all(row['state'] in FINISHED for row in rows)}
    return await asyncio.to_thread(snapshot)


@tool
async def cancel_job(job_id: str) -> dict:
    """Cancel a queued or running job."""
    status = await asyncio.to_thread(_runtime()['backend'].cancel, job_id)
    store = _runtime()['store']
    pending = [child for child in await asyncio.to_thread(store.children, job_id)
               if store.status(child)['state'] in ACTIVE]
    return {'job_id': job_id, 'state': status['state'], 'pending_child_cancellations': pending,
            **({'transport_error': status['transport_error']} if status.get('transport_error') else {})}


@tool
async def list_jobs(limit: Annotated[int, Field(ge=1, le=200)] = 20) -> list[dict]:
    """Recent jobs on this server, newest first."""
    return await asyncio.to_thread(_runtime()['store'].list, limit)


@tool
async def pubchem_isomers(
        query: Annotated[str, Field(description='Molecular formula, such as C8H10N4O2, or a SMILES')],
        query_type: Literal['formula', 'smiles'] = 'formula',
        max_results: Annotated[int, Field(ge=1, le=200)] = 20) -> dict:
    """PubChem compounds for a formula or SMILES: CID, SMILES, InChIKey, formula, weight and IUPAC name."""
    return {'compounds': await asyncio.to_thread(pubchem.isomers, query, query_type, max_results)}


@tool
async def pubchem_compound(
        identifier: Annotated[str, Field(description='CID, name, InChIKey or SMILES')],
        id_type: Literal['cid', 'name', 'inchikey', 'smiles'] = 'name') -> dict:
    """One PubChem compound with its properties and up to ten synonyms."""
    return {'compound': await asyncio.to_thread(pubchem.compound, identifier, id_type)}
