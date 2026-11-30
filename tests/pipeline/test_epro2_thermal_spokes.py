from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import os
import unittest

from sexpdata import loads
from jlc2kicad_tool.kicad.kicad_document import S, nodes, one, read, value, write
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner
from jlc2kicad_tool.conversion.rules.epro2_emit import constraint_clause, render_rules
from jlc2kicad_tool.conversion.rules.epro2_gui import render_graphical_rules
from jlc2kicad_tool.conversion.rules.epro2_map import PlannedRules
from jlc2kicad_tool.conversion.rules.epro2_thermal_spokes import EDITOR, apply_thermal_spoke_floor, valid_spoke_floor
from jlc2kicad_tool.source.epro2 import Epro2Error
from jlc2kicad_tool.source.epro2_design import expr, uid


def fixture():
    condition = ("A.Type == 'Pad' && A.memberOfGroup('source thermal control') "
                 "&& B.Type == 'Zone' && B.Name == 'synthetic-zone-0' && A.NetName == B.NetName")
    common = dict(type='COPPER', source_rule='source', source_line=1, condition=condition,
                  layer='F.Cu', status='MAPPED', source_scope='synthetic-zone-0')
    rows = [dict(common, name=kind, field='sglPad.content[layerId=1].'+field,
                 source_value=source, constraint=kind, bounds=bounds) for kind, field, source, bounds in
            (('zone_connection', 'connType', 'DIVERGENCE', {'style':'thermal_reliefs'}),
             ('thermal_spoke_width', 'spoWidth', 10, {'min':'0.254000'}),
             ('thermal_relief_gap', 'spoSpac', 10, {'min':'0.254000'}))]
    return PlannedRules(rules=rows, coverage=list(rows))


def report():
    return dict(rules=[], selectors=[], pours=[], board_constraints=[], row_types=[])


