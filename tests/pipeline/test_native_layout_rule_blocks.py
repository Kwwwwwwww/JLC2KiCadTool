import unittest
from jlc2kicad_tool.conversion.rules.native_layout.rule_blocks import Block, compact_matrix, matrix_union, parse, remap


def fixture(entries):
    blocks=[]
    rows=[]
    for name,mm,other,zone in entries:
        left="(A.Type == 'Track')"
        right=f"(B.Type == '{other}')"
        cond=f"(({left} && {right}) || ({left.replace('A.','B.')} && {right.replace('B.','A.')}))"
        text=f'(rule "{name}"\n  (condition "{cond}")\n  (constraint clearance (min {mm}mm))\n)\n'
        blocks.append(Block(name,text))
        rows.append({"name":name,"source_line":1,"source_rule":"SAFE","layer":None,"source_scope":zone,
                     "type":"SAFE","constraint":"clearance","bounds":{"min":str(mm)}})
    return blocks,{"rules":[{"fields":rows}],"graphical_editor":{"rule_names":{b.name:b.name for b in blocks}}}


class MatrixLayout(unittest.TestCase):
    def test_equal_bounds_with_equal_scope(self):
        bs,c=fixture([("a",1,"Via",None),("b",1,"Pad",None)])
        bs,change=compact_matrix(bs,c)
        self.assertEqual(len(bs),1)
        self.assertEqual(change,{"b":"a"})
        self.assertIn("Via",bs[0].text)
        self.assertIn("Pad",bs[0].text)
        remap(c,change)
        self.assertEqual(set(c["graphical_editor"]["rule_names"].values()),{"a"})

    def test_overlapping_priority_barrier(self):
        bs,c=fixture([("a",1,"Via",None),("override",2,"Via",None),("b",1,"Pad",None)])
        self.assertEqual(compact_matrix(bs,c)[1],{})

    def test_scope_barrier(self):
        bs,c=fixture([("a",1,"Via","Z1"),("b",1,"Pad","Z2")])
        self.assertEqual(compact_matrix(bs,c)[1],{})

    def test_unrecognized_predicate(self):
        with self.assertRaises(ValueError):matrix_union(["A.NewFunction()"])

    def test_duplicate_generated_title(self):
        with self.assertRaises(ValueError):parse('(rule "a"\n)\n(rule "a"\n)\n')


if __name__=="__main__":
    unittest.main()
