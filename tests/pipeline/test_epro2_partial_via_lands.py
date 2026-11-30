from copy import deepcopy
from types import SimpleNamespace as N
from pathlib import Path
from tempfile import TemporaryDirectory
import json,os,unittest
from sexpdata import loads
from jlc2kicad_tool.conversion.pcb.epro2_via_lands import fixed_land_policy,apply_empty_land_pair_rules,EDITOR
from jlc2kicad_tool.conversion.pcb.epro2_board import _via_land_options
from jlc2kicad_tool.kicad.kicad_document import nodes,value,write
from jlc2kicad_tool.source.epro2 import Epro2Error
from jlc2kicad_tool.source.epro2_design import uid,expr
from jlc2kicad_tool.conversion.rules.epro2_map import PlannedRules
from jlc2kicad_tool.conversion.rules.epro2_emit import render_rules
from jlc2kicad_tool.conversion.rules.epro2_gui import render_graphical_rules
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner


def model():
    matrix=[[4 for _ in range(i+1)] for i in range(13)]
    return N(blocked=False,selectors=[],rules=[
        N(kind='SAFE',name='general',default=True,line=1,context=N(safeSpacing=[N(layerId=1,isOpen=True,content=matrix)])),
        N(kind='OTHER',default=True,context=N(holeClearance=6)),N(kind='RADIUS',default=True)])


PROOF={'enabled':True,'evidence_level':'SOURCE_SEMANTICS_VERIFIED'}


