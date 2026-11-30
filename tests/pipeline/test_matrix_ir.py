from copy import deepcopy
from types import SimpleNamespace as N
from itertools import product
import unittest
from jlc2kicad_tool.conversion.rules.epro2_map import PlannedRules, _matrix
from jlc2kicad_tool.conversion.rules.matrix_ir import compile_matrices, guard
from jlc2kicad_tool.conversion.rules.condition_ast import parse, equivalent
from jlc2kicad_tool.conversion.rules.epro2_footprint_vias import adapt_condition


def fixture():
    plan = PlannedRules()
    rule = N(kind='SAFE', name='matrix', line=1)
    table = N(layerId=1, content=[[8 for _ in range(i+1)] for i in range(13)])
    _matrix(plan, rule, table, None, relation='objects', pours=(), all_pours=())
    return plan


class MatrixIRTest(unittest.TestCase):
    def test_universal_equivalence_with_overlapping_roles_and_dynamic_guards(self):
        plan = fixture()
        for r in plan.rules:
            guard(r, "!A.intersectsArea('competing') && !B.intersectsArea('competing')")
            guard(r, "A.intersectsArea('scope') || B.intersectsArea('scope')")
        original = deepcopy(plan.rules)
        report = compile_matrices(plan)
        self.assertGreater(report['removed_rules'], 25)
        for compiled in (r for r in plan.rules if r.get('compiled_matrix')):
            peers = [r for r in original if r['name'] in compiled['gui_members']]
            old = ' || '.join('('+r['condition']+')' for r in peers)
            self.assertTrue(equivalent(parse(old), parse(compiled['condition'])))
            self.assertTrue(equivalent(parse(adapt_condition(old)), parse(adapt_condition(compiled['condition']))))
            self.assertEqual(compiled['condition'].count("A.intersectsArea('scope')"), 1)
        self.assertEqual(len(plan.coverage), len(fixture().coverage))
        self.assertEqual({r['name'] for r in original},
                         {n for r in plan.rules for n in r.get('gui_members', [r['name']])})

    def test_different_value_scope_layer_status_and_opaque_rows_are_barriers(self):
        for changed in ('bounds', 'source_scope', 'layer', 'status', 'condition', 'missing_ir', 'cell'):
            plan = fixture()
            rows = [r for r in plan.rules if r['constraint'] == 'clearance'][:3]
            plan.rules = deepcopy(rows)
            middle = plan.rules[1]
            if changed == 'bounds': middle['bounds']['min'] = '0.1'
            elif changed == 'missing_ir': middle.pop('matrix_ir')
            elif changed == 'cell': middle['cell'] = [99, 99]
            else: middle[changed] = 'different'
            before = deepcopy(plan.rules)
            self.assertEqual(compile_matrices(plan)['removed_rules'], 0, changed)
            self.assertEqual(plan.rules, before)

    def test_equal_minimum_with_different_optimum_is_not_equal_value(self):
        plan=fixture();plan.rules=plan.rules[:2]
        plan.rules[0]['bounds']['opt']='0.3'
        self.assertEqual(compile_matrices(plan)['removed_rules'],0)

    def test_guard_copy_does_not_change_another_priority_interval(self):
        original=fixture().rules[0];copy=dict(original)
        guard(copy,"A.intersectsArea('new')")
        self.assertNotEqual(copy['matrix_ir'],original['matrix_ir'])
        self.assertEqual(original['matrix_ir']['expected_condition'],original['condition'])

    def test_existing_geometry_rewrite_is_retained_after_another_guard(self):
        plan=fixture();plan.rules=plan.rules[:2]
        row=plan.rules[0];row['condition']+=' && A.Width > 1mm'
        guard(row,"A.intersectsArea('new')")
        self.assertEqual(compile_matrices(plan)['removed_rules'],0)

    def test_unknown_matrix_cells_keep_blocked_diagnostics(self):
        plan=fixture();before=[deepcopy(r) for r in plan.coverage if r['status']=='BLOCKED']
        compile_matrices(plan)
        self.assertEqual(before,[r for r in plan.coverage if r['status']=='BLOCKED'])

    def test_zone_unions_precede_pair_factoring_without_losing_source_aliases(self):
        plan=PlannedRules();rule=N(kind='SAFE',name='zone table',line=2)
        table=N(layerId=1,content=[[8]*(i+1) for i in range(13)])
        for zone in ('first','second','third'):
            plan.pours.append({'target_name':zone})
            _matrix(plan,rule,table,'F.Cu',relation='pour',pours=(zone,),
                    all_pours=tuple(sorted(('first','second','third','EPRO2 default SAFE (unassigned)'))),scope=zone)
        names={r['name'] for r in plan.rules};before=len(plan.rules)
        report=compile_matrices(plan)
        self.assertEqual(len(plan.rules),before//3)
        self.assertEqual(report['zone_definition_removed'],before*2//3)
        self.assertEqual(names,{n for r in plan.rules for n in r.get('gui_members',[r['name']])})


if __name__=='__main__':unittest.main()
