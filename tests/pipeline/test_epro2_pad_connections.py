from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import json,os,unittest
from shapely.geometry import Point,Polygon
from shapely.ops import unary_union
from jlc2kicad_tool.conversion.rules.epro2_pad_connections import apply_region_pad_connections
from jlc2kicad_tool.conversion.rules.epro2_model import Copper,PadConnection,PerLayer,Rule,Selector,TrackConnection
from jlc2kicad_tool.conversion.rules.epro2_emit import render_rules
from jlc2kicad_tool.kicad.kicad_document import nodes,one,read,value,write
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner
from test_epro2_pour_regions import fixture as pour_fixture


def fixture():
    board,doc,areas,model,plan=pour_fixture()
    rule=Rule('COPPER','default connection',True,100,Copper('mil',
        PerLayer(True,(PadConnection(1,'DIRECT',8,8,90),)),
        PerLayer(True,(PadConnection(1,'DIVERGENCE',8,8,90),)),
        PerLayer(True,(TrackConnection(1,'DIRECT'),))))
    model.rules.append(rule)
    plan.pours[0].update(connection_line=100,scoped_connection_status='WRITTEN',layer_id=1)
    zone=next(z for z in nodes(board,'zone') if value(z,'name')=='copper')
    one(zone,'connect_pads').pop(1)
    for fp in nodes(board,'footprint')[:2]:one(nodes(fp,'pad')[0],'net')[1]='GND'
    return board,doc,areas,model,plan


class RegionConnectionTest(unittest.TestCase):
    def test_explicit_default_inheritance_keeps_geometry_and_same_net_gate(self):
        b,d,a,m,p=fixture();before=deepcopy(b)
        result=apply_region_pad_connections(p,d,m,a,[],lambda *args,**kw:None)
        self.assertEqual(len(result['written']),2);self.assertEqual(b,before)
        generated=[r for r in p.rules if r.get('source_pad_connection_region')]
        self.assertTrue(all(r['source_pad_connection_region']['default_inherited'] for r in generated))
        self.assertTrue(all('A.NetName == B.NetName' in r['condition'] for r in generated))
        self.assertTrue(all(r['bounds']=={'style':'solid'} for r in generated))

    def test_custom_pour_unknown_scope_and_unknown_definition_are_not_guessed(self):
        for mode in ('custom','unresolved','unknown'):
            b,d,a,m,p=fixture();unresolved=[]
            if mode=='custom':m.selectors.append(Selector('POUR','pour',101,2,{'COPPER':'default connection'},{},{}))
            if mode=='unresolved':unresolved=[{'source_id':'unknown'}]
            if mode=='unknown':
                for area in a:area['source_rule_refs']['COPPER']='unknown'
            before=deepcopy(p.rules)
            self.assertFalse(apply_region_pad_connections(p,d,m,a,unresolved,lambda *args,**kw:None)['written'])
            self.assertEqual(p.rules,before)

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'original KiCad is opt-in')
    def test_native_direct_connection_edit_and_outside_thermal_survive_reopen(self):
        b,d,a,m,p=fixture();apply_region_pad_connections(p,d,m,a,[],lambda *args,**kw:None)
        with TemporaryDirectory() as temp:
            root=Path(temp)
            for mode,inside in (('source',True),('edited',False)):
                rules=deepcopy(p)
                if mode=='edited':
                    for r in rules.rules:
                        if r.get('source_pad_connection_region'):r['bounds']['style']='thermal_reliefs'
                folder=root/mode;folder.mkdir();write(folder/'project.kicad_pcb',b)
                (folder/'project.kicad_pro').write_text('{}',encoding='utf8')
                (folder/'project.kicad_dru').write_text(render_rules(rules),encoding='utf8')
                runner=KiCadRunner(Path(os.environ['JLC_TEST_ORIGINAL_KICAD']),root/(mode+'-work'))
                runner.analyse_saved(folder,'check',parity=False,rpt=False)
                pcb=read(folder/'project.kicad_pcb');zone=next(z for z in nodes(pcb,'zone') if value(z,'name')=='copper')
                copper=unary_union([Polygon([xy[1:3] for xy in one(poly,'pts')[1:]]).buffer(0) for poly in nodes(zone,'filled_polygon')])
                self.assertEqual(copper.covers(Point(15.3,15)),inside)
                self.assertFalse(copper.covers(Point(25.3,15)))
