import itertools,random,unittest
from jlc2kicad_tool.conversion.rules.condition_ast import (parse,emit,atoms,simplify,equivalent,optimize,
    optimize_carrier,eligible,UnsupportedCondition,carrier_domain,BDD)
from jlc2kicad_tool.conversion.rules.epro2_footprint_vias import adapt_condition
from jlc2kicad_tool.conversion.pcb.epro2_footprint_vias import SCOPE
from jlc2kicad_tool.conversion.rules.condition_compile import verify_domain,compact_rendered
from sexpdata import loads,Symbol


def evaluate(n,values):
    if n[0]=='atom':return values[n[1]]
    if n[0]=='const':return n[1]
    if n[0]=='not':return not evaluate(n[1],values)
    return (all if n[0]=='and' else any)(evaluate(c,values) for c in n[1])


class ConditionAstTest(unittest.TestCase):
    def test_final_rule_compiler_preserves_comments_names_order_and_bounds(self):
        from jlc2kicad_tool.conversion.rules.drc import _sexpr_string
        condition="A.Type == 'Pad' && A.Type == 'Pad' && A.memberOfGroup('"+SCOPE+"')"
        comment='# (condition '+_sexpr_string(condition)+')\n'
        text='(version 1)\n'+comment+'(rule "first"\n  (condition '+_sexpr_string(condition)+')\n  (constraint clearance (min 0.2mm)))\n'
        result,proof=compact_rendered(text,[])
        self.assertIn(comment,result);self.assertIn('(rule "first"',result)
        self.assertIn('(constraint clearance (min 0.2mm))',result)
        self.assertEqual(len(proof['conditions']),1)
        self.assertEqual(proof['conditions'][0]['native_rule_name'],'first')
        self.assertEqual(proof['conditions'][0]['native_rule_index'],0)

    def test_native_domain_requires_pth_and_all_group_members_resolved(self):
        board=loads('(kicad_pcb (footprint "local" (uuid "fp") (pad "1" thru_hole circle (uuid "pad")) (group "nested" (uuid "nested") (members "pad")) (group "'+SCOPE+'" (uuid "scope") (members "nested"))))')
        self.assertEqual(verify_domain(board),1)
        board[1][3][2]=Symbol('smd')
        with self.assertRaisesRegex(ValueError,'non-PTH'):verify_domain(board)
        board[1][3][2]=Symbol('thru_hole');board[1][4][-1].append('missing')
        with self.assertRaisesRegex(ValueError,'missing item'):verify_domain(board)

    def test_factoring_context_absorption_and_precedence(self):
        cases=[("A.Type == 'Pad' && (A.Type == 'Pad' && A.Width > 0mm)","A.Type == 'Pad' && A.Width > 0mm"),
               ('(p && q) || (p && r)','p && (q || r)'),
               ('p && ((q && r) || (q && !(r)))','p && q'),
               ('((p || q)) && (p || q)','p || q'),
               ('(p || q) && (p || r)','p || (q && r)')]
        for a,b in cases:
            with self.subTest(a=a):
                rewritten,_=optimize(a)
                self.assertTrue(equivalent(parse(rewritten),parse(b)))
                self.assertTrue(equivalent(parse(rewritten),parse(a)))
        q="A.NetName == 'a && (b) \\' c' && A.memberOfGroup('x || y')"
        self.assertEqual(len(atoms(parse(q))),2)
        self.assertTrue(equivalent(parse(q),parse(emit(parse(q)))))

    def test_random_rewrites_against_independent_exhaustive_truth_table(self):
        rng=random.Random(34)
        def expression(depth):
            if not depth or rng.random()<.3:return ('atom',rng.choice('pqrs'))
            if rng.random()<.2:return ('not',expression(depth-1))
            return rng.choice(('and','or')),tuple(expression(depth-1) for _ in range(rng.randint(2,4)))
        for _ in range(150):
            before=expression(4);after=simplify(before)
            for bits in itertools.product((False,True),repeat=4):
                vals=dict(zip('pqrs',bits));self.assertEqual(evaluate(before,vals),evaluate(after,vals))
            self.assertTrue(equivalent(before,after))

    def test_original_smd_retained_but_via_and_pth_roles_adapted(self):
        for side in ('A','B'):
            original=f"{side}.Type == 'Pad' && {side}.Pad_Type == 'SMD'"
            raw=adapt_condition(original)
            actual,proof=optimize_carrier(original,raw,SCOPE)
            self.assertEqual(actual,original);self.assertEqual(proof['status'],'original_retained')
            for original in (f"{side}.Type == 'Via'",f"{side}.Type == 'Pad'",f"{side}.Pad_Type == 'Through-hole'",
                             f"{side}.Via_Type == 'Through'",f"{side}.Diameter >= 0.2mm"):
                raw=adapt_condition(original);actual,proof=optimize_carrier(original,raw,SCOPE)
                self.assertNotEqual(proof['status'],'original_retained')
                self.assertTrue(equivalent(parse(raw),parse(actual)))

    def test_domain_models_missing_objects_and_all_carrier_identities(self):
        original="(A.Type == 'Pad' && A.Pad_Type == 'SMD') || B.Type == 'Via'"
        raw=adapt_condition(original);domain=carrier_domain(parse(original),parse(raw),SCOPE)
        for at,bt,ap,bp,ag,bg in itertools.product(('Pad','Via','Track','Group',None),('Pad','Via','Track','Group',None),
                ('SMD','Through-hole','NPTH',None),('SMD','Through-hole','NPTH',None),(False,True),(False,True)):
            if ag and at=='Pad' and ap!='Through-hole' or bg and bt=='Pad' and bp!='Through-hole':continue
            values={}
            for atom in atoms(domain):
                side=atom[0];typ,pad,g=(at,ap,ag) if side=='A' else (bt,bp,bg)
                values[atom]= g if '.memberOfGroup(' in atom else typ==atom.split("'")[1] if '.Type ' in atom else pad==atom.split("'")[1]
            self.assertTrue(evaluate(domain,values))
        for text in ("A.Type != 'Pad'", "A.Via_Type != 'Through'", "A.Via_Type == 'Micro'", "A.Via_Type == 'Blind/buried'"):
            raw=adapt_condition(text);actual,_=optimize_carrier(text,raw,SCOPE)
            self.assertTrue(equivalent(parse(raw),parse(actual)))

    def test_unknown_syntax_function_and_budget_fail_closed(self):
        for text in ("A.futureFunction('x')",'A.Unknown == 2','(A.Width / 0mm) > 2mm','!A.Width > 0mm','a & b','a ? b : c',"A.Type == 'Pad"):
            with self.subTest(text=text):
                actual,proof=optimize_carrier(text,text,SCOPE)
                self.assertEqual(actual,text);self.assertEqual(proof['status'],'fallback')
        with self.assertRaises(UnsupportedCondition):BDD(['p','q'],limit=0).build(parse('p && q'))


if __name__=='__main__':unittest.main()
