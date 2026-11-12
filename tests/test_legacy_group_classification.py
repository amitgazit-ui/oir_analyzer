import sys
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from classify_legacy_bc import classify

class LegacyGroupClassificationTests(unittest.TestCase):
    def test_drug_conditions_and_hek_stay_separate_from_standard_activation(self):
        paths=['11.6/exp010/fluorescence_results.xlsx','18.6/exp007/fluorescence_results.xlsx','18.6/16.6/exp002/fluorescence_results.xlsx','25:6/rflamp2hekcells.csv']
        results=[classify(p)[1] for p in paths]
        self.assertEqual(len({r['condition'] for r in results}),4)
        self.assertEqual(results[2]['experiment_type'],'drug_application')
        self.assertIn('no light activation',results[2]['condition'])
        self.assertIn('HEK',results[3]['condition'])

    def test_unconfirmed_treatment_or_expression_not_invented(self):
        dual=classify('20.1.26/20_2_26_#2_dual_pHluorin.xlsx')[1]
        calcium=classify('gcamp/exp001 wt27_271026_results/file.xlsx')[1]
        drug=classify('23:07/exp004 pink fsk roli/fluorescence_results.xlsx')[1]
        for p in [dual,calcium]:
            self.assertIn('unreviewed',p['condition'])
            self.assertNotIn('protocol',p)
        self.assertIn('PACmn status unconfirmed',drug['condition'])

    def test_puftmt_nested_inside_pacmn_folder_uses_actual_recording(self):
        result=classify('27:07:26/plate 2- rflamp2 pacmn/30:07:26/exp006 puftmt rflamp heks_0001_3stims_results/file.xlsx')
        self.assertEqual(result[0],'C6')
        self.assertIn('PufTMT3',result[1]['condition'])