class PartialViaLandTest(unittest.TestCase):
    def test_generated_mask_selector_and_foreign_group_fallback(self):
        for collision in (False, True):
            board=expr('kicad_pcb');doc=N(uuid='mask-selector',records=[])
            policy=fixed_land_policy(model(),EDITOR,PROOF)
            for i,hidden in enumerate(([15],[15,16],[24],[16,24])):
                key=uid(doc.uuid,'VIA',str(i))
                data={'viaType':'NORMAL','viaDiameter':14,'holeDiameter':8,'unusedInnerLayers':hidden}
                doc.records.append(N(kind='VIA',identifier=str(i),data=data))
                board.append(expr('via',expr('uuid',key),*_via_land_options(data,[15,16,24],partial_policy=policy)))
            if collision:
                board.append(expr('footprint','test',expr('group','EPRO2 omitted via annuli foreign In1.Cu',expr('members'))))
            plan=PlannedRules();report=apply_empty_land_pair_rules(plan,board,doc,policy)
            selector=next(r for r in report['layer_selectors'] if r['layer']=='In1.Cu')
            self.assertEqual(selector['mode'],'exact-enumeration' if collision else 'generated-mask-pattern')
            self.assertEqual(selector['queries_per_object'],2 if collision else 1)
            self.assertFalse(any('In10.Cu' in n for n in selector['groups']))
            self.assertTrue(all(r['bounds']=={'min':'0'} and r['layer'].startswith('In') for r in plan.rules))

    def test_exact_reserved_name_inside_footprint_is_rejected(self):
        doc=N(uuid='collision',records=[N(kind='VIA',identifier='v',data={
            'viaType':'NORMAL','viaDiameter':14,'holeDiameter':8,'unusedInnerLayers':[15]})])
        policy=fixed_land_policy(model(),EDITOR,PROOF)
        board=expr('kicad_pcb',expr('via',expr('uuid',uid(doc.uuid,'VIA','v')),
            *_via_land_options(doc.records[0].data,[15,16],partial_policy=policy)),
            expr('footprint','source',expr('group','EPRO2 omitted via annuli In1.Cu',expr('members'))))
        with self.assertRaisesRegex(Epro2Error,'ambiguous fixed via land group name'):
            apply_empty_land_pair_rules(PlannedRules(),board,doc,policy)

    def test_source_dominance_enables_exact_fixed_layer_diameters(self):
        policy=fixed_land_policy(model(),EDITOR,PROOF)
        self.assertTrue(policy['enabled'])
        source={'viaType':'NORMAL','viaDiameter':14,'holeDiameter':8,'unusedInnerLayers':[16,18]}
        result,=_via_land_options(source,[15,16,17,18],partial_policy=policy)
        self.assertEqual(str(result[0]),'padstack');self.assertEqual(str(value(result,'mode')),'custom')
        self.assertEqual({l[1]:value(l,'size') for l in nodes(result,'layer')},
                         {'F.Cu':.3556,'In1.Cu':.3556,'In2.Cu':.2032,'In3.Cu':.3556,'In4.Cu':.2032,'B.Cu':.3556})
        self.assertEqual(source['unusedInnerLayers'],[16,18])

    def test_rules_that_could_introduce_extra_barrel_checks_are_rejected(self):
        for variant in ('editor','blocked','radius','scope','disabled','copper','holes','missing'):
            with self.subTest(variant=variant):
                data=model();editor=EDITOR;proof=deepcopy(PROOF)
                if variant=='editor':editor='unknown'
                if variant=='blocked':data.blocked=True
                if variant=='radius':proof['evidence_level']='IMPLEMENTATION_VERIFIED'
                if variant=='scope':data.selectors=[N(ruleKeyValue={'OTHER':'override'})]
                if variant=='disabled':data.rules[0].context.safeSpacing[0].isOpen=False
                if variant=='copper':data.rules[0].context.safeSpacing[0].content[5][0]=5
                if variant=='holes':data.rules[1].context.holeClearance=0
                if variant=='missing':data.rules=data.rules[1:]
                policy=fixed_land_policy(data,editor,proof)
                self.assertFalse(policy['enabled']);self.assertIn('reason',policy)
                with self.assertRaises(Epro2Error):
                    _via_land_options({'unusedInnerLayers':[15]},[15,16],partial_policy=policy)

    def test_stricter_drill_to_copper_requires_absent_land_pair_adapter(self):
        data=model()
        for j in (2,4,5):data.rules[0].context.safeSpacing[0].content[12][j]=6.9
        policy=fixed_land_policy(data,EDITOR,PROOF)
        self.assertTrue(policy['enabled']);self.assertTrue(policy['requires_empty_layer_pair_rules'])

    def test_invalid_layer_mask_or_geometry_is_not_silently_converted(self):
        policy=fixed_land_policy(model(),EDITOR,PROOF)
        source={'viaType':'NORMAL','viaDiameter':14,'holeDiameter':8,'unusedInnerLayers':[15]}
        for fields in ({'unusedInnerLayers':[99]},{'unusedInnerLayers':[15,15]},{'unusedInnerLayers':[True]},
                       {'viaType':'MICRO'},{'holeDiameter':15},{'holeDiameter':0},
                       {'holeDiameter':float('nan')},{'viaDiameter':True}):
            with self.subTest(fields=fields),self.assertRaises((Epro2Error,ValueError)):
                _via_land_options({**source,**fields},[15,16],partial_policy=policy)

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'original KiCad is opt-in')
    def test_native_pair_scope_preserves_other_layers_visible_lands_and_drill_spacing(self):
        with TemporaryDirectory() as temp:
            root=Path(temp);project=root/'project';project.mkdir()
            board=loads('''(kicad_pcb (version 20260206) (generator pcbnew) (general (thickness 1.6))
              (paper "A4") (layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
              (gr_rect (start 0 0) (end 20 20) (stroke (width 0.05) (type default)) (fill none) (layer "Edge.Cuts")))''')
            doc=N(uuid='native barrel fixture',records=[]);keys=[]
            policy=fixed_land_policy(model(),EDITOR,PROOF)
            for case,gap in enumerate((.17,.14,.17,.17)):
                pair=[]
                for j in (0,1):
                    ident=f'v{case}-{j}';key=uid(doc.uuid,'VIA',ident);pair.append(key)
                    hidden=[16] if case==2 and j==1 else [15]
                    if case==1 and j==0:hidden=[15,16]
                    data={'viaType':'NORMAL','viaDiameter':.32/.0254,'holeDiameter':.3/.0254,'unusedInnerLayers':hidden,'groupId':0}
                    if not(case==3 and j==1):doc.records.append(N(kind='VIA',identifier=ident,data=data))
                    board.append(expr('via',expr('at',2+j*(.3+gap),3+case*3),expr('size',.32),expr('drill',.3),
                                      expr('layers','F.Cu','B.Cu'),expr('net',f'N{case}-{j}'),expr('uuid',key),
                                      *_via_land_options(data,[15,16],partial_policy=policy)))
                keys.append(pair)
            def base(name,kind,limit,layer=None):
                return dict(type='SAFE',name=name,source_rule='test',source_line=1,field='test',source_value=limit,
                            constraint=kind,bounds={'min':str(limit)},condition="A.Type == 'Via' && B.Type == 'Via'",
                            layer=layer,status='MAPPED',evidence='synthetic implementation boundary only')
            plan=PlannedRules(rules=[base('ordinary copper','clearance',.05),base('ordinary drill to copper','hole_clearance',.1),
                                     base('real drill to drill','hole_to_hole',.15),base('inner copper','clearance',.25,'In1.Cu'),
                                     base('inner drill to copper','hole_clearance',.25,'In1.Cu')])
            before=deepcopy(plan.rules);report=apply_empty_land_pair_rules(plan,board,doc,policy)
            self.assertEqual(plan.rules[:len(before)],before)
            self.assertTrue(report['written']);self.assertTrue(report['source_hole_to_hole_unchanged'])
            self.assertTrue(any(s['mode']=='generated-mask-pattern' for s in report['layer_selectors']))
            self.assertTrue(all(r['constraint']!='hole_to_hole' for r in plan.rules[len(before):]))
            write(project/'project.kicad_pcb',board)
            (project/'project.kicad_pro').write_text(json.dumps({'board':{'design_settings':{'rules':{'min_via_diameter':.3,'min_via_annular_width':0}}}}),encoding='utf8')
            runner=KiCadRunner(Path(os.environ['JLC_TEST_ORIGINAL_KICAD']),root/'work')
            for changed_layer,expected in ((False,{2,3}),(True,{0,1,2,3})):
                if changed_layer:
                    for row in plan.rules[:len(before)]:
                        if row['layer']=='In1.Cu':row['layer']='In2.Cu'
                graphical,_=render_graphical_rules(plan.rules,{k:[] for k in ('pours','rules','row_types','selectors','board_constraints')},[])
                (project/'project.kicad_dru').write_text(graphical,encoding='utf8')
                raw=runner.analyse_saved(project,str(changed_layer),parity=False,rpt=False)
                def cases(kind):
                    found={i['uuid'] for v in raw['violations'] if v['type']==kind for i in v['items']}
                    return {i for i,pair in enumerate(keys) if set(pair)&found}
                self.assertEqual(cases('hole_clearance'),expected)
                self.assertEqual(cases('clearance'),expected)
                self.assertEqual(cases('holes_co_located'),set())
                self.assertEqual(cases('hole_to_hole'),{1})
