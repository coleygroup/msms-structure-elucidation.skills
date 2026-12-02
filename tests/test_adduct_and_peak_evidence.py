import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from msms_structure_elucidation import cli, preparation, worker
from msms_structure_elucidation.mgf import convert_mgf, entries
from msms_structure_elucidation.spectrum import inspect_ms


class MissingAdductTests(unittest.TestCase):
    def test_buddy_checks_each_supported_adduct_for_the_measured_polarity(self):
        seen = []

        class Engine:
            def __init__(self, config):
                self.data = []

            def load_mgf(self, path):
                for metadata, _ in entries(Path(path)):
                    seen.append(metadata['ADDUCT'])
                    formulas = ['C6H12O6'] if metadata['ADDUCT'] == '[M-H]-' else []
                    self.data.append(SimpleNamespace(identifier=metadata['TITLE'], candidate_formula_list=[
                        SimpleNamespace(formula=formula) for formula in formulas]))

            def annotate_formula(self):
                pass

        backend = SimpleNamespace(Msbuddy=Engine, MsbuddyConfig=lambda **args: args)
        with tempfile.TemporaryDirectory() as temp:
            spectrum = Path(temp) / 'unknown.ms'
            spectrum.write_text('>parentmass 179.0561\n>polarity negative\n>collision 20 eV\n59.01 1\n')
            with patch.dict(sys.modules, {'msbuddy': backend}), \
                    patch('msms_structure_elucidation.config.settings', return_value={}):
                hypotheses = worker.formula_candidates(str(spectrum), 'eV')
        self.assertGreater(len(seen), 1)
        self.assertTrue(all(adduct.endswith('-') for adduct in seen))
        self.assertEqual([(row['formula'], row['adduct']) for row in hypotheses], [('C6H12O6', '[M-H]-')])

    def test_resolved_adduct_reaches_prepared_scoring_and_preserves_input(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            spectrum, atlas = root / 'unknown.ms', root / 'atlas.mgf'
            original = '>parentmass 69.0311\n>charge 1+\n>collision 20 eV\n31.01 1\n'
            spectrum.write_text(original)
            atlas.write_text('BEGIN IONS\nADDUCT=[M+Na]+\nEND IONS\n')
            args = SimpleNamespace(input=str(spectrum), output_dir=str(root / 'out'), formula='C2H6O',
                                   model='iceberg', ms_pred_python='python', atlas_mgf=str(atlas), top_k=10,
                                   no_report=True, collision_unit='eV', prepare_only=True)
            sodium = {'formula': 'C2H6O', 'adduct': '[M+Na]+'}
            proton = {'formula': 'C3H8O', 'adduct': '[M+H]+'}
            with patch.object(cli, 'worker', side_effect=[
                [sodium, proton], {'library_structures': 1, 'missing_energies_ev': []},
            ]) as science:
                self.assertEqual(cli.run(args), 0)
            resolved = science.call_args.kwargs['spectrum']
            self.assertEqual(inspect_ms(resolved, 'eV')['adduct'], '[M+Na]+')
            self.assertEqual(spectrum.read_text(), original)
            prepared = root / 'out' / 'prepared.json'
            with patch.object(cli, 'worker', return_value={'candidates': [], 'scored_structures': 1}) as rank, \
                    patch('msms_structure_elucidation.visualize.write_structure_cache'):
                result = preparation.score(prepared, 'python')
            self.assertEqual(rank.call_args.kwargs['spectrum'], resolved)
            self.assertEqual((result['input'], result['adduct_source']), (str(spectrum.resolve()), 'BUDDY'))

    def test_conflicting_adducts_hold_preparation_and_mass_search_skips_buddy(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            spectrum = root / 'unknown.ms'
            spectrum.write_text('>parentmass 101\n>collision 20 eV\n51 1\n')
            args = SimpleNamespace(input=str(spectrum), output_dir=str(root / 'out'), formula=None, top_k=10,
                                   ms_pred_python='python', no_report=True, collision_unit='eV', prepare_only=True)
            hypotheses = [{'formula': 'C4H4O3', 'adduct': '[M+H]+'}, {'formula': 'C2H6O3', 'adduct': '[M+Na]+'}]
            with patch.object(cli, 'worker', return_value=hypotheses) as science:
                self.assertEqual(cli.run(args), 0)
            self.assertEqual([call.args[1] for call in science.call_args_list], ['formula'])
            receipt = Path(args.output_dir) / 'retrieval.json'
            result = json.loads(receipt.read_text())
            self.assertEqual(result['status'], 'needs_adduct')
            self.assertEqual(result['adduct_hypotheses'], hypotheses)
            args.mass_only = True
            with patch.object(cli, 'worker') as science:
                self.assertEqual(cli.run(args), 0)
                science.assert_not_called()
            self.assertEqual(json.loads(receipt.read_text())['status'], 'needs_adduct')

    def test_mgf_conversion_preserves_unknown_adduct_and_charge(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mgf = root / 'features.mgf'
            mgf.write_text('BEGIN IONS\nFEATURE_ID=1\nPEPMASS=179.0561\nCHARGE=1-\n'
                           'COLLISION_ENERGY=20 eV\n59.01 3\nEND IONS\n')
            row, = convert_mgf(mgf, root / 'out', 'eV')
            parsed = inspect_ms(Path(row['ms_path']), 'eV')
        self.assertIsNone(parsed['adduct'])
        self.assertEqual(parsed['metadata']['charge'], '1-')
        self.assertEqual(row['adduct_source'], 'unresolved')


class PeakEvidenceTests(unittest.TestCase):
    def test_export_uses_the_scored_denominator_and_preserves_repeated_peaks(self):
        experimental = {
            'stepped': SimpleNamespace(masses=[44.0, 44.0, 90.0], intens=[5.0, 3.0, 8.0]),
            '20.0': SimpleNamespace(masses=[60.0], intens=[4.0]),
        }
        predicted = {'stepped': SimpleNamespace(masses=[44.001]), '20': SimpleNamespace(masses=[])}
        alignment = [{'experimental_key': observed, 'prediction_key': predicted, 'atlas_key': predicted}
                     for observed, predicted in (('stepped', 'stepped'), ('20.0', '20'))]
        score, matches = worker._explained(experimental, predicted, alignment)
        export = worker._peak_evidence(experimental, alignment, matches)
        stepped, separate = export['energies'].values()
        self.assertEqual((stepped['matched_peak_count'], stepped['total_peak_count']), (2, 3))
        self.assertEqual(stepped['unexplained_peaks'], [{'mz': 90.0, 'intensity': 8.0}])
        self.assertAlmostEqual(stepped['matched_peaks'][0]['mass_error_da'], -0.001)
        self.assertEqual(separate['matched_peaks'], [])
        self.assertEqual(sum(row['matched_intensity'] for row in (stepped, separate)) /
                         sum(row['total_intensity'] for row in (stepped, separate)), score)
