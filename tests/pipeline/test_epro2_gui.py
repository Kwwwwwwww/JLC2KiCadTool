import unittest
from types import SimpleNamespace

import sexpdata
from jlc2kicad_tool.conversion.rules.epro2_emit import render_rules
from jlc2kicad_tool.source.epro2 import Epro2Error
from jlc2kicad_tool.conversion.rules.epro2_gui import render_graphical_rules
from jlc2kicad_tool.conversion.rules.epro2_gui_pours import combine_zone_definitions, zone_condition
from jlc2kicad_tool.conversion.rules.epro2_map import DEFAULT_POUR_NAME, both, rowscope


def row(kind, name, condition, line=24):
    return dict(type="RADIUS", name=name, source_rule="标准", source_line=line, field="尺寸",
                source_value=12, constraint=kind, condition=condition, layer=None,
                bounds={"min": "0.1", "opt": "0.2", "max": "0.3"}, status="MAPPED")


def report():
    return dict(rules=[], selectors=[], pours=[], board_constraints=[], row_types=[])


def clauses(text):
    raw = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    rules = sexpdata.loads("(" + raw + ")")[1:]
    by_kind = {}
    for rule in rules:
        parts = rule[2:]
        scope = [p for p in parts if str(p[0]) in ("condition", "layer")]
        for part in parts:
            if str(part[0]) == "constraint":
                by_kind.setdefault(str(part[1]), []).append((scope, part))
    return rules, by_kind


