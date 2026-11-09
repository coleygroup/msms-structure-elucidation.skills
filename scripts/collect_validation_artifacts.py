"""Archive final feature results and execution evidence without model/cache intermediates."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import tarfile
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--job-root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    selected = []
    for path in args.job_root.rglob('*'):
        if not path.is_file():
            continue
        rel = path.relative_to(args.job_root)
        candidate_manifest = len(rel.parts)==4 and rel.parts[2]=='pubchem_candidates'
        if (len(rel.parts)>3 and not candidate_manifest) or any(
                part in ('native_outputs','prepared_entries','raw_cache') for part in rel.parts):
            continue
        if path.suffix not in ('.json','.jsonl','.csv','.txt','.log','.html','.ms'):
            continue
        if path.name.startswith(('gpu-prepared','prepared','batch-plan')) or path.name=='model.json':
            continue
        selected.append(path)
    manifest = {}
    with tarfile.open(args.output,'x:gz') as archive:
        for path in sorted(selected):
            # A detached driver's heartbeat can change during collection. Hash
            # the same byte snapshot that is archived, including for live logs.
            data = path.read_bytes()
            name = str(path.relative_to(args.job_root))
            info = archive.gettarinfo(path,arcname=name)
            info.size = len(data)
            archive.addfile(info,io.BytesIO(data))
            manifest[name] = {'bytes':len(data),'sha256':hashlib.sha256(data).hexdigest()}
    args.output.with_suffix(args.output.suffix+'.manifest.json').write_text(json.dumps(manifest,indent=2))
    print(json.dumps({'files':len(manifest),'bytes':sum(x['bytes'] for x in manifest.values()),
                      'archive':str(args.output)}))


if __name__=='__main__':
    main()
