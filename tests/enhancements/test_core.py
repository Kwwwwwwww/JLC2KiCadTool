import math
import unittest
from jlc2kicad_tool.conversion.models3d.core import *

def matrix(x=0,y=0,z=1.6,a=0):
    c=math.cos(math.radians(a));s=math.sin(math.radians(a))
    return [[c,-s,0,x],[s,c,0,y],[0,0,1,z]]

class MatchingTests(unittest.TestCase):
    def setUp(self):
        self.source=[Component('A',1,2,0,'F.Cu'),Component('B',5,3,90,'F.Cu'),Component('C',8,7,180,'F.Cu')]
        self.target=[Component(c.ref,c.x+10,-c.y+20,c.angle,c.side) for c in self.source]
    def test_translation_and_y_inversion(self):
        self.assertEqual(verify_board_alignment(self.source,self.target)['offset_mm'],(10,20))
    def test_coordinate_fallback(self):
        self.assertEqual(match_component('',(5,3),self.source,set())[0].ref,'B')
    def test_reference_conflict_does_not_fall_back(self):
        with self.assertRaises(Unsupported):match_component('A',(5,3),self.source,set())
    def test_duplicate_reference(self):
        with self.assertRaises(Unsupported):unique_map(self.source+[self.source[0]])
    def test_ambiguous_coordinates(self):
        with self.assertRaises(Unsupported):match_component('',(1,2),self.source+[Component('D',1,2,0,'F.Cu')],set())
    def test_duplicate_assignment(self):
        with self.assertRaises(Unsupported):match_component('A',(1,2),self.source,{'A'})
    def test_same_reference_resolved_by_position_and_identity(self):
        src=[Component('X',1,2,0,'F.Cu',uid='one'),Component('X',3,4,0,'F.Cu',uid='two')]
        self.assertEqual(match_component('X',(3,4),src,{'one'})[0].key,'two')
    def test_same_reference_same_position_is_ambiguous(self):
        src=[Component('X',1,2,0,'F.Cu',uid='one'),Component('X',1,2,0,'F.Cu',uid='two')]
        with self.assertRaises(Unsupported):match_component('X',(1,2),src,set())
    def test_missing_model_is_not_error(self):
        self.assertEqual(match_component('B',(5,3),self.source,set())[0].ref,'B')
    def test_no_coordinate_match(self):
        with self.assertRaises(Unsupported):match_component('',(50,50),self.source,set())
    def test_scale_conflict(self):
        self.target[1].x*=2
        with self.assertRaises(Unsupported):verify_board_alignment(self.source,self.target)
    def test_angle_conflict(self):
        self.target[1].angle+=1
        with self.assertRaises(Unsupported):verify_board_alignment(self.source,self.target)
    def test_layer_conflict(self):
        self.target[1].side='B.Cu'
        with self.assertRaises(Unsupported):verify_board_alignment(self.source,self.target)
    def test_bad_number(self):
        for v in [None,'1',float('nan'),float('inf'),True]:
            with self.subTest(v=v),self.assertRaises(Unsupported):finite(v)
    def test_rotation_and_height(self):
        c=Component('A',1,2,90,'F.Cu')
        t=model_transform(c,matrix(1,2.001,2.1,180),1.6)
        self.assertAlmostEqual(t['offset'][0],.001)
        self.assertAlmostEqual(t['offset'][1],0)
        self.assertAlmostEqual(t['offset'][2],.5)
        self.assertEqual(t['rotate'][2],-90)
    def test_roundtrip_world_transform(self):
        for a in [0,90,180,270,33]:
            c=Component('A',1,2,a,'F.Cu');m=matrix(1.001,2.002,2.1,a+20)
            t=model_transform(c,m,1.6);r=math.radians(a);x,y,z=t['offset']
            self.assertAlmostEqual(1+math.cos(r)*x-math.sin(r)*y,1.001)
            self.assertAlmostEqual(2+math.sin(r)*x+math.cos(r)*y,2.002)
            self.assertAlmostEqual(z+1.6,2.1)
            self.assertAlmostEqual(t['rotate'][2],-20)
    def test_tilt_scale_mirror_rejected(self):
        for i,j,v in [(0,0,2),(2,2,-1),(0,2,.1)]:
            m=matrix();m[i][j]=v
            with self.subTest(i=i,j=j),self.assertRaises(Unsupported):verify_planar_matrix(m)
    def test_bottom_rejected(self):
        with self.assertRaises(Unsupported):model_transform(Component('X',0,0,0,'B.Cu'),matrix(),1.6)
    def test_position_conflict(self):
        with self.assertRaises(Unsupported):model_transform(self.source[0],matrix(100,100),1.6)

