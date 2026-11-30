from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as N
from unittest.mock import patch
import json,os,unittest
from sexpdata import loads
from jlc2kicad_tool.kicad.kicad_document import S,nodes,one,value,write
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner
from jlc2kicad_tool.conversion.rules.epro2_emit import render_rules
from jlc2kicad_tool.conversion.rules.epro2_edge_band import _band,_outline,apply_pad_edge_bands,verify_edge_bands
from jlc2kicad_tool.conversion.rules.epro2_pad_edges import apply_pad_edge_clearances,edge_window,PAD_SCOPE
from jlc2kicad_tool.conversion.rules.epro2_slots import EDITOR
from jlc2kicad_tool.source.epro2_design import uid
from test_epro2_pad_edges import main_edge_fixture


def fixture(legacy=False,known=True,at_edge=False):
    b,d,m,p,pad_id,edge_id=main_edge_fixture('line',.05,2)
    regional=deepcopy(m.rules[0]);regional.name='large';regional.default=False
    regional.context.safeSpacing[0].content[11][2]=59.1;m.rules.append(regional)
    area=dict(source_id='area',name='area',source_rule_refs={'SAFE':'large'},source_layer_id=1,
              layers=['F.Cu'],bounds_mm=[0 if at_edge else 3,4,5,6])
    d.records.append(N(kind='REGION',identifier='area',data={'path':[['R',3,-4,2,2,0,0]]}))
    m.selectors.append(N(target_type='REGION',target='area',ruleKeyValue={'SAFE':'large'}))
    x=area['bounds_mm'][0]
    zone=loads(f'''(zone (net "") (layer "F.Cu") (uuid "{uid('area')}") (name "area") (hatch edge .5)
        (connect_pads (clearance 0)) (min_thickness .1)
        (keepout (tracks allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints allowed))
        (polygon (pts (xy {x} 4) (xy 5 4) (xy 5 6) (xy {x} 6))))''')
    b.append(zone)
    if legacy:
        band,record=_band(b,zone,59.1*.0254,_outline(b));b.append(band)
        old=p.emit(regional,'safeSpacing[11][2]',59.1,'legacy PTH band','disallow',{'style':'pad'},
                   "A.Type == 'Pad' && A.Pad_Type == 'Through-hole' && A.enclosedByArea('area')"
                   f" && A.intersectsArea('{record['name']}')",scope='area',evidence='fixture legacy band')
        old.update(cell=[11,2],source_mil=59.1,edge_band=record['name'],main_outline={'source_area':'area'},target_mm='1.50114')
    if not known:d.records[:]=[r for r in d.records if r.kind!='PAD']
    result=apply_pad_edge_clearances(p,b,d,m,{},[area],EDITOR)
    return b,d,m,p,pad_id,result


