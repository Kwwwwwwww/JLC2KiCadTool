from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as N
import json,math,os,unittest
from sexpdata import loads
from jlc2kicad_tool.conversion.rules.epro2_length import apply_length_model,EDITOR
from jlc2kicad_tool.conversion.rules.epro2_map import PlannedRules,net_scope
from jlc2kicad_tool.conversion.rules.epro2_emit import render_rules
from jlc2kicad_tool.kicad.kicad_document import nodes,write
from jlc2kicad_tool.source.epro2_design import uid
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner


def fixture():
    board=loads('''(kicad_pcb (version 20260206) (generator pcbnew) (general (thickness 1.6))
      (paper "A4") (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
      (gr_rect (start 0 0) (end 30 30) (stroke (width 0.05) (type default)) (fill none) (layer "Edge.Cuts")))''')
    records=[]
    for i,(kind,net) in enumerate((('LINE','PAIR_P'),('ARC','PAIR_N'))):
        records.append(N(kind=kind,identifier=str(i),data={'netName':net}))
        points=f'(start 5 5) (end {5+math.pi+.0221:.6f} 5)' if i==0 else '(start 5 10) (mid 6 11) (end 7 10)'
        board.append(loads(f'({"segment" if i==0 else "arc"} {points} (width 0.1) (layer "F.Cu")'
                           f' (net "{net}") (uuid "{uid("board",kind,str(i))}"))'))
    board.append(loads(f'(via (at 5 5) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "PAIR_P") (uuid "{uid("board","VIA","v")}"))'))
    board.append(loads(f'(segment (start 10 20) (end 25 20) (width 0.1) (layer "B.Cu") (net "OTHER") (uuid "{uid("board","LINE","other")}"))'))
    doc=N(kind='PCB',uuid='board',records=records)
    fp=N(kind='FOOTPRINT',uuid='fp',records=[N(kind='PAD',identifier='p',data={'padLen':0})])
    item=dict(name='source pair',type='DIFFER_ENTAIL',constraint='skew',source_rule='rule',source_line=1,
              field='differPairLenTolerMax',layer=None,bounds={'max':'0.127'},
              condition=net_scope(['PAIR_P','PAIR_N'],'A'),source_differential_members=['PAIR_P','PAIR_N'])
    return PlannedRules(rules=[item]),doc,[doc,fp],board


class LengthModelTest(unittest.TestCase):
    def test_only_object_scope_changes_and_second_pass_is_idempotent(self):
        plan,doc,docs,board=fixture();old=deepcopy(board);before=deepcopy(plan.rules[0])
        doc.records.append(N(kind='PAD_NET',identifier='override',data={'padLen':None}))
        result=apply_length_model(plan,doc,docs,board,{},EDITOR)
        self.assertEqual(result['written'],['source pair']);self.assertEqual(board,old)
        self.assertEqual(plan.rules[0]['bounds'],before['bounds'])
        self.assertIn("A.Type == 'Track'",plan.rules[0]['condition'])
        self.assertFalse(apply_length_model(plan,doc,docs,board,{},EDITOR)['written'])

    def test_unverified_internal_lengths_missing_tracks_and_unknown_version_are_guarded(self):
        for variant in ('nonzero','invalid','unknown_field','missing','modified','editor'):
            with self.subTest(variant=variant):
                plan,doc,docs,board=fixture();editor=EDITOR
                if variant=='nonzero':docs[1].records[0].data['padLen']=2
                if variant=='invalid':docs[1].records[0].data['padLen']='0'
                if variant=='unknown_field':docs[1].records[0].data['pinLength']=0
                if variant=='missing':board.remove(nodes(board,'arc')[0])
                if variant=='modified':plan.rules[0]['condition']='1 == 1'
                if variant=='editor':editor='unknown'
                before=deepcopy(plan.rules)
                result=apply_length_model(plan,doc,docs,board,{},editor)
                self.assertFalse(result['written']);self.assertEqual(plan.rules,before)
                self.assertTrue(result['blocked'] or not result['enabled'])

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'original KiCad is opt-in')
    def test_native_arc_line_via_exclusion_value_edit_save_and_reopen(self):
        with TemporaryDirectory() as temp:
            root=Path(temp);folder=root/'project';folder.mkdir()
            plan,doc,docs,board=fixture();apply_length_model(plan,doc,docs,board,{},EDITOR)
            write(folder/'project.kicad_pcb',board)
            (folder/'project.kicad_pro').write_text('{}',encoding='utf8')
            runner=KiCadRunner(Path(os.environ['JLC_TEST_ORIGINAL_KICAD']),root/'work')
            for label,limit,expected in (('original','0.127',0),('edited','0.001',1)):
                plan.rules[0]['bounds']['max']=limit
                (folder/'project.kicad_dru').write_text(render_rules(plan),encoding='utf8')
                runner.analyse_saved(folder,label,parity=False,rpt=False)
                for stage in ('refill-save','reopened'):
                    r=json.loads((runner.reports/f'{label}-{stage}.json').read_bytes())
                    hits=[v for v in r['violations'] if v['type']=='skew_out_of_range']
                    self.assertEqual(len(hits),expected,(stage,hits))
                    if hits:self.assertIn('0.0221',hits[0]['description'])
