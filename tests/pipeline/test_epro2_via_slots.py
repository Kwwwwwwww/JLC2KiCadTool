from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as N
from uuid import UUID
import json,os,unittest
from sexpdata import loads
from jlc2kicad_tool.conversion.pcb.epro2_via_lands import fixed_partial_padstack,apply_empty_land_pair_rules
from jlc2kicad_tool.kicad.kicad_document import S,nodes,one,value,write
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner
from jlc2kicad_tool.conversion.rules.epro2_map import PlannedRules
from jlc2kicad_tool.conversion.rules.epro2_emit import render_rules
from jlc2kicad_tool.conversion.rules.epro2_slots import apply_slot_clearances,EDITOR
from jlc2kicad_tool.conversion.rules.epro2_via_slots import apply_via_slot_clearances,VIA_SCOPE
from jlc2kicad_tool.source.epro2_design import uid
from test_epro2_slots import fixture as slot_fixture


def fixture(partial=False,odd=False):
    board,doc,model,members,areas,_=slot_fixture()
    board[:]=[n for n in board if not isinstance(n,list) or str(n[0])!='segment']
    doc.records[:]=[r for r in doc.records if r.kind!='LINE']
    for number,kind in ((1,'TOP'),(2,'BOTTOM')):
        doc.records.append(N(kind='LAYER',identifier=('LAYER',number),data=dict(use=True,layerType=kind)))
    if partial:
        one(board,'layers').insert(2,[4,'In1.Cu',S('signal')])
        one(board,'layers').insert(3,[6,'In2.Cu',S('signal')])
        for number in (15,16):doc.records.append(N(kind='LAYER',identifier=('LAYER',number),data=dict(use=True,layerType='SIGNAL')))
    row=model.rules[0].context.safeSpacing[0]
    row.content=list(map(list,row.content));row.content[8][5]=5;row.content[12][8]=6.9
    ids=[];policy={'enabled':True}
    for i,(y,x,gap,hole) in enumerate(((4,5,.13573,8),(8,5,.15129,13),(15,5,.11,8),(22,5.01,.11,8),(35,5,.2,8))):
        if odd=='both':hole+=.00004
        key=uid(doc.uuid,'VIA',f'via{i}');ids.append(key)
        data=dict(viaType='NORMAL',viaDiameter=14.00004 if odd else 14,holeDiameter=hole,
                  unusedInnerLayers=[15,16] if partial=='all' else [15] if partial else [],groupId=0)
        doc.records.append(N(kind='VIA',identifier=f'via{i}',data=data))
        via=loads(f'(via (at {x+1+.1778+gap:.6f} {y}) (size {0.355601 if odd else 0.3556:.6f}) (drill {hole*.0254:.6f}) (layers "F.Cu" "B.Cu") (net "N{i}") (uuid "{key}"))')
        if partial=='all':via.append([S('start_end_only'),S('yes')])
        elif partial:via.extend(fixed_partial_padstack(data,[15,16],policy))
        board.append(via)
    plan=PlannedRules();apply_slot_clearances(plan,board,doc,model,members,areas,EDITOR)
    policy['pair_rule_adapter']=apply_empty_land_pair_rules(plan,board,doc,policy)
    return board,doc,model,areas,plan,policy,ids