class InsertionTests(unittest.TestCase):
    def setUp(self):
        self.text='(kicad_pcb\n (footprint "F(foo)" (layer "F.Cu") (at 1 2) (property "Reference" "A") (property "Value" "x\\\"(y)"))\n (segment (start 1 2) (end 3 4) (width 0.2) (layer "F.Cu") (net 1)))'
        self.binding={'A':{'path':'${KIPRJMOD}/models/part.step','offset':[0,0,.5],'rotate':[0,0,90],'scale':[1,1,1]}}
    def test_only_models_change(self):
        result=insert_models(self.text,self.binding)
        self.assertEqual(without_models_ast(result),without_models_ast(self.text))
        self.assertIn('${KIPRJMOD}/models/part.step',result)
    def test_missing_footprint(self):
        with self.assertRaises(Unsupported):insert_models(self.text,{'B':self.binding['A']})
    def test_existing_model_rejected(self):
        result=insert_models(self.text,self.binding)
        with self.assertRaises(Unsupported):insert_models(result,self.binding)
    def test_unbalanced(self):
        with self.assertRaises(Unsupported):list(child_spans(self.text[:-1]))
    def test_no_models_identical(self):
        self.assertEqual(insert_models(self.text,{}),self.text)

class AssemblyMatchingTests(unittest.TestCase):
    def setUp(self):
        self.c=Component('P1',10,20,90,'F.Cu','PACKAGE',{'attributes':{
            '3D Model':'model-uuid','3D Model Title':'MODEL','3D Model Transform':'100,50,0,90,0,0,100,0,0'}},'source-instance')
        self.item={'instance_name':'P1','product_name':'P1~PACKAGE~MODEL~opaque','matrix':matrix(10,22.54,2,180)}
        self.box=[9,22,1,11,23,3]
    def test_documented_offset_with_metadata_and_bounds(self):
        self.assertEqual(match_assembly_item(self.item,[self.c],set(),self.box)[0].key,'source-instance')
    def test_wrong_model_title(self):
        self.item['product_name']='P1~PACKAGE~OTHER~opaque'
        with self.assertRaises(Unsupported):match_assembly_item(self.item,[self.c],set(),self.box)
    def test_geometric_conflict(self):
        with self.assertRaises(Unsupported):match_assembly_item(self.item,[self.c],set(),[0,0,0,1,1,1])
    def test_model_rotation_conflict(self):
        self.item['matrix']=matrix(10,22.54,2,90)
        with self.assertRaises(Unsupported):match_assembly_item(self.item,[self.c],set(),self.box)
    def test_coordinate_fallback_with_metadata(self):
        self.c.raw['attributes']['3D Model Transform']='100,50,0,90,0,0,0,0,0'
        self.item.update(instance_name='anonymous',product_name='anonymous~PACKAGE~MODEL~opaque',matrix=matrix(10,20,2,180))
        self.assertEqual(match_assembly_item(self.item,[self.c],set(),[9,19,1,11,21,3])[0].key,'source-instance')
    def test_unknown_anonymous_geometry_rejected(self):
        self.item.update(instance_name='anonymous',product_name='unknown-object',matrix=matrix(10,20,2,180))
        with self.assertRaises(Unsupported):match_assembly_item(self.item,[self.c],set(),[9,19,1,11,21,3])
    def test_missing_or_unknown_transform(self):
        for raw in [None,'1,2,3','100,50,0,90,20,0,100,0,0','nan,50,0,90,0,0,100,0,0']:
            self.c.raw['attributes']['3D Model Transform']=raw
            with self.subTest(raw=raw),self.assertRaises(Unsupported):match_assembly_item(self.item,[self.c],set(),self.box)

if __name__=='__main__':unittest.main(verbosity=2)
