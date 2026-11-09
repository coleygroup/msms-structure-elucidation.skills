"""Exercise BUDDY and atlas retrieval through MCP after model-host setup."""
from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path


async def check(args: argparse.Namespace) -> None:
    """Run one real formula inference and one formula-supplied atlas retrieval."""
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client
    command = json.loads(args.server_command.read_text())
    feature = json.loads(args.queue.read_text())['submission']['features'][0]
    args.output.mkdir(parents=True,exist_ok=False)
    def data(result) -> dict:
        if result.is_error:
            raise RuntimeError(str(result.content))
        return result.structured_content or json.loads(result.content[0].text)
    with (args.output/'server-stderr.log').open('w') as errors:
        async with stdio_client(StdioServerParameters(command=command[0],args=command[1:]),errlog=errors) as streams:
            async with ClientSession(*streams,read_timeout_seconds=600) as client:
                await client.initialize()
                info = data(await client.call_tool('server_info'))
                (args.output/'server-info.json').write_text(json.dumps(info,indent=2))
                shared = {key:feature[key] for key in ('spectrum_ms','collision_unit','instrument')}
                shared['wait_seconds'] = 0
                jobs = {}
                for task,params in [('infer_formulas',shared),
                        ('retrieve_atlas',{**shared,'formula':feature['formula'],'top_k':10})]:
                    jobs[task] = data(await client.call_tool(task,params))['job_id']
                (args.output/'submitted.json').write_text(json.dumps(jobs,indent=2))
                started = time.monotonic()
                while True:
                    state = data(await client.call_tool('get_jobs',{'job_ids':list(jobs.values())}))
                    (args.output/'status.json').write_text(json.dumps(state,indent=2))
                    if state['terminal']:
                        final = data(await client.call_tool('get_jobs',{'job_ids':list(jobs.values()),'include_results':True}))
                        (args.output/'final.json').write_text(json.dumps(final,indent=2))
                        if final['counts']!={'done':2}:
                            raise RuntimeError(f'Route canary failed: {final["counts"]}')
                        print(json.dumps({'done':2,'elapsed_seconds':time.monotonic()-started}),flush=True)
                        return
                    if time.monotonic()-started>args.timeout:
                        raise TimeoutError('Route canary deadline; inspect persisted status')
                    await asyncio.sleep(5)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--server-command',type=Path,required=True)
    parser.add_argument('--queue',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--timeout',type=float,default=1800)
    asyncio.run(check(parser.parse_args()))


# ponytail: self-check
# Run with a verified one-feature queue and configured server; inspect final.json
# for real formula hypotheses, ranked atlas candidates, and terminal job receipts.
if __name__=='__main__':
    main()
