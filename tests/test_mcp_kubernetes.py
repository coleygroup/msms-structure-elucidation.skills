"""Single-cluster Kubernetes lifecycle and prediction group sizing."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from msms_structure_elucidation.mcp import kubernetes, pipeline
from msms_structure_elucidation.mcp.jobs import JobStore


class KubernetesTests(unittest.TestCase):
    def test_cpu_resources_and_placement_override_gpu_profile_on_one_backend(self):
        settings = {'image':'runtime@sha256:abc','nodeSelector':{'gpu':'node'},
            'gpu_resource':'vendor/gpu','resources':{'requests':{'cpu':'4','memory':'12Gi'},
                'limits':{'cpu':'4','memory':'12Gi'}},'cpu':{'nodeSelector':{'cpu':'node'},
                'resources':{'requests':{'cpu':'2','memory':'8Gi'},'limits':{'cpu':'2','memory':'8Gi'}}}}
        cpu = kubernetes.job_manifest(settings,'cpu',['python'],'cpu')['spec']['template']['spec']
        gpu = kubernetes.job_manifest(settings,'gpu',['python'],'gpu')['spec']['template']['spec']
        self.assertEqual(cpu['nodeSelector'],{'cpu':'node'})
        self.assertEqual(cpu['containers'][0]['resources']['requests'],{'cpu':'2','memory':'8Gi'})
        self.assertEqual(gpu['containers'][0]['resources']['requests']['vendor/gpu'],1)
        self.assertEqual(gpu['nodeSelector'],{'gpu':'node'})

    def test_direct_submissions_bound_gpu_allocations_independently_from_cpu(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            first,_ = store.create('model_inference',{'index':1},kind='gpu')
            second,_ = store.create('model_inference',{'index':2},kind='gpu')
            cpu,_ = store.create('infer_formulas',{},kind='cpu')
            backend = kubernetes.KubernetesBackend(store,{'mcp':{'max_concurrent_jobs':1,
                'kubernetes':{'shared_workspace':True,'image':'runtime@sha256:abc'}}})
            with patch.object(kubernetes,'kubectl',return_value=subprocess.CompletedProcess([],0,'{}','')) as api:
                backend.submit(first)
                backend.submit(second)
                backend.submit(cpu)
                self.assertEqual(api.call_count,2)
                self.assertEqual(store.status(second)['state'],'queued')
                # A runner result does not free an unconfirmed scheduler allocation.
                store.set_status(first,'done')
                backend.submit(second)
                self.assertEqual(api.call_count,2)
                store.set_status(first,'done',scheduler_confirmed=True)
                backend.submit(second)
                self.assertEqual(api.call_count,3)

    def test_cpu_pods_publish_gpu_requests_without_api_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            job, _ = store.create('model_inference', {})
            backend = kubernetes.KubernetesBackend(store, {'_mcp_dispatcher': {'host': 'coordinator', 'pid': -1},
                'mcp': {'kubernetes': {'shared_workspace': True}}})
            with patch.object(kubernetes, 'kubectl', side_effect=AssertionError('CPU pod used Kubernetes credentials')):
                backend.submit(job)
                backend.pump()
                self.assertEqual(backend.poll(job)['state'], 'queued')
                self.assertTrue(backend.cancel(job)['cancel_requested'])
                store.set_status(job, 'done')
                self.assertEqual(backend.poll(job)['state'], 'running')
    def test_manifest_has_finite_deadline_and_cpu_jobs_request_no_gpu(self):
        settings = {'image': 'example/runtime@sha256:abc', 'gpu_resource': 'vendor.example/gpu',
                    'affinity': {'nodeAffinity': {}}, 'resources': {'requests': {'cpu': '4'}, 'limits': {'cpu': '4'}}}
        manifest = kubernetes.job_manifest(settings, 'job', ['python', 'task'])
        self.assertEqual(manifest['spec']['backoffLimit'], 0)
        self.assertGreater(manifest['spec']['activeDeadlineSeconds'], 0)
        self.assertNotIn('ttlSecondsAfterFinished', manifest['spec'])  # collection owns deletion
        self.assertEqual(manifest['spec']['template']['spec']['containers'][0]['resources']['limits']['vendor.example/gpu'], 1)
        cpu = kubernetes.job_manifest(settings, 'cpu', ['python', 'task'], 'cpu')
        self.assertNotIn('vendor.example/gpu', cpu['spec']['template']['spec']['containers'][0]['resources']['limits'])
        self.assertEqual(settings['resources']['limits'], {'cpu': '4'})

    def test_context_and_namespace_are_required(self):
        with self.assertRaisesRegex(ValueError, 'context'):
            kubernetes.kubectl({}, 'get', 'jobs')

    def test_resource_wait_and_node_runtime_have_separate_deadlines(self):
        settings = {'image':'runtime@sha256:abc','deadline_seconds':172800,
                    'runtime_deadline_seconds':7200}
        manifest = kubernetes.job_manifest(settings,'queued',['python'])
        self.assertEqual(manifest['spec']['activeDeadlineSeconds'],172800)
        self.assertEqual(manifest['spec']['template']['spec']['activeDeadlineSeconds'],7200)
        legacy = kubernetes.job_manifest({'image':'runtime@sha256:abc'},'legacy',['python'])
        self.assertEqual(legacy['spec']['activeDeadlineSeconds'],7200)
        self.assertNotIn('activeDeadlineSeconds',legacy['spec']['template']['spec'])
        with self.assertRaisesRegex(ValueError,'runtime deadline'):
            kubernetes.job_manifest({**settings,'runtime_deadline_seconds':0},'invalid',['python'])

    def allocation_records(self, node='broken-node', started=None):
        return {'job':{'status':{'failed':1}},'logs':'Container never started; logs unavailable',
            'pods':{'items':[{'spec':{'nodeName':node},'status':{'phase':'Failed',
                'reason':'UnexpectedAdmissionError','message':'Allocate failed due to requested number of devices unavailable',
                'containerStatuses':[{'state':{'terminated':{'exitCode':137,'startedAt':started}}}]}}]}}

    def test_prestart_allocation_rejection_retries_same_job_on_another_node(self):
        with tempfile.TemporaryDirectory() as tmp:
            store=JobStore(Path(tmp));job,_=store.create('model_inference',{'frozen':'inputs'},kind='gpu')
            original=(store.path(job)/'request.json').read_bytes()
            store.set_launch(job,backend='kubernetes',kubernetes_job='first-job')
            store.set_status(job,'submitted')
            settings={'shared_workspace':True,'image':'runtime@sha256:abc','affinity':{'nodeAffinity':{}}}
            backend=kubernetes.KubernetesBackend(store,{'mcp':{'kubernetes':settings}})
            failure=subprocess.CompletedProcess([],0,json.dumps({'status':{'conditions':[
                {'type':'Failed','status':'True'}]}}),'')
            with patch.object(kubernetes,'kubectl',return_value=failure), \
                    patch.object(backend,'archive',return_value=self.allocation_records()) as archive:
                self.assertEqual(backend._poll(job)['state'],'queued')
                archive.assert_called_once_with(job,require_logs=False)
            self.assertEqual(store.launch(job)['kubernetes_attempt'],1)
            self.assertTrue((store.path(job)/'kubernetes-attempt-0-pods.txt').is_file())
            with patch.object(kubernetes,'kubectl',side_effect=AssertionError('Queued retry polled the old allocation')):
                self.assertEqual(backend._poll(job)['state'],'queued')
            self.assertEqual(store.launch(job)['kubernetes_attempt'],1)
            with patch.object(kubernetes,'kubectl',return_value=subprocess.CompletedProcess([],0,'{}','')):
                backend.submit(job)
            manifest=json.loads((store.path(job)/'kubernetes-job.json').read_text())
            self.assertTrue(manifest['metadata']['name'].endswith('-r1'))
            terms=manifest['spec']['template']['spec']['affinity']['nodeAffinity'][
                'requiredDuringSchedulingIgnoredDuringExecution']['nodeSelectorTerms']
            self.assertEqual(terms[0]['matchExpressions'][0]['values'],['broken-node'])
            self.assertEqual(settings['affinity'],{'nodeAffinity':{}})
            self.assertEqual((store.path(job)/'request.json').read_bytes(),original)

    def test_allocation_retries_are_bounded_and_started_science_is_not_retried(self):
        for exhausted,started in [(True,None),(False,'2026-01-01T00:00:00Z')]:
            with self.subTest(exhausted=exhausted,started=started), tempfile.TemporaryDirectory() as tmp:
                store=JobStore(Path(tmp));job,_=store.create('model_inference',{},kind='gpu')
                store.set_launch(job,backend='kubernetes',kubernetes_job='failed-job',kubernetes_attempt=int(exhausted))
                store.set_status(job,'submitted')
                backend=kubernetes.KubernetesBackend(store,{'mcp':{'kubernetes':{
                    'shared_workspace':True,'infrastructure_retries':1}}})
                failure=subprocess.CompletedProcess([],0,json.dumps({'status':{'conditions':[
                    {'type':'Failed','status':'True'}]}}),'')
                with patch.object(kubernetes,'kubectl',return_value=failure), \
                        patch.object(backend,'archive',return_value=self.allocation_records(started=started)):
                    self.assertEqual(backend._poll(job)['state'],'failed')

    def test_runner_result_is_not_completion_until_job_and_pod_succeed(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            job, _ = store.create('model_inference', {})
            store.set_launch(job, kubernetes_job='job')
            store.set_status(job, 'done')
            backend = kubernetes.KubernetesBackend(store, {'mcp': {'kubernetes': {'shared_workspace': True}}})
            pending = subprocess.CompletedProcess([], 0, json.dumps({'status': {'active': 1}}), '')
            with patch.object(kubernetes, 'kubectl', return_value=pending):
                self.assertEqual(backend.poll(job)['state'], 'running')
            complete = subprocess.CompletedProcess([], 0, json.dumps({'status': {'conditions': [
                {'type': 'Complete', 'status': 'True'}]}}), '')
            pods = {'pods': {'items': [{'status': {'phase': 'Succeeded', 'containerStatuses': [
                {'state': {'terminated': {'exitCode': 0}}}]}}]}}
            with patch.object(kubernetes, 'kubectl', return_value=complete), patch.object(backend, 'archive', return_value=pods):
                self.assertTrue(backend.poll(job)['scheduler_confirmed'])
            with patch.object(kubernetes, 'kubectl', side_effect=AssertionError('terminal receipt was queried again')):
                self.assertEqual(backend.poll(job)['state'], 'done')


class GroupingTests(unittest.TestCase):
    def test_measured_rate_targets_duration_and_gpu_batch_is_independent(self):
        config = {'mcp': {'prediction_group_size': 'auto', 'target_prediction_seconds': 600,
                           'max_group_candidates': 100000},
                  'models': {'simulator': {'batch_size': 128, 'spectra_per_second': 500}}}
        with patch('msms_structure_elucidation.hostprobe.ram_gb', return_value=(128., 128.)):
            self.assertEqual(pipeline.group_size(config, 'iceberg', 5), 60000)
            self.assertEqual(pipeline.group_size({}, 'glacier'), 4096)
        config['mcp']['prediction_group_size'] = 512
        self.assertEqual(pipeline.group_size(config, 'iceberg'), 512)

    def test_invalid_group_size_is_rejected(self):
        with self.assertRaises(ValueError):
            pipeline.group_size({'mcp': {'prediction_group_size': 0}}, 'iceberg')

    def test_auto_group_is_bounded_by_available_memory(self):
        with patch('msms_structure_elucidation.hostprobe.ram_gb', return_value=(2., .5)):
            self.assertLess(pipeline.group_size({}, 'glacier', 5), 1000)


if __name__ == '__main__':
    unittest.main()
