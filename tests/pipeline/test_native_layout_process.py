import sys
import tempfile
import unittest
from pathlib import Path


from jlc2kicad_tool.conversion.rules.native_layout.process_rules import compact_connections, physical_entries


def row(name, pad="SMD", zone="Q", layer="F.Cu"):
    pred = f"(A.Type == 'Pad' && A.Pad_Type == '{pad}') && (B.Type == 'Zone' && (B.Name == '{zone}'))"
    return {"name":name,"constraint":"zone_connection","condition":pred,"source_value":"DIRECT",
            "bounds":{"style":"solid"},"status":"MAPPED","layer":layer,"field":"sglPad.content[1].connType"}


def rule(r):
    return (f'(rule "{r["name"]}"\n  (layer "{r["layer"]}")\n  (condition "{r["condition"]}")\n'
            '  (constraint zone_connection solid)\n)\n')


def project(*rows):
    return {"rules":[{"type":"COPPER","fields":rows}]}


class ZoneProcess(unittest.TestCase):
    def test_merge_without_cross_product(self):
        a, b = row("a"), row("b","Through-hole","Different")
        updated, aliases, entries, diagnostic = compact_connections(rule(a)+rule(b),project(a,b))
        self.assertIsNone(diagnostic)
        self.assertEqual(set(aliases.values()),{"顶层铺铜直连焊盘"})
        self.assertEqual(set(aliases),{"a","b"})
        self.assertEqual(entries[0]["scope"],[{"pad_type":"SMD","zones":["Q"]},
                                              {"pad_type":"Through-hole","zones":["Different"]}])
        self.assertEqual(updated.count("(constraint zone_connection"),1)

    def test_priority_barrier_or_unproven_scope(self):
        a, b = row("a"), row("b")
        for extra in ('(rule "third"\n  (constraint zone_connection thermal_reliefs)\n)\n',
                      rule(row("unmapped")),
                      rule(row("a")),
                      rule(row("b")).replace("F.Cu","*.Cu"),
                      rule(row("b")).replace("B.Name == 'Q'", "B.Name == 'Q*'"),
                      rule(row("b")).replace("== 'Pad'","!= 'Pad'")):
            raw = rule(a)+extra+rule(b)
            new, aliases, _, diagnostic = compact_connections(raw, project(a,b))
            self.assertTrue(diagnostic)
            self.assertEqual(new, raw)
            self.assertFalse(aliases)

    def test_missing_or_conflicting_source(self):
        a = row("a")
        for conflict in ({"source_value":"THERMAL"},{"layer":"B.Cu"},{"bounds":{}},{"status":"BLOCKED"},
                         {"condition":""},{"condition":row("a",zone="unrelated")["condition"]}):
            raw = rule(a)
            new, aliases, _, diagnostic = compact_connections(raw,project({**a,**conflict}))
            self.assertEqual((raw,{}),(new,aliases))
            self.assertTrue(diagnostic)

    def test_different_layers_keep_separate(self):
        a,b = row("a"),row("b",layer="B.Cu")
        _,aliases,entries,diag = compact_connections(rule(a)+rule(b),project(a,b))
        self.assertIsNone(diag)
        self.assertNotEqual(aliases["a"],aliases["b"])
        self.assertEqual(len(entries),2)

    def test_mask_paste_overrides_and_rule_area(self):
        board = ('(kicad_pcb (setup (pad_to_mask_clearance 0.05) (tenting (front yes) (back no)))'
                 '(footprint "X" (solder_paste_margin 0.1) (pad "A" smd (solder_mask_margin 0)))'
                 '(zone (uuid "id") (layers "F.Cu" "B.Cu") (keepout (vias allowed) (copperpour not_allowed))))')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path/"project.kicad_pcb").write_text(board,encoding="utf8")
            cov = {"rules":[{"type":k,"fields":[]} for k in ("SOLDER","PASTE")],
                   "pours":[{"target_uuid":"missing"}]}
            items = physical_entries(path,cov)
            mask,paste,zones,areas = items
            self.assertEqual(mask["pad_overrides"],1)
            self.assertEqual(mask["tenting"],{"front":"yes","back":"no"})
            self.assertEqual(paste["footprint_overrides"],1)
            self.assertFalse(paste["explicit_board_value"])
            self.assertEqual(zones["diagnostics"][0]["uuid"],"missing")
            self.assertEqual(areas["regions"][0]["layers"],["F.Cu","B.Cu"])
            self.assertEqual(areas["regions"][0]["objects"]["copperpour"],"not_allowed")


if __name__ == "__main__":
    unittest.main()
