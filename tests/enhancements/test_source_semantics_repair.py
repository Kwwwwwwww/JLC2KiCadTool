from copy import deepcopy
from types import SimpleNamespace as Obj
import unittest
from test_layout import fixture,record
from jlc2kicad_tool.conversion.schematic.enhancements.source_semantics_repair import *
from jlc2kicad_tool.conversion.schematic.enhancements.native_checks import expand_to_ink,measure_page
from jlc2kicad_tool.conversion.schematic.enhancements.native_svg_bounds import BoundsError
import sexpdata
import tempfile
from pathlib import Path
from collections import defaultdict

class SourceDisplayTests(unittest.TestCase):
    def setUp(self):
        self.symbol=sexpdata.loads('(symbol (at 10 20 0))')
        self.target=sexpdata.loads('(property "Footprint" "project-lib:binding" (at 20 30 0) (effects (font (size 1.27 1.27))))')
        self.source=record('ATTR','field',valueVisible=True,keyVisible=False,fontSize=10,
                           fontWeight=True,italic=False,rotation=0,align='LEFT_BOTTOM')
    def test_property_anchor_and_size_preserve_binding(self):
        explicit_property_style(self.target,self.source,self.symbol)
        self.assertEqual(self.target[2],'project-lib:binding')
        self.assertEqual(one(self.target,'at'),[S('at'),20,30,0])
        self.assertEqual(one(one(one(self.target,'effects'),'font'),'size')[1:],[1.524,1.524])
        self.assertEqual(one(one(self.target,'effects'),'justify')[1:],[S('left'),S('bottom')])
    def test_parent_rotation_compensated_for_explicit_global_angle(self):
        one(self.symbol,'at')[3]=90
        notes=explicit_property_style(self.target,self.source,self.symbol)
        self.assertEqual(one(self.target,'at')[3],90)
        self.assertIn('rotated_or_mirrored_property_justification_retained',notes)
    def test_unknown_source_defaults_remain_unchanged(self):
        for k in ('fontSize','rotation','align','fontWeight','italic','valueVisible'):self.source.data[k]=None
        before=deepcopy(self.target);notes=explicit_property_style(self.target,self.source,self.symbol)
        self.assertEqual(self.target,before);self.assertEqual(len(notes),3)
    def test_invalid_visibility_or_decoration_does_not_mutate(self):
        for key,val in [('valueVisible','yes'),('keyVisible',True),('underline',True),('fontSize',-1)]:
            with self.subTest(key=key):
                s=deepcopy(self.source);s.data[key]=val;before=deepcopy(self.target)
                with self.assertRaises(FrameError):explicit_property_style(self.target,s,self.symbol)
                self.assertEqual(self.target,before)
    def test_explicit_hide_is_respected(self):
        self.source.data['valueVisible']=False
        explicit_property_style(self.target,self.source,self.symbol)
        self.assertTrue(hidden(one(self.target,'effects')))
    def test_user_default_font_policy_allows_source_font_family(self):
        page,docs,doc,text,*_=fixture();text.data['fontFamily']='Arial'
        result=repair_source_page(doc,page,docs)
        self.assertEqual(len(result['texts']),1)
        self.assertTrue(result['texts'][0]['changed'])
        self.assertFalse(nodes(one(one(nodes(doc,'text')[0],'effects'),'font'),'face'))
    def test_nonuniform_source_transform_rejected(self):
        page,docs,doc,text,frame,_=fixture()
        other=deepcopy(frame);other.identifier='second';page.records.append(other)
        sym=deepcopy(nodes(doc,'symbol')[0]);one(sym,'uuid')[1]=uid(page.uuid,'component','second');one(sym,'at')[1]+=1;doc.append(sym)
        with self.assertRaisesRegex(FrameError,'one source coordinate'):repair_source_page(doc,page,docs)

class InkFitTests(unittest.TestCase):
    def test_full_glyph_bbox_expands_without_scaling(self):
        _,_,doc,*_=fixture();before=deepcopy(doc)
        m={'paint_bbox_mm':[-3,-4,90,70],'paper_mm':[80,60],'all_ink_inside':False}
        r=expand_to_ink(doc,m)
        self.assertGreater(r['translation_mm'][0],3)
        self.assertGreater(r['paper_mm'][0],93)
        self.assertTrue(r['all_other_data_preserved'])
        restored=deepcopy(doc)
        from jlc2kicad_tool.conversion.schematic.enhancements.layout import translate_page
        translate_page(restored,[-x for x in r['translation_mm']]);one(restored,'paper')[:]=one(before,'paper')
        self.assertEqual(restored,before)
    def test_unknown_svg_page_association_cannot_pass(self):
        _,_,doc,*_=fixture()
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'wrong.svg';p.write_text('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 297 210"/>')
            with self.assertRaisesRegex(BoundsError,'associated schematic'):measure_page(doc,p)

class NetPortTests(unittest.TestCase):
    def setUp(self):
        self.port=record('COMPONENT','port',x=0,y=0,rotation=0,isMirror=False)
        self.inst=Obj(row=self.port,attrs={'Name':'SIGNAL','Relevance':'[]'})
        self.lib=Obj(records=[record('PART','part'),record('CANVAS','canvas',originX=0,originY=0),
             record('PIN','pin',partId='part',x=0,y=0,length=10,rotation=180,pinShape='NONE'),
             record('ATTR','n',parentId='pin',key='Pin Number',value='1',valueVisible=False),
             record('ATTR','t',parentId='pin',key='Pin Type',value='IN',valueVisible=False)])
        self.page=Obj(records=[record('LINE','line',lineGroup='wire',startX=0,startY=0,endX=10,endY=0)])
        self.parents=defaultdict(list,wire=[record('ATTR','net',key='NET',value='SIGNAL')])
        self.doc=sexpdata.loads('(kicad_sch (global_label "SIGNAL" (shape passive) (at 0 0 0) (uuid "label")))')
    def test_verified_existing_net_gets_pin_direction_without_new_connection(self):
        r=netport_shape(self.doc,self.page,self.port,self.inst,self.lib,self.parents,[0,0])
        self.assertTrue(r['changed']);self.assertEqual(r['shape'],'input')
        label=nodes(self.doc,'global_label')[0]
        self.assertEqual(label[1],'SIGNAL');self.assertEqual(one(label,'at')[1:],[0,0,0])
    def test_conflicting_wire_name_rejected_without_changes(self):
        self.parents['wire'][0].data['value']='DIFFERENT';before=deepcopy(self.doc)
        with self.assertRaisesRegex(FrameError,'WIRE.NET'):
            netport_shape(self.doc,self.page,self.port,self.inst,self.lib,self.parents,[0,0])
        self.assertEqual(self.doc,before)
    def test_hierarchy_relevance_not_treated_as_global(self):
        self.inst.attrs['Relevance']='["other-sheet"]'
        with self.assertRaisesRegex(FrameError,'hierarchy'):
            netport_shape(self.doc,self.page,self.port,self.inst,self.lib,self.parents,[0,0])
    def test_ambiguous_wire_crossing_rejected(self):
        self.page.records.append(record('LINE','cross',lineGroup='other',startX=0,startY=-10,endX=0,endY=10))
        with self.assertRaisesRegex(FrameError,'exactly one source WIRE'):
            netport_shape(self.doc,self.page,self.port,self.inst,self.lib,self.parents,[0,0])

if __name__=='__main__':unittest.main()
