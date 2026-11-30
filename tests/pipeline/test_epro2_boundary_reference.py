from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as N
from unittest.mock import patch
from uuid import UUID
import json,os,unittest

from sexpdata import loads
from shapely import LineString,MultiLineString,Polygon,line_merge

from jlc2kicad_tool.kicad.kicad_document import S,nodes,one,read,set_value,value,write
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner
from jlc2kicad_tool.conversion.rules.epro2_boundary_geometry import prepare
from jlc2kicad_tool.conversion.rules.epro2_boundary_reference import apply_boundary_references,verify_references,original_source_view
from jlc2kicad_tool.conversion.rules.epro2_gui import render_graphical_rules
from jlc2kicad_tool.conversion.rules.epro2_map import PlannedRules
from jlc2kicad_tool.conversion.rules.epro2_outline_clearance import OUTLINE_GROUP
from jlc2kicad_tool.conversion.rules.epro2_rect_slots import fixed_edge_expression
from jlc2kicad_tool.conversion.rules.epro2_slots import EDITOR
from jlc2kicad_tool.source.epro2 import Epro2Error


def fixture():
    board=loads('''(kicad_pcb (version 20260206) (generator pcbnew) (general (thickness 1.6))
      (paper "A4") (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
      (via (at 11.4 5) (size .4) (drill .2) (layers "F.Cu" "B.Cu") (net "N")
        (uuid "00000000-0000-0000-0000-000000000099")))''')
    count=0;plan=PlannedRules();slot_ids=[];source=N(kind='SAFE',name='source',line=1)
    for group_name,points in ((OUTLINE_GROUP,[(10,0),(20,0),(20,20),(10,20),(10,0)]),
                             ('source rectangular slot',[(9,8),(11,8),(11,12),(9,12),(9,8)])):
        members=[]
        for index,(a,b) in enumerate(zip(points,points[1:]),1):
            count+=1;key=str(UUID(int=count));members.append(key)
            shape=loads(f'(gr_line (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (stroke (width .05) (type default)) (layer "Edge.Cuts") (uuid "{key}"))')
            board.append(shape)
            if group_name!=OUTLINE_GROUP:
                edge_name=f'slot boundary {index}';edge_key=str(UUID(int=100+count))
                board.append([S('group'),edge_name,[S('uuid'),edge_key],[S('members'),key]])
                members[-1]=edge_key;slot_ids.append(key)
                rule=plan.emit(source,'path',[],f'slot boundary guard {index}','assertion',
                    {'expression':fixed_edge_expression(shape)},f"A.memberOfGroup('{edge_name}')")
                rule.update(status='TARGET_MAPPING_GUARD',rect_slot_geometry_guard={'source_id':'source-slot','edge':index})
        board.append([S('group'),group_name,[S('uuid'),str(UUID(int=200+count))],[S('members'),*members]])
        condition=f"((A.Type == 'Graphic' && A.Layer == 'Edge.Cuts' && A.memberOfGroup('{group_name}') && B.Type == 'Via') || (B.Type == 'Graphic' && B.Layer == 'Edge.Cuts' && B.memberOfGroup('{group_name}') && A.Type == 'Via'))"
        for kind,bound in (('edge_clearance','1.3' if group_name==OUTLINE_GROUP else '0.1'),
                           ('physical_hole_clearance','1.375' if group_name==OUTLINE_GROUP else '0.075')):
            row=plan.emit(source,'SAFE',4,group_name+' '+kind,kind,{'min':bound},condition)
            row['pad_edge_mapping' if group_name==OUTLINE_GROUP else 'rect_slot_mapping']={'verified':True}
    report={'slots':[{'source_id':'source-slot','group':'source rectangular slot','edge_ids':slot_ids,
                     'source_bounds_mm':[9,8,11,12]}]}
    return board,plan,report


def graphical(plan):
    return render_graphical_rules(plan.rules,dict(rules=[],selectors=[],pours=[],board_constraints=[],row_types=[]))[0]