class GraphicalRules(unittest.TestCase):
    def test_target_mapping_assertion_is_preserved_and_unverified_forms_rejected(self):
        from copy import deepcopy
        from test_epro2_rect_slots import fixture,apply
        b,d,m,a,off,_,_=fixture();plan,audit=apply(b,d,m,a,off)
        self.assertFalse(audit['blocked'])
        text,meta=render_graphical_rules(plan.rules,report())
        self.assertEqual(clauses(text)[1],clauses(render_rules(plan))[1])
        self.assertEqual(len(meta['rule_names']),len(plan.rules))
        original=next(r for r in plan.rules if r['constraint']=='assertion')
        for mode in ('missing_guard','status','type','edge','expression','condition'):
            invalid=deepcopy(original)
            if mode=='missing_guard':del invalid['rect_slot_geometry_guard']
            if mode=='status':invalid['status']='MAPPED'
            if mode=='type':invalid['type']='UNKNOWN'
            if mode=='edge':invalid['rect_slot_geometry_guard']['edge']=5
            if mode=='expression':invalid['bounds']={'min':'0'}
            if mode=='condition':invalid['condition']=''
            with self.subTest(mode=mode),self.assertRaises(Epro2Error):
                render_graphical_rules([invalid],report())

    def test_via_priority_and_exact_bounds(self):
        items = [row(kind, kind + cond, cond) for kind in ("via_diameter", "hole_size")
                 for cond in ("through", "other", "through")]
        items[2]["name"] += " later"
        items[5]["name"] += " later"
        items[2]["bounds"]["min"] = "0.299999"
        out, meta = render_graphical_rules(items, report())
        self.assertEqual(clauses(out)[1], clauses(render_rules(SimpleNamespace(rules=items)))[1])
        self.assertEqual(meta["active_rules"], 3)
        self.assertEqual(len(meta["rule_names"]), 6)

    def test_reject_unmatched_scopes_and_unknown_kinds(self):
        for items in ([row("via_diameter", "a", "x")],
                      [row("via_diameter", "a", "x"), row("hole_size", "b", "y")],
                      [row("other", "unknown", "x")],
                      [dict(row("hole_size", "orphan", "x"), type="OTHER")]):
            with self.subTest(items=items), self.assertRaises(Epro2Error):
                render_graphical_rules(items, report())

    def test_special_names_and_passive_fields(self):
        odd = 'bad (name "with\\newline\n) (rule X'
        r = report()
        r["rules"] = [dict(type="OTHER", name=odd, source_line=3, default=False, status="BLOCKED",
                           source_fields={"raw": odd}, fields=[dict(field="raw",status="BLOCKED",reason=odd)])]
        r["board_constraints"] = [dict(field="net_settings.Default.track_width", after=.2)]
        item = dict(row("clearance", odd, "A.Type == 'Pad'"), type="SAFE")
        out, meta = render_graphical_rules([item], r, [dict(target="keepout rule area",record="sample",layers=["F.Cu"])])
        rules, active = clauses(out)
        self.assertEqual(set(active), {"clearance"})
        self.assertEqual(len(rules), 4)
        self.assertEqual(meta["reference_entries"], 3)
        for rule in rules[1:]:
            self.assertEqual([str(p[0]) for p in rule[2:]], ["condition"])
        self.assertIn("BLOCKED", out)
        self.assertIn("net_settings.Default", out)
        self.assertNotIn("(", meta["rule_names"][odd])
        self.assertTrue(all(r[1].isascii() for r in rules))

    def test_locale_independent_names_keep_source_spelling_and_scope(self):
        name = "覆铜 A×B"
        item = dict(row("clearance", name, "A.NetName == '测量'"), type="SAFE")
        out, meta = render_graphical_rules([item], report())
        self.assertTrue(meta["rule_names"][name].isascii())
        self.assertIn(name, out)
        self.assertEqual(clauses(out)[1], clauses(render_rules(SimpleNamespace(rules=[item])))[1])

    def test_nonrepresentable_comment_cannot_hide_the_entire_native_rule_tree(self):
        item = dict(row("clearance", "测试 ↔", None), type="SAFE")
        rules, audit = render_graphical_rules([item], report())
        self.assertIn("测试", rules)
        self.assertNotIn("↔", rules)
        self.assertIn("u2194", rules)
        self.assertIn("测试 ↔", audit["rule_names"])

    def test_duplicate_identity_rejected(self):
        item = dict(row("track_width", "same", "A"), type="TRACK")
        with self.assertRaises(Epro2Error):
            render_graphical_rules([item, item], report())

    def test_zone_unions_respect_layer_priority_and_unrecognized_conditions(self):
        zones = ("one", "two", "three")
        coverage = dict(report(), pours=[{"target_name": z} for z in zones])
        def connection(zone, style, layer="F.Cu", section="sglPad"):
            item = dict(row("zone_connection", zone + str(layer) + style + section, "", 2), type="COPPER",
                        layer=layer, source_scope=zone, field=section + ".content[layerId=1].connType",
                        bounds={"style": style})
            item["condition"] = zone_condition(item, [zone], [])
            return item
        x, y, z = [connection(n, "solid") for n in zones]
        smd = connection("one", "solid", section="mulPad")
        other_layer = connection("one", "thermal_reliefs", "B.Cu")
        out = combine_zone_definitions([x, smd, other_layer, y], coverage)
        self.assertEqual(out[0]["gui_zones"], ("one", "two"))
        self.assertEqual(out[0]["condition"], "(A.Type == 'Pad' && A.Pad_Type == 'SMD') && "
                         "(B.Type == 'Zone' && (B.Name == 'one' || B.Name == 'two'))")
        self.assertEqual(out[1:], [smd, other_layer])
        for barrier in (connection("one", "thermal_reliefs"), dict(y, condition="additional selector"),
                        dict(z, layer=None), dict(z, source_line=3)):
            with self.subTest(barrier=barrier):
                self.assertEqual(combine_zone_definitions([x, barrier, y], coverage), [x, barrier, y])

    def test_safe_zone_pair_preserves_second_operand_and_source_links(self):
        zones = ("one", "two")
        actual = tuple(sorted((*zones, DEFAULT_POUR_NAME)))
        coverage = dict(report(), pours=[{"target_name": z} for z in zones])
        items = []
        for zone in zones:
            condition = both(lambda a: rowscope(7, a, (zone,)), lambda b: rowscope(7, b, actual))
            items.append(dict(row("clearance", zone, condition), type="SAFE", cell=[7, 7],
                              source_types=["Pour", "Pour"], layer="F.Cu", bounds={"min": "0.200000"},
                              source_scope=zone))
        combined, = combine_zone_definitions(items, coverage)
        self.assertEqual(combined["condition"], both(lambda a: rowscope(7, a, zones),
                                                     lambda b: rowscope(7, b, actual)))
        text, meta = render_graphical_rules(items, coverage)
        self.assertEqual(meta["rule_names"]["one"], meta["rule_names"]["two"])
        self.assertIn("Pour / Pour >= 0.2 mm", text)
        ambiguous = dict(items[0], condition="A.Name == 'one' && B.Name == 'one'")
        self.assertEqual(combine_zone_definitions([ambiguous, items[1]], coverage), [ambiguous, items[1]])
