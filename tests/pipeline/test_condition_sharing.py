import unittest

from jlc2kicad_tool.conversion.rules.condition_ast import ConditionPool, UnsupportedCondition, parse, scan
from jlc2kicad_tool.audit.shadow_ir import _json, _shape


class ConditionSharingTest(unittest.TestCase):
    def test_identical_subtree_shared_with_distinct_bindings(self):
        pool = ConditionPool()
        left = parse("(A.Type == 'Zone' && B.Type == 'Pad') && A.Name == 'pour1'", pool=pool)
        right = parse("(A.Type == 'Zone' && B.Type == 'Pad') && A.Name == 'pour2'", pool=pool)
        self.assertIs(left[1][0], right[1][0])
        self.assertNotEqual(left[1][1], right[1][1])
        shapes = {}
        self.assertEqual(_shape(left, shapes, _json), _shape(right, shapes, _json))

    def test_template_shape_does_not_overwrite_order_units_or_object(self):
        pool = ConditionPool()
        first = parse("A.NetName == 'N1' && B.Width >= 2mil", pool=pool)
        second = parse("B.Width >= 5mil && A.NetName == 'N2'", pool=pool)
        third = parse("B.Width >= 5mm && A.NetName == 'N2'", pool=pool)
        different_side = parse("B.NetName == 'N1' && B.Width >= 2mil", pool=pool)
        shapes = {}
        self.assertNotEqual(first, second)
        self.assertEqual(_shape(first, shapes, _json), _shape(second, shapes, _json))
        self.assertNotEqual(_shape(first, shapes, _json), _shape(third, shapes, _json))
        self.assertNotEqual(_shape(first, shapes, _json), _shape(different_side, shapes, _json))

    def test_escaped_quotes_nested_calls_arithmetic_and_unsupported_operators(self):
        pool = ConditionPool()
        atom = r"A.Name == 'x \' && ( y'"
        nested = "B.call(x || y)"
        condition = f"({atom} || {nested}) && (B.Width + A.Width) >= 2mm"
        expected = ("and", (("or", (("atom", atom), ("atom", nested))), ("atom", "(B.Width + A.Width) >= 2mm")))
        self.assertEqual(parse(condition, pool=pool), expected)
        self.assertEqual(parse(condition), expected)
        for text, message in (("a ? b", "unsupported Boolean operator"), ("(a", "unterminated"),
                              ("a &&& b", "empty condition"), ("!A.Width > 0mm", "unverified unary"),
                              ("A.Name == 'bad", "unterminated"), ("a )", "unbalanced closing")):
            with self.subTest(text=text), self.assertRaisesRegex(UnsupportedCondition, message):
                parse(text, pool=pool)
        self.assertEqual(scan("(a)"), [(0, 1), (1, 1), (2, 0)])

    def test_deep_supported_conditions_with_and_without_a_cold_pool(self):
        depth = 600
        for pool in (None, ConditionPool()):
            condition = "(" * depth + "atom" + ")" * depth
            self.assertEqual(parse(condition, pool=pool), ("atom", "atom"))
        for pool in (None, ConditionPool()):
            condition = "!" * depth + "(atom)"
            node = parse(condition, pool=pool)
            shaped = _shape(node, {}, _json)
            for _ in range(depth):
                self.assertEqual((node[0], shaped[0]), ("not", "not"))
                node, shaped = node[1], shaped[1]
            self.assertEqual((node, shaped), (("atom", "atom"), ("atom", "atom")))
