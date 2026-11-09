"""Monitoring reconnects without dispatching duplicate scientific work."""
import argparse
import asyncio
import importlib.util
import json
import sys
import tempfile
import types
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

spec = importlib.util.spec_from_file_location('validation_client',
    Path(__file__).resolve().parents[1]/'scripts/validate_mcp_batch.py')
client = importlib.util.module_from_spec(spec)
spec.loader.exec_module(client)


class ClientTests(unittest.TestCase):
    def test_transport_classification_excludes_science_and_timeout_errors(self):
        class Group(Exception):
            def __init__(self, children): self.exceptions = children
        class Closed(Exception):
            code = -32000
        self.assertTrue(client.transport_error(Group([ConnectionResetError(),Closed('Connection closed')])))
        stream_error = type('EndOfStream',(Exception,),{'__module__':'anyio'})
        self.assertTrue(client.transport_error(stream_error()))
        for error in [RuntimeError('CUDA out of memory'),TimeoutError(),OSError('Missing binary'),
                      Closed('Model configuration failed'),Group([ConnectionError(),ValueError()])]:
            self.assertFalse(client.transport_error(error))

    def run_fake(self, tmp, *, fail_science=False):
        root = Path(tmp);output=root/'run';queue=root/'queue.json';command=root/'command.json'
        queue.write_text(json.dumps({'submission':{'features':[{'feature_id':'a'},{'feature_id':'b'}]}}))
        command.write_text('["fake-server"]')
        args = argparse.Namespace(server_command=command,queue=queue,output=output,resume=False,
            reconnects=2,poll_seconds=0,timeout=60,agent_interventions=0)
        calls=[];disconnected=False
        def result(data=None, error=False):
            return types.SimpleNamespace(is_error=error,structured_content=data,content=['scientific failure'])
        class Session:
            def __init__(self,*args,**kwargs): pass
            async def __aenter__(self):return self
            async def __aexit__(self,*args):pass
            async def initialize(self):pass
            async def call_tool(self,name,params=None):
                nonlocal disconnected
                calls.append(name)
                if name=='server_info':return result({})
                if name=='elucidate_spectra':return result({'accepted':[
                    {'feature_id':'a','job_id':'job-a'},{'feature_id':'b','job_id':'job-b'}]})
                self_jobs=['job-a','job-b']
                if params['job_ids']!=self_jobs:raise AssertionError('Changed accepted IDs')
                if fail_science:return result(error=True)
                if not disconnected:
                    disconnected=True;raise ConnectionResetError('Actual stream reset')
                return result({'counts':{'done':2},'phases':{'complete':2},'terminal':True,'jobs':[]})
        @asynccontextmanager
        async def stdio(*args,**kwargs):yield (object(),object())
        sdk=types.ModuleType('mcp');sdk.ClientSession=Session
        stdio_module=types.ModuleType('mcp.client.stdio');stdio_module.stdio_client=stdio
        stdio_module.StdioServerParameters=lambda **kwargs:kwargs
        modules={'mcp':sdk,'mcp.client':types.ModuleType('mcp.client'),'mcp.client.stdio':stdio_module}
        return args,calls,modules

    def test_connection_reset_reuses_acceptance_and_resume_never_resubmits(self):
        with tempfile.TemporaryDirectory() as tmp:
            args,calls,modules=self.run_fake(tmp)
            with patch.dict(sys.modules,modules),patch.object(client.asyncio,'sleep',new=AsyncMock()):
                asyncio.run(client.validate(args))
                saved=json.loads((args.output/'completion.json').read_text())
                self.assertEqual(saved['monitor_reconnections'],1)
                self.assertEqual(saved['agent_execution_interventions'],0)
                self.assertEqual(calls.count('elucidate_spectra'),1)
                event=json.loads((args.output/'connection-events.jsonl').read_text())
                self.assertTrue(event['reuse_saved_acceptance'])
                args.resume=True
                asyncio.run(client.validate(args))
                self.assertEqual(calls.count('elucidate_spectra'),1)
                self.assertEqual(json.loads((args.output/'completion.json').read_text())['monitor_reconnections'],1)

    def test_scientific_failure_is_not_reconnected_or_resubmitted(self):
        with tempfile.TemporaryDirectory() as tmp:
            args,calls,modules=self.run_fake(tmp,fail_science=True)
            with patch.dict(sys.modules,modules),self.assertRaisesRegex(RuntimeError,'scientific failure'):
                asyncio.run(client.validate(args))
            self.assertEqual(calls.count('elucidate_spectra'),1)
            self.assertEqual(calls.count('server_info'),1)
            self.assertFalse((args.output/'completion.json').exists())