class ThermalSpokesTest(unittest.TestCase):
    def test_editable_thermal_rule_preserves_order_bounds_and_source_aliases(self):
        from jlc2kicad_tool.conversion.rules.native_layout.rule_blocks import parse

        plan = fixture()
        apply_thermal_spoke_floor(plan, EDITOR)
        text, index = render_graphical_rules(plan.rules, report())
        _, blocks = parse(text)
        self.assertEqual([b.kinds for b in blocks], [
            ("zone_connection", "thermal_spoke_width", "thermal_relief_gap"), ("min_resolved_spokes",)])
        self.assertEqual([index["rule_names"][r["name"]] for r in plan.rules],
                         [blocks[0].name] * 3 + [blocks[1].name])
        for row in plan.rules:
            block = next(b for b in blocks if b.name == index["rule_names"][row["name"]])
            self.assertEqual(block.string("condition"), row["condition"])
            self.assertEqual(block.string("layer"), row["layer"])
            self.assertIn(constraint_clause(row), block.text)

    def test_thermal_group_stops_at_scope_source_priority_or_unknown_fields(self):
        from jlc2kicad_tool.conversion.rules.epro2_gui import _groups

        mutations = ({"condition": "A.Type == 'Pad'"}, {"layer": "B.Cu"},
                     {"source_line": 2}, {"source_rule": "other"}, {"source_scope": "another zone"},
                     {"field": "mulPad.content[layerId=1].spoWidth"}, {"field": "custom"},
                     {"status": "MAPPED_SEMANTICS_INFERRED"})
        for change in mutations:
            with self.subTest(change=change):
                rows = fixture().rules
                rows[1].update(change)
                self.assertEqual(list(_groups(rows)), [[row] for row in rows])
        for variant in ("direct", "interleaved", "missing", "unknown_branch"):
            with self.subTest(variant=variant):
                rows = fixture().rules
                if variant == "direct":
                    rows[0]["bounds"] = {"style": "solid"}
                elif variant == "interleaved":
                    rows.insert(1, dict(rows[2], name="overriding rule", bounds={"min": "0.5"}))
                elif variant == "unknown_branch":
                    for r in rows:
                        r["field"] = r["field"].replace("sglPad", "unknownPad")
                else:
                    rows.pop()
                self.assertEqual(list(_groups(rows)), [[row] for row in rows])

    def test_preserves_original_rules_scope_and_source_value(self):
        plan=fixture();original=deepcopy(plan.rules)
        result=apply_thermal_spoke_floor(plan,EDITOR)
        self.assertEqual(plan.rules[:3],original)
        self.assertFalse(result['blocked']);self.assertEqual(len(result['written']),1)
        row=plan.rules[-1]
        self.assertTrue(valid_spoke_floor(row))
        self.assertEqual(row['condition'],original[0]['condition'])
        self.assertEqual(row['source_value'],'DIVERGENCE')
        self.assertFalse(row['source_thermal_spoke_floor']['source_has_numeric_count_field'])
        self.assertEqual(row['layer'],original[0]['layer'])
        self.assertIn('(constraint min_resolved_spokes 1)',render_rules(plan))
        text,meta=render_graphical_rules(plan.rules,report())
        self.assertIn('(constraint min_resolved_spokes 1)',text)
        self.assertEqual(len(meta['rule_names']),4)

    def test_unknown_ambiguous_or_incomplete_input_does_not_change_plan(self):
        for variant in ('version','mode','status','field','condition','width-missing','width-duplicate',
                        'gap-scope','gap-status','gap-zero','gap-nan','existing-count'):
            with self.subTest(variant=variant):
                plan=fixture();version=EDITOR
                if variant=='version':version='unknown'
                if variant=='mode':plan.rules[0]['source_value']='unknown'
                if variant=='status':plan.rules[0]['status']='MAPPED_SEMANTICS_INFERRED'
                if variant=='field':plan.rules[0]['field']='unknown.connType'
                if variant=='condition':plan.rules[0]['condition']=''
                if variant=='width-missing':plan.rules.pop(1)
                if variant=='width-duplicate':plan.rules.append(deepcopy(plan.rules[1]))
                if variant=='gap-scope':plan.rules[2]['layer']='B.Cu'
                if variant=='gap-status':plan.rules[2]['status']='MAPPED_SEMANTICS_INFERRED'
                if variant=='gap-zero':plan.rules[2]['bounds']['min']='0'
                if variant=='gap-nan':plan.rules[2]['bounds']['min']='NaN'
                if variant=='existing-count':plan.rules.append(dict(plan.rules[0],constraint='min_resolved_spokes',bounds={'count':2}))
                original=deepcopy(plan.rules)
                result=apply_thermal_spoke_floor(plan,version)
                self.assertEqual(plan.rules,original);self.assertTrue(result['blocked'])
                self.assertFalse(result['written'])

    def test_direct_and_unverified_plane_connections_are_not_reclassified(self):
        for variant in ('direct','plane'):
            plan=fixture()
            if variant=='direct':plan.rules[0]['bounds']['style']='solid'
            else:plan.rules[0]['type']='PLANE'
            original=deepcopy(plan.rules)
            result=apply_thermal_spoke_floor(plan,EDITOR)
            self.assertEqual(plan.rules,original);self.assertFalse(result['written'])

    def test_integer_serialization_and_gui_admission_are_strict(self):
        plan=fixture();apply_thermal_spoke_floor(plan,EDITOR);row=plan.rules[-1]
        for bounds in ({'count':True},{'count':'1'},{'count':1.5},{'count':-1},{'count':5},
                       {'min':1},{'count':1,'min':1}):
            with self.subTest(bounds=bounds),self.assertRaises(Epro2Error):
                constraint_clause(dict(row,bounds=bounds))
        for mode in ('evidence','condition','type','status','count'):
            candidate=deepcopy(row)
            if mode=='evidence':del candidate['source_thermal_spoke_floor']
            if mode=='condition':candidate['condition']=''
            if mode=='type':candidate['type']='PLANE'
            if mode=='status':candidate['status']='MAPPED_SEMANTICS_INFERRED'
            if mode=='count':candidate['bounds']={'count':2}
            with self.subTest(mode=mode),self.assertRaises(Epro2Error):
                render_graphical_rules([candidate],report())

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'stock KiCad is opt-in')
    def test_native_generated_rule_edit_and_disconnect_survive_reopen(self):
        base=loads('''(kicad_pcb (version 20260206) (generator pcbnew) (general (thickness 1.6))
          (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
          (gr_rect (start 0 0) (end 100 100) (stroke (width 0.05) (type default))
          (fill none) (layer "Edge.Cuts")))''')
        identities={}
        for index,x in enumerate((20,60)):
            net=f'N{index}';key=uid('spoke-test',index,'thermal');zone=uid('spoke-test',index,'zone')
            fp=expr('footprint','test',expr('layer','F.Cu'),expr('at',0,0),expr('uuid',uid('spoke-test',index,'fp')))
            fp.append(expr('pad','1',S('smd'),S('circle'),expr('at',x,20),expr('size',.6,.6),
                           expr('layers','F.Cu'),expr('net',net),expr('zone_connect',1),expr('thermal_bridge_angle',90),expr('uuid',key)))
            fp.append(expr('pad','2',S('smd'),S('circle'),expr('at',x+10,20),expr('size',.6,.6),
                           expr('layers','F.Cu'),expr('net',net),expr('zone_connect',2),expr('uuid',uid('spoke-test',index,'anchor'))))
            if index==0:fp.append(expr('group','source thermal control',expr('uuid',uid('spoke-test','group')),expr('members',key)))
            base.append(fp)
            base.append(expr('zone',expr('uuid',zone),expr('layer','F.Cu'),expr('net',net),expr('name',f'synthetic-zone-{index}'),
                expr('hatch',S('edge'),.5),expr('connect_pads',expr('clearance',.254)),expr('min_thickness',.1),
                expr('fill',expr('thermal_gap',.254),expr('thermal_bridge_width',.254),expr('island_removal_mode',0)),
                expr('polygon',expr('pts',*[expr('xy',*p) for p in ((x,19.8),(x+15,19.8),(x+15,20.2),(x,20.2))]))))
            identities[index]=(key,zone)
        plan=fixture();apply_thermal_spoke_floor(plan,EDITOR)
        rule_text,_=render_graphical_rules(plan.rules,report())
        with TemporaryDirectory() as temp:
            for label,edit,disconnect,expected in (('generated',False,False,(0,1)),
                    ('edited',True,False,(1,1)),('disconnected',False,True,(0,1))):
                folder=Path(temp)/label;folder.mkdir();board=deepcopy(base)
                if disconnect:
                    z=next(z for z in nodes(board,'zone') if value(z,'uuid')==identities[0][1])
                    for p in one(one(z,'polygon'),'pts')[1:]:
                        if p[1]==20:p[1]=22
                board_path = folder / 'project.kicad_pcb'
                write(board_path, board)
                original = board_path.read_bytes()
                (folder/'project.kicad_pro').write_text(json.dumps({'board':{'design_settings':{'rules':{'min_resolved_spokes':2}}}}))
                text=rule_text.replace('(constraint min_resolved_spokes 1)','(constraint min_resolved_spokes 2)') if edit else rule_text
                (folder/'project.kicad_dru').write_text(text,encoding='utf8')
                runner=KiCadRunner(Path(os.environ['JLC_TEST_ORIGINAL_KICAD']),folder/'verification')
                runner.analyse_saved(folder,'drc',parity=False,rpt=False)
                def filled_copper():
                    return {value(zone, 'uuid'): nodes(zone, 'filled_polygon') for zone in nodes(read(board_path), 'zone')}
                dual_copper = filled_copper()
                self.assertTrue(any(dual_copper.values()))
                board_path.write_bytes(original)
                preparation = runner.prepare_readback_board(folder)
                self.assertEqual(preparation["preparation"], "native_refill_save")
                self.assertEqual(filled_copper(), dual_copper)
                runner.drc(folder, 'drc-refill-only-reopened', parity=False)
                for stage in ('refill-save','reopened','refill-only-reopened'):
                    raw=json.loads((runner.reports/f'drc-{stage}.json').read_bytes())
                    actual=tuple(sum(v['type']=='starved_thermal' and any(i['uuid']==identities[k][0] for i in v['items']) for v in raw['violations']) for k in (0,1))
                    self.assertEqual(actual,expected,(label,stage,raw))
                    disconnected=any(any(i['uuid']==identities[0][0] for i in v['items']) for v in raw['unconnected_items'])
                    self.assertEqual(disconnected,disconnect,(label,stage,raw['unconnected_items']))

                if label == 'generated':
                    for kind, new_min in (('thermal_spoke_width', '0.36'), ('thermal_relief_gap', '0.5')):
                        with self.subTest(edited_constraint=kind):
                            old_clause = f'(constraint {kind} (min 0.254000mm))'
                            self.assertEqual(rule_text.count(old_clause), 1)
                            changed = rule_text.replace(old_clause, f'(constraint {kind} (min {new_min}mm))')
                            (folder/'project.kicad_dru').write_text(changed, encoding='utf8')
                            board_path.write_bytes(original)
                            runner.prepare_readback_board(folder)
                            edited_copper = filled_copper()
                            self.assertNotEqual(edited_copper[identities[0][1]], dual_copper[identities[0][1]])
                            self.assertEqual(edited_copper[identities[1][1]], dual_copper[identities[1][1]])
