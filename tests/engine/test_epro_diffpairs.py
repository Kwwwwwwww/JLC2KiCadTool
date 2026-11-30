from copy import deepcopy
import unittest
import sexpdata
from jlc2kicad_tool.conversion.rules.epro_diffpairs import plan_names,plan_pair_clearance,rename_pcb,rename_schematic

class PairTests(unittest.TestCase):
    def test_slash_in_pair_names_and_target_collision(self):
        rows = [['NET', 'A/B_N', None, None, 1, 'pair', 0], ['NET', 'A/B_P', None, None, 1, 'pair', 1]]
        self.assertEqual([x['new'] for x in plan_names(rows)], ['A_B_N', 'A_B_P'])
        with self.assertRaisesRegex(ValueError, 'target_name_collision'):
            plan_names(rows + [['NET', 'A_B_P']])

    def test_pair_clearance_default_and_named_selection(self):
        rows=self.rows()+[
            ['RULE','10','differentialPair',1,['mm',5,7.9921,100,3,3,None,10]],
            ['RULE','10','wide',0,['mil',5,8,100,4,4,None,10]],
            ['RULE_SELECTOR',['DIFF_PAIR','DP1'],4,{10:'wide'}],
            ['RULE_SELECTOR',['DIFF_PAIR','DP2'],4,{}],
        ]
        plan=plan_pair_clearance(rows,plan_names(rows))
        self.assertEqual([p['clearance_mm'] for p in plan['pairs']],['0.1016','0.0762'])
        self.assertEqual(plan['router_defaults']['diff_pair_gap'],.0762)
        for p in plan['pairs']:
            self.assertIn('AB.isCoupledDiffPair()',p['condition'])
            self.assertIn("B.Type == 'Track'",p['condition'])
            self.assertIn("A.NetName == '"+p['target_nets'][0]+"'",p['condition'])

    def test_unknown_selector_never_uses_default_silently(self):
        rows=self.rows()+[
            ['RULE','10','differentialPair',1,['mm',5,7.9921,100,3,3,None,10]],
            ['RULE_SELECTOR',['DIFF_PAIR','DP1'],4,{'10':'missing'}],
        ]
        plan=plan_pair_clearance(rows,plan_names(rows))
        self.assertEqual([p['source_pair'] for p in plan['pairs']],['DP2'])
        self.assertEqual(plan['skipped'][0]['reason'],'diffpair_referenced_rule_not_unique')

    def test_already_recognized_pairs_keep_their_names(self):
        rows=[['NET','D-',None,None,1,'pair',0],['NET','D+',None,None,1,'pair',1]]
        self.assertTrue(all(r['old']==r['new'] for r in plan_names(rows)))
    def rows(self):
        return [['NET','USB_DM',None,None,1,'DP2',0,None],['NET','USB_DP',None,None,1,'DP2',1,None],
                ['NET','O_OUT',None,None,1,'DP1',0,None],['NET','O_IN',None,None,1,'DP1',1,None]]
    def test_source_pairs_and_readable_common_base(self):
        m=plan_names(self.rows());d={r['old']:r['new'] for r in m}
        self.assertEqual(d,{'USB_DM':'USB_D_N','USB_DP':'USB_D_P','O_OUT':'DP1_O_IN_O_OUT_N','O_IN':'DP1_O_IN_O_OUT_P'})
    def test_missing_polarity_duplicate_pair_and_name_collision_reject(self):
        for kind in ('missing','polarity','collision','duplicate'):
            r=self.rows()
            if kind=='missing':r.pop()
            if kind=='polarity':r[0][6]=2
            if kind=='collision':r.append(['NET','USB_D_P',None,None,1,None,None,None])
            if kind=='duplicate':r.append(deepcopy(r[0]))
            with self.assertRaises(ValueError):plan_names(r)
    def test_only_net_nodes_and_label_definitions_change(self):
        b=sexpdata.loads('(kicad_pcb (net "USB_DM") (segment (net "USB_DM") (start 1 2)) (gr_text "USB_DM"))')
        s=sexpdata.loads('(kicad_sch (label "USB_DM" (at 1 2 0)) (text "USB_DM") (symbol (property "Value" "USB_DM")))')
        rename_pcb(b,{'USB_DM':'USB_D_N'})
        self.assertEqual(b[1][1],'USB_D_N');self.assertEqual(b[3][1],'USB_DM')
        # Unknown symbol value could define a power net: refuse rather than
        # silently rename a component value or leave a real net unchanged.
        before=deepcopy(s)
        with self.assertRaises(ValueError):rename_schematic(s,{'USB_DM':'USB_D_N'})
        self.assertEqual(s,before)
        s.pop();rename_schematic(s,{'USB_DM':'USB_D_N'})
        self.assertEqual(s[1][1],'USB_D_N');self.assertEqual(s[2][1],'USB_DM')
