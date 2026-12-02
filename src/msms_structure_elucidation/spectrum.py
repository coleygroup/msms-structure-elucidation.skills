"""Lightweight .ms preflight; ms-pred does scientific parsing and scoring."""
from __future__ import annotations

import math
from pathlib import Path
from tempfile import NamedTemporaryFile

from msms_structure_elucidation.collision import stepped_components


# Default precursor (MS1) and fragment (MS2) tolerances by mass analyzer, in ppm.
MASS_TOLERANCE_PPM = {'Q-TOF': (10.0, 20.0), 'Orbitrap': (5.0, 10.0)}


def model_instrument(instrument: str | None) -> str:
    """Use the instrument labels supported by the installed ms-pred release."""
    from ms_pred import common

    if hasattr(common, 'normalize_instrument'):
        return common.normalize_instrument(instrument)
    name = (instrument or '').strip().casefold().replace('-', '').replace(' ', '')
    return next((value for value in common.instrument2onehot_pos
                 if value.casefold().replace('-', '') == name), 'Unknown')


def is_gc_instrument(instrument: str) -> bool:
    """Older ms-pred releases expose LC instrument labels only."""
    from ms_pred import common

    return hasattr(common, 'is_gc_instrument') and common.is_gc_instrument(instrument)


def adduct_hypothesis(hypotheses: list[dict], formulas: list[str] | None = None) -> str | None:
    """Use an adduct only when BUDDY supports a single applicable hypothesis."""
    adducts = {row['adduct'] for row in hypotheses if (not formulas or row['formula'] in formulas)
               and row.get('adduct')}
    return next(iter(adducts)) if len(adducts) == 1 else None


def with_adduct(source: Path, target: Path, adduct: str) -> Path:
    """Materialize the chosen adduct without changing the original spectrum."""
    if source.resolve() == target.resolve():
        raise ValueError('The resolved spectrum path must differ from the original input')
    handle = NamedTemporaryFile(mode='w', dir=target.parent, delete=False)
    temporary = Path(handle.name)
    try:
        with handle, source.open() as original:
            handle.write(f'>ionization {adduct}\n')
            for line in original:
                if line.lstrip().lower().split()[:1] not in (['>ionization'], ['#ionization']):
                    handle.write(line)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    return target


def mass_tolerance(instrumentation: str | None) -> dict:
    """Tolerances for the instrument named in the .ms header; unknown analyzers get the wider Q-TOF values."""
    text = (instrumentation or '').lower()
    if 'tof' in text:
        kind = 'Q-TOF'
    elif any(key in text for key in ('orbitrap', 'fticr', 'ft-icr', 'it-ft', 'q exactive', 'exploris')):
        kind = 'Orbitrap'
    else:
        kind = None
    ms1, ms2 = MASS_TOLERANCE_PPM[kind or 'Q-TOF']
    return {'instrument': kind or 'unknown', 'ms1_ppm': ms1, 'ms2_ppm': ms2}


def inspect_ms(path: Path, collision_unit: str) -> dict:
    """Read a spectrum using the verified collision-energy unit."""
    if collision_unit not in ('NCE', 'eV'):
        raise ValueError('Collision energy unit must be explicitly supplied as NCE or eV')
    metadata: dict[str, str] = {}
    raw_spectra: dict[str, list[list[float]]] = {}
    header_units: set[str] = set()
    current: str | None = None
    for line_number, raw in enumerate(path.read_text().splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        if line.startswith('#'):
            key, _, value = line[1:].partition(' ')
            if key.lower() in ('compound', 'parentmass', 'ionization', 'instrumentation',
                               'formula', 'stepped_collision_energies', 'polarity', 'ionmode',
                               'ion_mode', 'charge'):
                metadata[key.lower()] = value
            continue
        if line.startswith('>'):
            key, _, value = line[1:].partition(' ')
            if key.lower() == 'collision':
                parts = value.split()
                current = str(float(parts[0]))
                if len(parts) > 1:
                    header_units.add(parts[1])
                raw_spectra[current] = []
            else:
                metadata[key.lower()] = value
            continue
        if current is None:
            raise ValueError(f'{path}:{line_number}: peak before collision block')
        parts = line.split()
        if len(parts) < 2:
            raise ValueError(f'{path}:{line_number}: expected m/z and intensity')
        mz, intensity = map(float, parts[:2])
        if not all(map(math.isfinite, (mz, intensity))) or mz <= 0 or intensity < 0:
            raise ValueError(f'{path}:{line_number}: invalid peak')
        raw_spectra[current].append([mz, intensity])
    if not raw_spectra or not any(raw_spectra.values()):
        raise ValueError(f'{path}: no MS/MS peaks')
    if 'parentmass' not in metadata:
        raise ValueError(f'{path}: missing parentmass header')
    parentmass = float(metadata['parentmass'])
    if not math.isfinite(parentmass) or parentmass <= 0:
        raise ValueError(f'{path}: invalid parentmass')
    adduct = (metadata.get('ionization') or '').strip() or None
    if metadata.get('stepped_collision_energies'):
        if len(raw_spectra) != 1:
            raise ValueError('Stepped acquisition requires one measured composite spectrum')
        info = stepped_components(metadata['stepped_collision_energies'], parentmass, collision_unit)
        mapping = [{'input_value': value, 'input_unit': collision_unit,
                    'collision_energy_ev': ev, 'model_energy_ev': model_ev,
                    'acquisition_mode': 'stepped'}
                   for value, ev, model_ev in zip(info['values'], info['energies_ev'], info['model_energies_ev'])]
        return {'metadata': metadata, 'spectra': {'stepped': next(iter(raw_spectra.values()))},
                'parentmass': parentmass, 'adduct': adduct,
                'peaks': sum(map(len, raw_spectra.values())), 'collision_unit': collision_unit,
                'header_units': sorted(header_units), 'energy_mapping': mapping,
                'acquisition_mode': 'stepped', 'stepped_collision': info}
    spectra = {}
    energy_mapping = []
    for source, peaks in raw_spectra.items():
        ev = round(float(source) if collision_unit == 'eV' else float(source) * parentmass / 500, 8)
        if not math.isfinite(ev) or int(round(ev)) <= 0:
            raise ValueError(f'{path}: collision energy must convert to a positive finite integer eV')
        spectra[str(ev)] = peaks
        energy_mapping.append({'input_value': float(source), 'input_unit': collision_unit,
                               'collision_energy_ev': ev, 'model_energy_ev': int(round(ev))})
    return {'metadata': metadata, 'spectra': spectra, 'parentmass': parentmass,
            'adduct': adduct,
            'peaks': sum(map(len, spectra.values())), 'collision_unit': collision_unit,
            'header_units': sorted(header_units), 'energy_mapping': energy_mapping}