class BoundaryReferenceTest(unittest.TestCase):
    def test_unrelated_footprint_local_group_names_may_repeat(self):
        board,plan,slots=fixture()
        for number in (800,810):
            board.append(loads(f'''(footprint "local" (layer "F.Cu") (uuid "{UUID(int=number)}")
                (group "library local" (uuid "{UUID(int=number+1)}") (members "{UUID(int=number+2)}"))
                (pad "1" smd rect (at 2 3) (size 1 1) (layers "F.Cu") (uuid "{UUID(int=number+2)}")))'''))
        self.assertIsNotNone(prepare(board,slots['slots']))

    def test_non_crossing_slot_is_unchanged(self):
        for dx in (-3,4):
            board,plan,slots=fixture()
            for shape in nodes(board,'gr_line')[4:]:
                for field in ('start','end'):one(shape,field)[1]+=dx
            slots['slots'][0]['source_bounds_mm']=[9+dx,8,11+dx,12]
            before=deepcopy(board)
            self.assertIsNone(prepare(board,slots['slots']));self.assertEqual(board,before)

    def test_material_difference_and_source_identity(self):
        board,plan,slots=fixture();before=deepcopy(board);candidate,details=prepare(board,slots['slots'])
        self.assertEqual(before,board)
        physical={key for ids in details['source_to_physical'].values() for key in ids}
        lines=[LineString([one(n,'start')[1:3],one(n,'end')[1:3]]) for n in nodes(candidate,'gr_line') if value(n,'uuid') in physical]
        actual=Polygon(line_merge(MultiLineString(lines)))
        expected=Polygon([(10,0),(20,0),(20,20),(10,20)]).difference(Polygon([(9,8),(11,8),(11,12),(9,12)]))
        self.assertEqual(actual.symmetric_difference(expected).area,0)
        self.assertEqual(nodes(candidate,'via'),nodes(board,'via'))
        self.assertEqual(set(details['source_shapes']),set(details['source_to_physical']))

    def test_rejected_inputs_are_transactional(self):
        for mode in ('editor','blind','micro','span','missing','duplicate','group','bounds','diagonal','two_main_edges',
                     'second_slot','unknown_condition','unknown_constraint','external_parent','curved_crossing'):
            with self.subTest(mode=mode):
                board,plan,slots=fixture();editor=EDITOR
                if mode=='editor':editor='unknown'
                if mode in ('blind','micro'):nodes(board,'via')[0].insert(1,S(mode))
                if mode=='span':one(nodes(board,'via')[0],'layers')[1]='In1.Cu'
                if mode=='missing':board.remove(nodes(board,'gr_line')[0])
                if mode=='duplicate':board.append(deepcopy(nodes(board,'gr_line')[0]))
                if mode=='group':one(nodes(board,'group')[-1],'members').pop()
                if mode=='bounds':slots['slots'][0]['source_bounds_mm'][0]+=1
                if mode=='diagonal':one(nodes(board,'gr_line')[-1],'end')[1]+=.01
                if mode=='two_main_edges':
                    for n in nodes(board,'gr_line')[4:]:
                        for field in ('start','end'):one(n,field)[2]-=10
                    slots['slots'][0]['source_bounds_mm']=[9,-2,11,2]
                if mode=='second_slot':slots['slots'].append(deepcopy(slots['slots'][0]))
                if mode=='unknown_condition':
                    for r in plan.rules:
                        if r['constraint']=='edge_clearance':r['condition']="A.Position_X > 0mm"
                if mode=='unknown_constraint':
                    for r in plan.rules:
                        if r['constraint']=='edge_clearance':r['constraint']='physical_clearance'
                if mode=='external_parent':
                    key=value(next(g for g in nodes(board,'group') if g[1]==OUTLINE_GROUP),'uuid')
                    board.append([S('group'),'external',[S('uuid'),str(UUID(int=900))],[S('members'),key]])
                if mode=='curved_crossing':
                    shape=nodes(board,'gr_line')[3];shape[0]=S('gr_arc');shape.append([S('mid'),9.5,10])
                before=deepcopy(board);rules=deepcopy(plan)
                with patch('jlc2kicad_tool.conversion.rules.epro2_boundary_reference.capture',side_effect=AssertionError('unexpected native call')):
                    report=apply_boundary_references(plan,board,slots,editor,'missing-cli','unused')
                self.assertFalse(report['applied']);self.assertTrue(report['blocked'],mode)
                self.assertEqual(board,before);self.assertEqual(plan,rules)

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'original KiCad is opt-in')
    def test_native_untouched_arc_and_curvature_guard(self):
        board,plan,slots=fixture();main=nodes(board,'gr_line')[:4]
        one(main[0],'end')[1]=19;one(main[1],'start')[2]=1
        key=str(UUID(int=777))
        board.append(loads(f'(gr_arc (start 19 0) (mid 19.707107 .292893) (end 20 1) (stroke (width .05) (type default)) (layer "Edge.Cuts") (uuid "{key}"))'))
        one(next(g for g in nodes(board,'group') if g[1]==OUTLINE_GROUP),'members').append(key)
        with TemporaryDirectory() as tmp:
            root=Path(tmp);cli=Path(os.environ['JLC_TEST_ORIGINAL_KICAD'])
            report=apply_boundary_references(plan,board,slots,EDITOR,cli,root)
            self.assertTrue(report['applied'],report)
            for edit in (False,True):
                candidate=deepcopy(board)
                if edit:one(next(s for s in nodes(candidate,'gr_arc') if value(s,'uuid')==key),'mid')[1]+=.001
                folder=root/str(edit);folder.mkdir();write(folder/'project.kicad_pcb',candidate)
                (folder/'project.kicad_pro').write_text('{}',encoding='utf8')
                (folder/'project.kicad_dru').write_text(graphical(plan),encoding='utf8')
                runner=KiCadRunner(cli,folder/'checks');runner.analyse_saved(folder,'check',parity=False,rpt=False)
                for step in ('refill-save','reopened'):
                    raw=json.loads((runner.reports/f'check-{step}.json').read_bytes())
                    self.assertEqual(any(r['type']=='assertion_failure' for r in raw['violations']),edit)
                if edit:
                    with self.assertRaises(Epro2Error):verify_references(read(folder/'project.kicad_pcb'),report)
                else:verify_references(read(folder/'project.kicad_pcb'),report)

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'original KiCad is opt-in')
    def test_native_values_edits_and_strict_readback(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);board,plan,slots=fixture();original_rules=deepcopy(plan.rules)
            cli=Path(os.environ['JLC_TEST_ORIGINAL_KICAD'])
            report=apply_boundary_references(plan,board,slots,EDITOR,cli,root)
            self.assertTrue(report['applied'],report)
            self.assertEqual([r['bounds'] for r in original_rules if r['constraint']!='assertion'],
                             [r['bounds'] for r in plan.rules if r['constraint']!='assertion'])
            self.assertEqual(len(report['guard_rules']),2)
            restored=original_source_view(board,report)
            self.assertEqual(len(nodes(restored,'gr_line')),8)
            for mode in ('source','edit_hole','edit_copper','move_reference'):
                candidate=deepcopy(board);rules=deepcopy(plan)
                if mode in ('edit_hole','edit_copper'):
                    kind='physical_hole_clearance' if mode=='edit_hole' else 'edge_clearance'
                    for r in rules.rules:
                        if r['constraint']==kind and r.get('pad_edge_mapping'):r['bounds']['min']='0.05'
                if mode=='move_reference':
                    key=next(iter(report['source_to_drill'].values()))
                    one(next(n for n in nodes(candidate,'gr_line') if value(n,'uuid')==key),'start')[1]+=.001
                folder=root/mode;folder.mkdir();write(folder/'project.kicad_pcb',candidate)
                (folder/'project.kicad_pro').write_text('{}',encoding='utf8')
                (folder/'project.kicad_dru').write_text(graphical(rules),encoding='utf8')
                runner=KiCadRunner(cli,folder/'checks');runner.analyse_saved(folder,'check',parity=False,rpt=False)
                for step in ('refill-save','reopened'):
                    raw=json.loads((runner.reports/f'check-{step}.json').read_bytes())
                    kinds={r['type'] for r in raw['violations']}
                    self.assertFalse(kinds&{'invalid_outline','rule_invalid'},(mode,step,kinds))
                    self.assertEqual('assertion_failure' in kinds,mode=='move_reference',(mode,step,kinds))
                    self.assertEqual('hole_clearance' in kinds,mode!='edit_hole',(mode,step,kinds))
                    self.assertEqual('copper_edge_clearance' in kinds,mode!='edit_copper',(mode,step,kinds))
                if mode=='move_reference':
                    with self.assertRaises(Epro2Error):verify_references(read(folder/'project.kicad_pcb'),report)
                else:verify_references(read(folder/'project.kicad_pcb'),report)
            for mode in ('delete','duplicate','unlink','new_parent','new_edge'):
                candidate=deepcopy(board);key=next(iter(report['source_to_drill'].values()))
                shape=next(n for n in nodes(candidate,'gr_line') if value(n,'uuid')==key)
                if mode=='delete':candidate.remove(shape)
                if mode=='duplicate':candidate.append(deepcopy(shape))
                if mode=='unlink':
                    group=next(g for g in nodes(candidate,'group') if key in one(g,'members')[1:]);one(group,'members').pop()
                if mode=='new_parent':candidate.append([S('group'),'extra',[S('uuid'),str(UUID(int=999))],[S('members'),key]])
                if mode=='new_edge':
                    shape=deepcopy(shape);set_value(shape,'uuid',str(UUID(int=999)));set_value(shape,'layer','Edge.Cuts');candidate.append(shape)
                with self.assertRaises(Epro2Error,msg=mode):verify_references(candidate,report)


if __name__=='__main__':unittest.main()
