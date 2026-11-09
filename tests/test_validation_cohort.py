"""Freeze real-format experimental inputs without leaking reference structures or truncating formulas."""
import csv
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


@unittest.skipUnless(importlib.util.find_spec('h5py'),'h5py is required')
class ValidationCohortTests(unittest.TestCase):
    def test_distinct_queries_keep_complete_formula_records_and_verified_units(self):
        import h5py
        script = Path(__file__).resolve().parents[1]/'scripts/build_validation_cohort.py'
        spec = importlib.util.spec_from_file_location('cohort_builder',script)
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dataset = root/'dataset'
            dataset.mkdir()
            rows = [{'spec':f'query{n}','inchikey':key,'formula':formula,
                     'ionization':'[M+H]+','instrument':'Orbitrap'} for n,key,formula in
                    [(1,'AAAAAAAAAAAAAA','C2H6O'),(2,'AAAAAAAAAAAAAA','C2H6O'),
                     (3,'BBBBBBBBBBBBBB','C3H8O'),(4,'CCCCCCCCCCCCCC','C3H8O')]]
            with (dataset/'labels.tsv').open('w',newline='') as stream:
                writer = csv.DictWriter(stream,fieldnames=list(rows[0]),delimiter='\t')
                writer.writeheader();writer.writerows(rows)
            with h5py.File(dataset/'spec_files.hdf5','w') as handle:
                for row in rows:
                    unit = 'NCE' if row['spec']=='query3' else 'eV'
                    text = f'#compound {row["spec"]}\n#parentmass 47.0491\n#formula {row["formula"]}\n'
                    text += f'#smiles CCO\n#InChiKey SECRET_REFERENCE\n>collision 20 {unit}\n31.0184 1.0\n'
                    handle.create_dataset(row['spec']+'.ms',data=[text],dtype=h5py.string_dtype())
            formulae = {'C2H6O':[['CCO','AAAAAAAAAAAAAA'],['COC','DDDDDDDDDDDDDD']],
                        'C3H8O':[['CCCO','CCCCCCCCCCCCCC'],['CCOC','EEEEEEEEEEEEEE']]}
            index = root/'index.hdf5'
            with h5py.File(index,'w') as handle:
                for formula,records in formulae.items():
                    handle.create_dataset(formula,data=[json.dumps(records)],dtype=h5py.string_dtype())
            output = root/'cohort'
            with patch.object(sys,'argv',[str(script),'--dataset',str(dataset),'--formula-index',str(index),
                    '--output',str(output),'--count','2','--min-candidates','1','--max-candidates','3']):
                builder.main()
            selected = list(csv.DictReader((output/'manifest.csv').open()))
            self.assertEqual([r['feature_id'] for r in selected],['query1','query4'])
            for path in (output/'spectra').glob('*.ms'):
                text = path.read_text()
                self.assertNotIn('SECRET_REFERENCE',text)
                self.assertNotIn('#smiles',text)
                self.assertNotIn('#formula',text)
                self.assertIn('>collision 20 eV\n31.0184 1.0',text)
            with h5py.File(output/'formula-index.hdf5') as handle:
                for formula,records in formulae.items():
                    self.assertEqual(json.loads(handle[formula][0]),records)


if __name__=='__main__':
    unittest.main()
