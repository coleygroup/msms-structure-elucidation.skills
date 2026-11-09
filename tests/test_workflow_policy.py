"""Batch-size defaults never bypass execution accounting or explicit user choices."""
import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from msms_structure_elucidation import workflow_guard as guard


class WorkflowPolicyTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.output = self.root/'results'
        self.output.mkdir()
        self.proof = self.root/'user-choice.json'
        guard.write_json(self.proof, {'instruction':'Review the selected features only.'})
        (self.output/'review_report.html').write_text('<html><body>Automated rankings</body></html>')
        (self.output/'final_assessment.md').write_text('Automated results; no agent evidence review performed.')

    def register(self, count, **kwargs):
        features = [f'feature-{i}' for i in range(count)]
        self.path = guard.start(self.root,'batch-session','batch',features,self.output,**kwargs)
        self.data = guard.read_json(self.path)
        self.populate()

    def populate(self):
        for name in guard.PREREQUISITES:
            self.data['prerequisites'][name] = self.confirmation(status='done')
        for feature_id in self.data['features']:
            result = self.output/f'{feature_id}.json'
            guard.write_json(result, {'status':'ranked','prediction_complete':True,
                'spectra':{'20':[[31.0184,1.0]]},'candidates':[{'smiles':'CCO'}]})
            self.data['features'][feature_id] = {'outcome':'ranked','result':str(result),'review':''}
        self.save()

    def confirmation(self, **kwargs):
        return {'source':'user','reason':'Explicit scoped user instruction.',
                'evidence':[str(self.proof)],**kwargs}

    def save(self):
        guard.write_json(self.path,self.data)

    def add_review(self, feature_id, *, weak=False):
        feature = self.data['features'][feature_id]
        path = self.output/f'{feature_id}-review.json'
        guard.write_json(path, {'feature_id':feature_id,'source_result':feature['result'],
            'source_sha256':guard.sha256(Path(feature['result'])),'coverage':'complete',
            'reviewed_at':guard.now(),'energies_reviewed':['20'],
            'assessment':'The matched fragment supports an oxygen-containing scaffold.',
            'candidates_considered':['CCO'],'peak_evidence':[{'mz':31.0184,'energy':20}],
            'supporting_evidence':[],'conflicting_evidence':[],'ambiguities':[],
            'weak_evidence':weak,'important_unexplained_peaks':False})
        feature['review'] = str(path)
        self.save()

    def test_nine_unknowns_still_require_agent_reviews(self):
        self.register(9)
        result = guard.inspect_state(self.path)
        self.assertFalse(result['complete'])
        self.assertTrue(result['agent_analysis']['agent_review_required'])
        self.assertEqual(sum(x['kind']=='review' for x in result['issues']),9)
        hook = guard.hook({'session_id':'batch-session','hook_event_name':'Stop'},self.root)
        self.assertEqual(hook['decision'],'block')

    def test_ten_unknowns_finish_without_reviews_or_invented_skip_choices(self):
        self.register(10)
        result = guard.inspect_state(self.path)
        self.assertTrue(result['complete'])
        self.assertFalse(result['agent_analysis']['agent_review_required'])
        self.assertEqual(result['agent_analysis']['denovo_default'],'skip')
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(guard.main(['finish','--state',str(self.path)]),0)
        self.assertTrue(self.path.with_name('completion_receipt.json').exists())
        self.assertEqual(guard.hook({'session_id':'batch-session','hook_event_name':'Stop'},self.root),{})
        self.assertTrue(all('denovo' not in f for f in guard.read_json(self.path)['features'].values()))

    def test_large_no_candidate_outcome_does_not_force_user_followup(self):
        self.register(10)
        feature = self.data['features']['feature-0']
        feature['outcome'] = 'no_candidates'
        guard.write_json(Path(feature['result']),{'status':'no_candidates','spectra':{'20':[[31.0184,1.0]]}})
        self.save()
        self.assertTrue(guard.inspect_state(self.path)['complete'])

    def test_large_batch_still_blocks_running_jobs_and_incomplete_predictions(self):
        self.register(10)
        receipt = self.root/'running.json'
        guard.write_json(receipt,{'state':'running'})
        self.data['jobs'] = [{'job_id':'gpu','status_path':str(receipt)}]
        self.save()
        self.assertTrue(any(x['kind']=='job' for x in guard.inspect_state(self.path)['issues']))
        self.data['jobs'] = []
        path = Path(self.data['features']['feature-0']['result'])
        result = guard.read_json(path);result['prediction_complete'] = False;guard.write_json(path,result)
        self.save()
        result = guard.inspect_state(self.path)
        self.assertFalse(result['complete'])
        self.assertTrue(any(x['kind']=='feature' and x.get('feature_id')=='feature-0' for x in result['issues']))

    def test_user_opt_in_invalidates_previously_cached_no_review_completion(self):
        self.register(10)
        self.assertTrue(guard.inspect_state(self.path)['complete'])
        self.data['agent_review'] = self.confirmation(mode='required')
        self.save()
        result = guard.inspect_state(self.path)
        self.assertFalse(result['complete'])
        self.assertEqual(sum(x['kind']=='review' for x in result['issues']),10)

    def test_opt_in_for_one_feature_does_not_review_the_whole_large_batch(self):
        self.register(10)
        self.data['features']['feature-4']['agent_review'] = self.confirmation(mode='required')
        self.save()
        reviews = [x for x in guard.inspect_state(self.path)['issues'] if x['kind']=='review']
        self.assertEqual([x['feature_id'] for x in reviews],['feature-4'])
        self.add_review('feature-4',weak=True)
        # A review opt-in does not authorize/require de novo for the large batch.
        self.assertTrue(guard.inspect_state(self.path)['complete'])

    def test_explicit_large_denovo_request_is_enforced_without_automatic_reviews(self):
        self.register(10)
        feature = self.data['features']['feature-0']
        feature['denovo'] = self.confirmation(choice='frigid')
        self.save()
        result = guard.inspect_state(self.path)
        self.assertTrue(any(x['kind']=='route' for x in result['issues']))
        self.assertFalse(any(x['kind']=='review' for x in result['issues']))
        proposals = self.output/'proposals.json';guard.write_json(proposals,{'smiles':['CCO']})
        feature['denovo']['routes'] = {'frigid':{'status':'done','proposals':str(proposals),
            'scored_result':feature['result']}}
        self.save()
        self.assertTrue(guard.inspect_state(self.path)['complete'])

    def test_small_review_opt_out_needs_user_evidence(self):
        with self.assertRaisesRegex(ValueError,'policy-evidence'):
            guard.start(self.root,'batch-session','missing-proof',['one'],self.output,agent_review='skip')
        self.register(9,agent_review='skip',policy_evidence=str(self.proof))
        self.assertTrue(guard.inspect_state(self.path)['complete'])
        self.data['agent_review'] = {'mode':'skip'}
        self.save()
        self.assertEqual(guard.hook({'session_id':'batch-session','hook_event_name':'Stop'},self.root)['decision'],'block')

    def test_requested_scope_cannot_be_shrunk_to_change_the_cutoff(self):
        self.register(10)
        self.data['features'].pop('feature-9')
        self.save()
        result = guard.inspect_state(self.path)
        self.assertFalse(result['complete'])
        self.assertEqual(result['agent_analysis']['unknown_count'],10)
        self.assertTrue(any(x['kind']=='request' for x in result['issues']))

    def test_feature_finding_uses_unknown_count_instead_of_raw_file_count(self):
        self.path = guard.start(self.root,'batch-session','raw',[],self.output,inputs=['one.mzML'])
        features = [f'feature-{i}' for i in range(10)]
        manifest = self.root/'manifest.json';guard.write_json(manifest,features)
        guard.set_features(self.path,features,str(manifest))
        self.data = guard.read_json(self.path)
        self.populate()
        result = guard.inspect_state(self.path)
        self.assertEqual(result['agent_analysis']['unknown_count'],10)
        self.assertTrue(result['complete'])