class PadBandTests(unittest.TestCase):
    def test_all_copper_scope_and_revalidation_without_copper_geometry_changes(self):
        b,d,m,p,_,result=fixture();self.assertFalse(result['blocked']);before=deepcopy(b)
        with patch('jlc2kicad_tool.conversion.rules.epro2_edge_band.project_clearance_nm',return_value=1000000):
            report=apply_pad_edge_bands(p,b,{},None,None)
        self.assertEqual(len(report['bands']),1);record=report['bands'][0]
        self.assertEqual(record['source_layers'],['F.Cu']);self.assertEqual(record['layers'],['B.Cu','F.Cu'])
        self.assertTrue(record['all_copper']);self.assertEqual(record['offset_nm'],edge_window(59.1)['native_min_nm'])
        self.assertEqual(b[:-1],before)
        changed=[r for r in p.rules if r.get('pad_edge_mapping',{}).get('all_copper_edge_band')]
        self.assertEqual(len(changed),1);self.assertEqual(changed[0]['constraint'],'disallow')
        self.assertIn(PAD_SCOPE,changed[0]['condition']);self.assertIn('Position_X',changed[0]['condition'])
        verify_edge_bands(b,report)
        for mode in ('band_layers','source_layers','band_geometry','outline'):
            changed_board=deepcopy(b)
            band=next(z for z in nodes(changed_board,'zone') if value(z,'name')==record['name'])
            if mode=='band_layers':one(band,'layers')[:]=[S('layers'),'F.Cu']
            if mode=='source_layers':one(nodes(changed_board,'zone')[0],'layer')[1]='B.Cu'
            if mode=='band_geometry':one(one(band,'polygon'),'pts')[1][1]+=.01
            if mode=='outline':one(nodes(changed_board,'gr_line')[0],'start')[1]+=.01
            with self.subTest(mode=mode),self.assertRaises(ValueError):verify_edge_bands(changed_board,report)

    def test_no_rule_deleted_for_unclassified_pth_or_unrepresentable_area(self):
        b,d,m,p,_,result=fixture(legacy=True,known=False)
        self.assertFalse(result['written']);old=p.rules[0]
        self.assertNotIn('superseded_verified_pth_scope',old)
        with patch('jlc2kicad_tool.conversion.rules.epro2_edge_band.project_clearance_nm') as resolver:
            self.assertIsNone(apply_pad_edge_bands(p,b,{},None,None));resolver.assert_not_called()
        b,d,m,p,_,_=fixture(at_edge=True);before=deepcopy(b);old_rules=deepcopy(p.rules)
        with patch('jlc2kicad_tool.conversion.rules.epro2_edge_band.project_clearance_nm',return_value=1000000):
            report=apply_pad_edge_bands(p,b,{},None,None)
        self.assertFalse(report['bands']);self.assertTrue(report['retained_native'])
        self.assertEqual(b,before);self.assertEqual(p.rules,old_rules)

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'original KiCad is opt-in')
    def test_native_boundary_back_padstack_and_legacy_priority(self):
        cutoff=edge_window(59.1)['source_cutoff_nm']/1e6
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            for mode,gap,legacy,stack,known,expected in (
                ('below',cutoff-.000002,False,False,True,True),('above',cutoff+.000002,False,False,True,False),
                ('back_larger',cutoff+.01,False,True,True,True),('legacy_priority',1.5002,True,False,True,False),
                ('legacy_unknown',1.5002,True,False,False,True)):
                outputs={}
                for representation in ('direct','band'):
                    b,d,m,p,pad_id,_=fixture(legacy=legacy,known=known)
                    fp=next(f for f in nodes(b,'footprint') if any(value(pad,'uuid')==pad_id for pad in nodes(f,'pad')))
                    one(fp,'at')[1]=round(6-.3-gap,6)
                    if representation=='band':
                        with patch('jlc2kicad_tool.conversion.rules.epro2_edge_band.project_clearance_nm',return_value=1000000):
                            report=apply_pad_edge_bands(p,b,{},None,None)
                        if known:self.assertEqual(len(report['bands']),1)
                        else:self.assertIsNone(report)
                    if stack:nodes(fp,'pad')[0].append(loads('(padstack (mode custom) (layer "B.Cu" (shape circle) (size 2 2)))'))
                    folder=root/mode/representation;folder.mkdir(parents=True)
                    write(folder/'project.kicad_pcb',b);(folder/'project.kicad_pro').write_text('{}',encoding='utf8')
                    (folder/'project.kicad_dru').write_text(render_rules(p),encoding='utf8')
                    runner=KiCadRunner(Path(os.environ['JLC_TEST_ORIGINAL_KICAD']),folder/'check')
                    runner.analyse_saved(folder,'native',parity=False,rpt=False)
                    outputs[representation]={}
                    for step in ('refill-save','reopened'):
                        data=json.loads((runner.reports/f'native-{step}.json').read_bytes())
                        self.assertFalse([v for v in data['violations'] if v['type']=='rule_invalid'])
                        hits=[v for v in data['violations'] if v['type'] in ('copper_edge_clearance','items_not_allowed')
                              and pad_id in {i['uuid'] for i in v['items']}]
                        outputs[representation][step]=bool(hits)
                        self.assertEqual(bool(hits),expected,(mode,representation,step,hits))
                self.assertEqual(outputs['direct'],outputs['band'])
