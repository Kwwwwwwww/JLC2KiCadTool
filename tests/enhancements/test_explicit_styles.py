import unittest
from copy import deepcopy
from types import SimpleNamespace as O
from jlc2kicad_tool.conversion.schematic.enhancements.graphic_styles import *
from jlc2kicad_tool.conversion.schematic.enhancements.effective_attributes import display_data,repair_attributes
from jlc2kicad_tool.conversion.schematic.epro2_schematic import graphic

class ExplicitStyleTests(unittest.TestCase):
    def setUp(self):
        self.row=O(kind='RECT',identifier='r',data={'dotX1':0,'dotY1':0,'dotX2':10,'dotY2':10,'strokeWidth':1})
        self.target=graphic(self.row,lambda p:p)
    def test_stroke_enum(self):
        for source,dest in STROKES.items():
            apply_style(self.target,{'strokeStyle':source})
            self.assertEqual(str(value(one(self.target,'stroke'),'type')),dest)
    def test_unknown_stroke_is_transactional(self):
        before=deepcopy(self.target)
        with self.assertRaises(FrameError):apply_style(self.target,{'strokeStyle':'UNKNOWN'})
        self.assertEqual(before,self.target)
    def test_unknown_fill_is_explicit_diagnostic(self):
        notes=apply_style(self.target,{'fillStyle':'SOLID','fillColor':None})
        self.assertTrue(any('fill/color' in n for n in notes))
    def test_conflicting_fill_does_not_mutate(self):
        before=deepcopy(self.target)
        with self.assertRaises(FrameError):apply_style(self.target,{'fillStyle':'SOLID','fillColor':'','strokeStyle':'DOT'})
        self.assertEqual(before,self.target)
    def test_explicit_custom_attribute(self):
        comp=O(kind='COMPONENT',identifier='c',data={'rotation':0,'isMirror':False})
        attr=O(kind='ATTR',identifier='a',data=dict(parentId='c',key='Tolerance',value='1%',keyVisible=False,valueVisible=True,x=20,y=30,rotation=0,align='LEFT_MIDDLE',fontSize=10))
        page=O(uuid='page',records=[comp,attr]);doc=[S('kicad_sch')]
        r=repair_attributes(doc,page,[1,2]);self.assertEqual(len(r['mapped']),1)
        self.assertEqual(one(nodes(doc,'text')[0],'at')[1:3],[6.08,9.62])
        repair_attributes(doc,page,[1,2]);self.assertEqual(len(nodes(doc,'text')),1)
    def test_unknown_visibility_not_false(self):
        attr=O(data={'valueVisible':None,'keyVisible':False})
        with self.assertRaises(FrameError):display_data(attr)
    def test_binding_not_used_as_text(self):
        attr=O(data={'key':'Footprint','value':'uuid','valueVisible':True,'keyVisible':False})
        with self.assertRaises(FrameError):display_data(attr)

if __name__=='__main__':unittest.main()