class ViaSlotTest(unittest.TestCase):
    def test_both_limits_and_nested_fixed_land_groups_are_preserved(self):
        board,doc,model,areas,plan,policy,ids=fixture(True)
        result=apply_via_slot_clearances(plan,board,doc,model,areas,EDITOR,policy)
        self.assertFalse(result['blocked']);self.assertEqual(result['source_vias'],5)
        self.assertEqual(len(result['size_classes']),2)
        coupled=[r for r in plan.rules if r.get('via_slot_coupling')]
        defaults={r['via_slot_coupling']['hole_nm']:r['via_slot_coupling']['native_min_nm']
                  for r in coupled if r['source_scope']=='source default'}
        self.assertEqual(defaults,{203200:126230,330200:161790})
        outer=next(g for g in nodes(board,'group') if g[1]==VIA_SCOPE)
        child=next(g for g in nodes(board,'group') if g[1].startswith('EPRO2 omitted via annuli'))
        self.assertIn(value(child,'uuid'),one(outer,'members'))
        self.assertFalse(set(ids)&set(one(outer,'members')[1:]))
        self.assertEqual(set(ids),set(one(child,'members')[1:]))

    def test_unknown_dimensions_groups_padstacks_and_selectors_do_not_receive_rules(self):
        for mode in ('dimensions','odd','group','source_group','padstack','selector','editor','source_blind','target_micro'):
            with self.subTest(mode=mode):
                b,d,m,a,p,policy,ids=fixture();editor=EDITOR
                if mode=='dimensions':
                    for v in nodes(b,'via'):one(v,'size')[1]=.4
                if mode=='odd':
                    for r in d.records:
                        if r.kind=='VIA':r.data['viaDiameter']=14.00004
                if mode=='group':b.append([S('group'),'user',[S('uuid'),str(UUID(int=900))],[S('members'),*ids]])
                if mode=='source_group':
                    for r in d.records:
                        if r.kind=='VIA':r.data['groupId']='unresolved'
                if mode=='padstack':
                    for v in nodes(b,'via'):v.append(loads('(padstack (mode custom) (layer "F.Cu" (size 0.4)))'))
                if mode=='selector':m.selectors.append(N(target_type='NET',ruleKeyValue={'SAFE':'fine'}))
                if mode=='editor':editor='unknown'
                if mode=='source_blind':
                    for r in d.records:
                        if r.kind=='VIA':r.data['viaType']='BLIND'
                if mode=='target_micro':
                    for v in nodes(b,'via'):v.insert(1,S('micro'))
                before=deepcopy(b);rules=deepcopy(p.rules)
                result=apply_via_slot_clearances(p,b,d,m,a,editor,policy)
                self.assertFalse(result['written']);self.assertEqual(b,before);self.assertEqual(p.rules,rules)

    def test_region_without_safe_does_not_contribute_default_against_other_object(self):
        b,d,m,a,p,policy,_=fixture()
        a.append(dict(source_id='copper_only',name='copper region',source_rule_refs={'COPPER':'solid'},
                      source_layer_id=1,layers=['F.Cu'],bounds_mm=[6.1,13,9,17]))
        d.records.append(N(kind='REGION',identifier='copper_only',data={'path':[['R',6.1,-13,2.9,4,0,0]]}))
        m.selectors.append(N(target_type='REGION',target='copper_only',ruleKeyValue={'COPPER':'solid'}))
        result=apply_via_slot_clearances(p,b,d,m,a,EDITOR,policy)
        self.assertFalse(result['blocked'])
        self.assertEqual(len(result['written']),4)
        self.assertTrue(all('copper region' not in r['condition'] for r in p.rules if r.get('via_slot_coupling')))

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'original KiCad is opt-in')
    def test_native_region_hole_dominance_size_edit_and_save_reopen(self):
        for partial,odd in ((False,False),(True,False),('all',False),(False,True),(False,'both')):
            b,d,m,a,p,policy,ids=fixture(partial,odd)
            result=apply_via_slot_clearances(p,b,d,m,a,EDITOR,policy);self.assertFalse(result['blocked'])
            with TemporaryDirectory() as temp:
                root=Path(temp)
                for mode,expected in (('source',{1,3,4}),('edit_rule',{1,2,3,4}),('edit_size',{0,1,2,3,4})):
                    board=deepcopy(b);plan=deepcopy(p)
                    if mode=='edit_rule':
                        for r in plan.rules:
                            if r.get('via_slot_coupling') and r['source_scope']=='fine area':r['bounds']['min']='0.2'
                    if mode=='edit_size':
                        for via in nodes(board,'via'):one(via,'drill')[1]=.25
                    folder=root/mode;folder.mkdir();write(folder/'project.kicad_pcb',board)
                    (folder/'project.kicad_pro').write_text('{}',encoding='utf8')
                    (folder/'project.kicad_dru').write_text(render_rules(plan),encoding='utf8')
                    runner=KiCadRunner(Path(os.environ['JLC_TEST_ORIGINAL_KICAD']),root/(mode+'-work'))
                    runner.analyse_saved(folder,'check',parity=False,rpt=False)
                    for step in ('refill-save','reopened'):
                        raw=json.loads((runner.reports/f'check-{step}.json').read_bytes())
                        hits={i['uuid'] for r in raw['violations'] if r['type']=='copper_edge_clearance' for i in r['items']}
                        self.assertEqual({i for i,k in enumerate(ids) if k in hits},expected,(partial,mode,step))
