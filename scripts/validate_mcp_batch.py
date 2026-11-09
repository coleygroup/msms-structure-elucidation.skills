"""Submit one frozen queue over MCP and monitor complete batch accounting unattended.

The command is a JSON array for a local server, SSH, or kubectl exec -i. The
server owns preparation, inference and scoring. This client never dispatches
individual predictions, retries failed science, or alters accepted settings.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import subprocess
import time
from pathlib import Path


def transport_error(error: BaseException) -> bool:
    """Reconnect transport closure only; scientific/tool failures remain terminal."""
    children = getattr(error, 'exceptions', None)
    if children:
        return all(transport_error(child) for child in children)
    if isinstance(error, (ConnectionError, EOFError)):
        return True
    if type(error).__module__.split('.')[0] == 'anyio' and type(error).__name__ in (
            'EndOfStream', 'BrokenResourceError', 'ClosedResourceError'):
        return True
    return getattr(error, 'code', None) == -32000 and str(error).lower() in (
        'connection closed', 'connection terminated')


async def validate(args: argparse.Namespace) -> None:
    """Submit once; reconnect to saved IDs after a transient transport closure."""
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client
    from msms_structure_elucidation.mcp.jobs import write_json
    command = json.loads(args.server_command.read_text())
    queue = json.loads(args.queue.read_text())
    queue_hash = hashlib.sha256(args.queue.read_bytes()).hexdigest()
    expected = [row['feature_id'] for row in queue['submission']['features']]
    if args.reconnects < 0:
        raise ValueError('reconnects must be nonnegative')
    if args.resume:
        request = json.loads((args.output/'request.json').read_text())
        if request['command'] != command or request['queue_sha256'] != queue_hash:
            raise ValueError('Resume requires the same server command and frozen queue')
        if not (args.output/'accepted.json').is_file():
            raise ValueError('No saved acceptance receipt; inspect submission before resuming')
        started = request['start_monotonic']
    else:
        args.output.mkdir(parents=True, exist_ok=False)
        started = time.monotonic()
        write_json(args.output/'request.json', {'command':command, 'queue_sha256':queue_hash,
            'requested_features':expected, 'start_epoch':time.time(), 'start_monotonic':started})
    def decode(result):
        if result.is_error:
            raise RuntimeError(str(result.content))
        if result.structured_content is not None:
            return result.structured_content
        return json.loads(''.join(block.text for block in result.content if block.type=='text'))
    last = None
    reconnects = 0
    events_path = args.output/'connection-events.jsonl'
    prior_reconnects = sum(1 for line in events_path.read_text().splitlines() if line.strip()) if events_path.exists() else 0
    submitted = (args.output/'accepted.json').is_file()
    with (args.output/'server-stderr.log').open('a') as errors, \
            (args.output/'timeline.jsonl').open('a') as stream:
        while True:
            try:
                async with stdio_client(StdioServerParameters(command=command[0],args=command[1:]),errlog=errors) as streams:
                    async with ClientSession(*streams,read_timeout_seconds=600) as client:
                        await client.initialize()
                        info = decode(await client.call_tool('server_info'))
                        if not (args.output/'server-info.json').is_file():
                            write_json(args.output/'server-info.json',info)
                        if (args.output/'accepted.json').is_file():
                            accepted = json.loads((args.output/'accepted.json').read_text())
                        else:
                            submitted = True
                            accepted = decode(await client.call_tool('elucidate_spectra',queue['submission']))
                            write_json(args.output/'accepted.json',accepted)
                        rows = accepted['accepted']
                        if sorted(expected) != sorted(x['feature_id'] for x in rows):
                            raise RuntimeError('Accepted feature IDs differ from the frozen queue')
                        ids = [x['job_id'] for x in rows]
                        while True:
                            snapshot = decode(await client.call_tool('get_jobs',{'job_ids':ids}))
                            record = {'elapsed_seconds':time.monotonic()-started,'epoch':time.time(),**snapshot}
                            progress = (snapshot['counts'],snapshot['phases'])
                            if progress == last:
                                record.pop('jobs',None)
                                record['details_unchanged'] = True
                            stream.write(json.dumps(record)+'\n');stream.flush()
                            if progress != last:
                                print(json.dumps({k:record[k] for k in ['elapsed_seconds','counts','phases']}),flush=True)
                                last = progress
                            if snapshot['terminal']:
                                final = decode(await client.call_tool('get_jobs',{'job_ids':ids,'include_results':True}))
                                write_json(args.output/'final.json',final)
                                if final['counts'] != {'done':len(ids)}:
                                    raise RuntimeError(f'Batch failed: {final["counts"]}')
                                write_json(args.output/'completion.json',{'requested':len(expected),'done':len(ids),
                                    'elapsed_seconds':time.monotonic()-started,'end_epoch':time.time(),
                                    'end_monotonic':time.monotonic(), 'monitor_reconnections':prior_reconnects+reconnects,
                                    'agent_execution_interventions':args.agent_interventions,
                                    'scientific_evidence_review_included':False,
                                    'utilization_gate':'Evaluate separately from persisted GPU samples; completion alone is insufficient'})
                                return
                            if time.monotonic()-started > args.timeout:
                                write_json(args.output/'timeout.json',record)
                                raise TimeoutError('Batch deadline reached; preserve detached jobs for inspection')
                            await asyncio.sleep(args.poll_seconds)
            except Exception as error:
                if not transport_error(error) or reconnects >= args.reconnects:
                    raise
                if submitted and not (args.output/'accepted.json').is_file():
                    raise RuntimeError('Connection lost during submission before acceptance was saved; inspect existing jobs before retrying') from error
                reconnects += 1
                event = {'reconnection':prior_reconnects+reconnects,'epoch':time.time(),'reason':'transport_closed',
                         'reuse_saved_acceptance':(args.output/'accepted.json').is_file()}
                with (args.output/'connection-events.jsonl').open('a') as events:
                    events.write(json.dumps(event)+'\n')
                print(json.dumps(event),flush=True)
                if time.monotonic()-started > args.timeout:
                    raise TimeoutError('Batch deadline reached during transport recovery') from error
                await asyncio.sleep(min(30,2**reconnects))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--server-command',type=Path,required=True)
    parser.add_argument('--queue',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--timeout',type=float,default=7200)
    parser.add_argument('--poll-seconds',type=float,default=5)
    parser.add_argument('--resume',action='store_true',help='Resume saved acceptance on the same client host and boot; never resubmit')
    parser.add_argument('--reconnects',type=int,default=8,help='Bounded reconnect attempts for closed transports')
    parser.add_argument('--agent-interventions',type=int,default=0,help='Record actual manual repairs; never conceal a restarted validation')
    parser.add_argument('--gpu-monitor-command',type=Path,help='JSON sampler command on the executing GPU host')
    args = parser.parse_args()
    monitor = None
    stream = None
    try:
        if args.gpu_monitor_command:
            stream = args.output.with_suffix('.gpu.csv').open('x')
            monitor = subprocess.Popen(json.loads(args.gpu_monitor_command.read_text()),stdout=stream)
        asyncio.run(validate(args))
    finally:
        if monitor:
            monitor.terminate()
            try:
                monitor.wait(timeout=10)
            except subprocess.TimeoutExpired:
                monitor.kill()
                monitor.wait()
        if stream:
            stream.close()


# ponytail: self-check
# Run against an isolated configured server and frozen queue. Acceptance IDs must
# match exactly; final.json and completion.json record complete terminal accounting.
if __name__=='__main__':
    main()
