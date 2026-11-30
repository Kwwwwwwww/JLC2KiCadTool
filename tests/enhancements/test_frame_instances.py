import unittest
from types import SimpleNamespace as O
from jlc2kicad_tool.conversion.schematic.enhancements.frame_instances import *

def row(kind,ident,**data):return O(kind=kind,identifier=ident,data=data)

class FrameTests(unittest.TestCase):
    def setUp(self):
        self.lib=O(records=[row('META','meta',docType=20),row('CANVAS','c',originX=0,originY=0),
            row('GROUP','border-group',title='border'),
            row('RECT','outer',groupId='border-group',dotX1=0,dotY1=-80,dotX2=100,dotY2=0),
            row('RECT','inner',groupId='border-group',dotX1=2,dotY1=-78,dotX2=98,dotY2=-2),
            row('RECT','title',groupId='',dotX1=60,dotY1=-20,dotX2=98,dotY2=-2),
            row('TEXT','zone',groupId='border-group',x=20,y=-79,value='1'),
            row('ATTR','company',key='Company',valueVisible=True,x=70,y=-10),
            row('ATTR','version',key='Version',valueVisible=True,x=85,y=-10)])
        self.inst=O(row=row('COMPONENT','frame',x=12,y=20,rotation=0,isMirror=False),
            attrs={'Width':200,'Height':160,'Blade Width':2,'Border':'1','Title Block':'1','Title Block Position':'3'},
            fields={'Company':row('ATTR','a',x=182,y=10),'Version':row('ATTR','b',x=197,y=10)})
    def test_size_and_title_do_not_share_scale(self):
        p=frame_plan(self.lib,self.inst);r={x.identifier:x.data for x in p['records']}
        self.assertEqual((r['outer']['dotX2'],r['outer']['dotY1']),(200,-160))
        self.assertEqual((r['inner']['dotX2'],r['inner']['dotY1']),(198,-158))
        self.assertEqual(r['title']['dotX2']-r['title']['dotX1'],38)
        self.assertEqual(r['title']['dotX1'],160)
        self.assertEqual([x['record'] for x in p['omitted']],['zone'])
    def test_unchanged_size_is_not_rewritten(self):
        self.inst.attrs.update(Width=100,Height=80)
        self.assertIsNone(frame_plan(self.lib,self.inst))
    def test_conflicting_attribute_blocks_repair(self):
        self.inst.fields['Company'].data['x']+=1
        with self.assertRaises(FrameError):frame_plan(self.lib,self.inst)
    def test_missing_anchor_blocks_repair(self):
        self.inst.fields.pop('Company')
        with self.assertRaises(FrameError):frame_plan(self.lib,self.inst)
    def test_unknown_position_blocks_repair(self):
        self.inst.attrs['Title Block Position']='9'
        with self.assertRaises(FrameError):frame_plan(self.lib,self.inst)
    def test_margin_mismatch_blocks_repair(self):
        self.inst.attrs['Blade Width']=3
        with self.assertRaises(FrameError):frame_plan(self.lib,self.inst)
    def test_missing_dimension_blocks_repair(self):
        self.inst.attrs.pop('Height')
        with self.assertRaises(KeyError):frame_plan(self.lib,self.inst)
    def test_mirror_blocks_repair(self):
        self.inst.row.data['isMirror']=True
        with self.assertRaises(FrameError):frame_plan(self.lib,self.inst)

if __name__=='__main__':unittest.main()
