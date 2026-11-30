from copy import deepcopy
import unittest

from jlc2kicad_tool.conversion.rules.native_layout.rule_blocks import Block
from jlc2kicad_tool.conversion.rules.native_layout.via_preferences import FIELDS, OTHER, THROUGH, separate_preferences


class ViaPreferencesTests(unittest.TestCase):
    def fixture(self, scope):
        bounds={"min":"0.3","opt":"0.4","max":"0.9"}
        rows=[dict(type="RADIUS",status="MAPPED",source_line=7,source_rule="r",
                   constraint=k,field=f,bounds=bounds.copy(),condition=scope,layer=None)
              for k,f in FIELDS.items()]
        clauses=[f"  (constraint {k} (min 0.3mm) (opt 0.4mm) (max 0.9mm))" for k in FIELDS]
        return Block("source","\n".join(['(rule "source"',f'  (condition "{scope}")',*clauses,")",""])),rows

    def test_priority_and_scope(self):
        for scope in (OTHER,THROUGH):
            block,rows=self.fixture(scope)
            prefs,limits=separate_preferences(block,rows)
            self.assertEqual(prefs.kinds,limits.kinds)
            self.assertEqual(prefs.string("condition"),limits.string("condition"))
            self.assertIn("!=" if scope==OTHER else "== 'Through'",limits.string("condition"))
            self.assertEqual(prefs.text.count("(opt "),2)
            self.assertNotIn("(min ",prefs.text)
            self.assertNotIn("(opt ",limits.text)

    def test_incomplete_conflicting_or_unknown_source_retains_original(self):
        block,rows=self.fixture(OTHER)
        for key,bad in [("type","BLIND"),("status","BLOCKED"),("source_line",9),("source_rule","x"),
                        ("constraint","hole_clearance"),("field","unknown"),("condition",THROUGH),("layer","F.Cu"),
                        ("bounds",None),("bounds",{"min":0}),("bounds",{"min":0,"opt":"bad","max":"1"}),
                        ("bounds",{"min":"0.3","opt":"0.8","max":"0.9"})]:
            case=deepcopy(rows)
            case[0][key]=bad
            with self.subTest(key=key,value=bad):
                self.assertIsNone(separate_preferences(block,case))
        self.assertIsNone(separate_preferences(block,rows[:1]))
        for altered in [block.text.replace("(condition ",'(layer "F.Cu")\n  (condition '),
                        block.text.replace("(max 0.9mm)","(max 0.1mm)"),
                        block.text.replace("A.Type == 'Via'","B.Type == 'Via'")]:
            self.assertIsNone(separate_preferences(Block("source",altered),rows))
