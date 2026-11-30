from copy import deepcopy
import unittest
from jlc2kicad_tool.kicad.kicad_document import S, nodes, one, value
from jlc2kicad_tool.native.epro_zone_identity import match_source_zones, plan_priorities, apply_priorities

# Unmodified DAC PCB record; used as evidence, never as a production selector.
DAC_FILL = ['FILL', 'e1812', 0, 'VCC', 1, 0.2, 0, [[1750.3053, 373.3609, 'L', 1882.3564, 373.3609, 'ARC', 90, 1935.7919, 426.7964, 'L', 1935.7919, 1802.3554, 'ARC', 90, 1914.7415, 1823.4057, 'L', 1769.5482, 1823.4057, 'ARC', 90, 1731.7655, 1785.6231, 'L', 1731.7655, 397.3799, 'ARC', 75.3279, 1750.3053, 373.3609]], 0]


class ZoneIdentityTests(unittest.TestCase):
    def fixture(self):
        from jlc2kicad_tool.conversion.repair.epro_regions import endpoints
        rows=[];board=[S('kicad_pcb')]
        for i in range(3):
            rows.extend([['COMPONENT',str(i),'',1,i*100,0,0],
                         ['ATTR','a'+str(i),0,str(i),0,0,0,'Designator','R'+str(i)]])
            board.append([S('footprint'),'fp',[S('uuid'),'f'+str(i)],
                          [S('at'),100+i*2.54,130],[S('property'),'Reference','R'+str(i)]])
        pts=[[S('xy'),round((x*.0254+100)*2000)/2000,round((-y*.0254+130)*2000)/2000]
             for x,y in endpoints(DAC_FILL[7][0])]
        zone=[S('zone'),[S('uuid'),'z'],[S('net'),'VCC'],[S('layer'),'F.Cu'],[S('priority'),500],
              [S('polygon'),[S('pts'),[S('xy'),140,80],[S('xy'),150,80],[S('xy'),150,125],[S('xy'),140,125]]],
              [S('filled_polygon'),[S('layer'),'F.Cu'],[S('pts'),*pts]]]
        board.append(zone);rows.append(deepcopy(DAC_FILL))
        return rows,board

    def test_real_fill_vertices_map_unique_and_only_priority_changes(self):
        rows,board=self.fixture();old=deepcopy(board)
        matches=match_source_zones(rows,board)
        self.assertEqual(matches['status'],'success')
        self.assertEqual(matches['matched'][0]['source_id'],'e1812')
        plan=plan_priorities(rows,board,matches)
        apply_priorities(board,plan)
        self.assertEqual(value(nodes(board,'zone')[0],'priority'),501)
        one(nodes(old,'zone')[0],'priority')[1]=501
        self.assertEqual(board,old)

    def test_ambiguous_imported_zone_is_rejected(self):
        rows,board=self.fixture();board.append(deepcopy(nodes(board,'zone')[0]))
        one(board[-1],'uuid')[1]='other'
        self.assertEqual(match_source_zones(rows,board)['status'],'error')

    def test_unknown_path_has_diagnostic_and_no_mutation(self):
        rows,board=self.fixture();rows[-1][7]=[['UNKNOWN',1,2,3]]
        old=deepcopy(board);report=match_source_zones(rows,board)
        self.assertEqual(report['status'],'error');self.assertTrue(report['diagnostics'])
        self.assertEqual(board,old)

    def test_unknown_net_or_shift_not_guessed(self):
        for mode in ('net','position'):
            rows,board=self.fixture()
            if mode=='net':one(nodes(board,'zone')[0],'net')[1]='OTHER'
            else:one(nodes(board,'footprint')[0],'at')[1]+=1
            self.assertEqual(match_source_zones(rows,board)['status'],'error')

    def test_mask_fill_keeps_priority(self):
        rows,board=self.fixture();rows[-1][4]=5;rows[-1][3]=''
        z=nodes(board,'zone')[0];one(z,'layer')[1]='F.Mask';one(z,'net')[1]=''
        plan=plan_priorities(rows,board,match_source_zones(rows,board))
        self.assertEqual(plan['status'],'success');self.assertFalse(plan['actions'])

    def test_stale_priority_plan_is_rejected(self):
        rows,board=self.fixture();plan=plan_priorities(rows,board,match_source_zones(rows,board))
        one(nodes(board,'zone')[0],'priority')[1]=123
        with self.assertRaises(ValueError):apply_priorities(board,plan)

    def test_stale_geometry_or_identity_rejected_before_any_mutation(self):
        for mode in ('geometry','identity'):
            rows,board=self.fixture();plan=plan_priorities(rows,board,match_source_zones(rows,board))
            z=nodes(board,'zone')[0]
            if mode=='identity':one(z,'uuid')[1]='replacement'
            else:one(one(z,'polygon'),'pts')[1][1]+=1
            old=deepcopy(board)
            with self.assertRaises(ValueError):apply_priorities(board,plan)
            self.assertEqual(board,old)

    def test_pour_priorities_preserved_and_overlapping_ties_rejected(self):
        rows,board=self.fixture();z=nodes(board,'zone')[0];other=deepcopy(z)
        one(other,'uuid')[1]='pour2';board.append(other)
        matches={'status':'success','matched':[
            {'source_kind':'POUR','source_id':'p1','source_index':0,'target_index':0,'layer':'F.Cu','native_priority':499},
            {'source_kind':'POUR','source_id':'p2','source_index':1,'target_index':1,'layer':'F.Cu','native_priority':498}]}
        old=deepcopy(board)
        p=plan_priorities(rows,board,matches)
        self.assertEqual(p['status'],'success');self.assertFalse(p['actions']);self.assertEqual(board,old)
        matches['matched'][1]['native_priority']=499
        p=plan_priorities(rows,board,matches)
        self.assertEqual(p['status'],'error');self.assertFalse(p['actions'])


if __name__=='__main__':unittest.main()
