"""Public PubChem atlas formula MGF download with response validation."""
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen
from urllib.error import HTTPError
import uuid
import threading

BASE_URL = 'https://iceberg-ms.mit.edu'
ATLAS_SOURCES = {'iceberg': 'public ICEBERG 2.1 PubChem atlas', 'glacier': 'public GLACIER PubChem atlas (beta)'}
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


class AtlasNoEntry(ValueError):
    """The formula/adduct has no public atlas entry."""


def validate_atlas_mgf(path: Path, model: str) -> None:
    """Check that an offline atlas export matches the selected model."""
    with path.open('rb') as stream:
        glacier = _is_mgf(stream.read(4096), 'glacier')
    if glacier != (model == 'glacier'):
        raise ValueError(f'Expected a {model.upper()} atlas MGF: {path}')


def _is_mgf(first: bytes, model: str) -> bool:
    metadata = first.split(b'END IONS', 1)[0].splitlines()
    glacier = b'DESCRIPTION=GLACIER prediction' in metadata
    return b'BEGIN IONS' in metadata and glacier == (model == 'glacier')


def download_mgf(formula: str, adduct: str, target: Path, base_url: str = BASE_URL,
                 *, model: str = 'iceberg') -> Path:
    if model not in ATLAS_SOURCES:
        raise ValueError(f'Unknown atlas model: {model}')
    target.parent.mkdir(parents=True, exist_ok=True)
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(str(target.resolve()), threading.Lock())
    with lock:
        return _download_mgf_locked(formula, adduct, target, base_url, model)


def _download_mgf_locked(formula: str, adduct: str, target: Path, base_url: str, model: str) -> Path:
    if target.exists() and target.stat().st_size:
        with target.open('rb') as existing:
            if _is_mgf(existing.read(4096), model):
                return target
    query = {'formula': formula, 'adduct': adduct}
    if model == 'glacier':
        query['model'] = model
    url = base_url.rstrip('/') + '/download_mgf?' + urlencode(query)
    try:
        with urlopen(url, timeout=90) as response:
            first = response.read(4096)
            if b'BEGIN IONS' not in first:
                final_url = response.geturl() if hasattr(response, 'geturl') else url
                if b'MGF file not found for formula' in first or final_url.split('?', 1)[0].rstrip('/') == base_url.rstrip('/'):
                    raise AtlasNoEntry(f'No public atlas entry for {formula} {adduct}')
                raise RuntimeError(f'Atlas returned a non-MGF response for {formula} {adduct}: {first[:120]!r}')
            if not _is_mgf(first, model):
                raise RuntimeError(f'Unexpected MGF model marker for {model.upper()} atlas entry {formula} {adduct}')
            tmp = target.with_name(target.name + f'.{uuid.uuid4().hex}.part')
            try:
                with tmp.open('wb') as output:
                    output.write(first)
                    while chunk := response.read(1024 * 1024):
                        output.write(chunk)
                tmp.replace(target)
            finally:
                tmp.unlink(missing_ok=True)
    except HTTPError as exc:
        if exc.code == 404:
            raise AtlasNoEntry(f'No public atlas entry for {formula} {adduct}') from exc
        raise
    return target
