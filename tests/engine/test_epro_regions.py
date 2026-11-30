from copy import deepcopy
import unittest
from jlc2kicad_tool.kicad.kicad_document import S, one, nodes, value
from jlc2kicad_tool.conversion.repair.epro_regions import plan_regions, apply_regions, endpoints
from jlc2kicad_tool.kicad.physical_geometry import physical_snapshot, compare_physical


class RegionTests(unittest.TestCase):
    def setUp(self):
        self.rows=[];self.board=[S('kicad_pcb')]
        for i in range(3):
            self.rows += [['COMPONENT',str(i),'',1,i*100,0,0],
                          ['ATTR','a'+str(i),0,str(i),0,0,0,'Designator','R'+str(i)]]
            self.board.append([S('footprint'),'fp',[S('uuid'),'f'+str(i)],
                               [S('at'),100+i*2.54,130],[S('property'),'Reference','R'+str(i)]])
        self.rows.append(['REGION','r',0,2,.2,[7],[['R',0,0,100,100,0,0]],0])
        self.zone=[S('zone'),[S('uuid'),'z'],[S('layer'),'B.Cu'],
                   [S('keepout'),*[[S(k),S('not_allowed')] for k in ('tracks','pads','vias','copperpour')],
                    [S('footprints'),S('allowed')]],
                   [S('polygon'),[S('pts'),*[ [S('xy'),*p] for p in [(100,130),(102.54,130),(102.54,132.54),(100,132.54)]]]]]
        self.board.append(self.zone)

    def test_only_restrictions_change_with_source_evidence(self):
        plan=plan_regions(self.rows,self.board)
        self.assertEqual(len(plan['actions']),1)
        before=physical_snapshot(self.board);apply_regions(self.board,plan['actions'])
        after=physical_snapshot(self.board)
        self.assertEqual(str(value(one(self.zone,'keepout'),'tracks')),'allowed')
        self.assertEqual(str(value(one(self.zone,'keepout'),'copperpour')),'not_allowed')
        before['z']['keepout']=after['z']['keepout']
        self.assertEqual(compare_physical(before,after)['status'],'success')

    def test_unknown_flags_and_multilayer_are_skipped(self):
        for flags,layer in [([99],2),([7,5],2),([7],12)]:
            self.rows[-1][3]=layer;self.rows[-1][5]=flags
            self.assertFalse(plan_regions(self.rows,self.board)['actions'])

    def test_duplicate_region_target_is_ambiguous(self):
        self.board.append(deepcopy(self.zone))
        self.assertFalse(plan_regions(self.rows,self.board)['actions'])

    def test_coordinate_disagreement_rejects_registration(self):
        one(nodes(self.board,'footprint')[0],'at')[1]+=1
        self.assertFalse(plan_regions(self.rows,self.board)['actions'])

    def test_unknown_path_and_rounded_rectangle_rejected(self):
        for path in [[0,0,'C',1,2,3,4],['R',0,0,1,1,0,1]]:
            with self.assertRaises(ValueError): endpoints(path)

    def test_stale_proposal_rejected(self):
        p=plan_regions(self.rows,self.board)
        one(one(self.zone,'keepout'),'tracks')[1]=S('allowed')
        with self.assertRaises(ValueError):apply_regions(self.board,p['actions'])


if __name__=='__main__':unittest.main()
