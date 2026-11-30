import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, main

from jlc2kicad_tool.conversion.rules.native_layout.native_defaults import apply


class NativeDefaultsGuards(TestCase):
    def setUp(self):
        temp=TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder=Path(temp.name)
        self.doc={"board":{"design_settings":{"rules":{"min_hole_to_hole":0}}},
                  "net_settings":{"classes":[{"name":"Default","track_width":.2,"diff_pair_width":.2}]}}
        self.row={"type":"OTHER","field":"holeClearance","constraint":"hole_to_hole","name":"h","status":"MAPPED",
                  "layer":None,"condition":None,"bounds":{"min":".36"}}
        self.body='(rule "h"\n  (constraint hole_to_hole (min 0.3600mm))\n)\n'
        self.rows=[self.row]

    def run_layout(self):
        pro=self.folder/"project.kicad_pro";dru=self.folder/"project.kicad_dru"
        pro.write_text(json.dumps(self.doc),encoding="utf8")
        dru.write_text(self.body,encoding="utf8")
        diff=apply(self.folder,{"rules":[{"fields":self.rows}]})
        return diff,dru.read_text(encoding="utf8"),json.loads(pro.read_bytes())

    def test_missing_bound(self):
        self.row["bounds"]={}
        diff,raw,_=self.run_layout()
        self.assertEqual(raw,self.body)
        self.assertFalse(diff["aliases"])

    def test_unverified_or_changed_field(self):
        self.row["status"]="BLOCKED"
        self.assertFalse(self.run_layout()[0]["aliases"])
        self.row["status"]="MAPPED"
        self.row["field"]="ambiguous source cell"
        self.assertFalse(self.run_layout()[0]["aliases"])

    def test_nontrivial_priority(self):
        self.body+='(rule "exception"\n  (condition "A.Type == \'Via\'")\n  (constraint hole_to_hole (min 0.12mm))\n)\n'
        self.assertEqual(self.run_layout()[1],self.body)

    def test_severity_layer_and_condition(self):
        for condition in ('(severity warning)','(layer "F.Cu")','(condition "A.Type == \'Via\'")'):
            with self.subTest(condition=condition):
                self.body=f'(rule "h"\n  {condition}\n  (constraint hole_to_hole (min 0.36mm))\n)\n'
                self.assertFalse(self.run_layout()[0]["aliases"])

    def test_board_floor_preserved(self):
        self.doc["board"]["design_settings"]["rules"]["min_hole_to_hole"]=.38
        self.assertFalse(self.run_layout()[0]["aliases"])

    def width(self, layer, target, title):
        c="(A.Type == 'Track' && A.Width > 0mm)"
        self.rows.append({"name":title,"source_rule":"ordinary","type":"TRACK","constraint":"track_width",
                          "status":"MAPPED","bounds":{"min":".1","opt":target,"max":"1"},
                          "layer":layer,"condition":c})
        self.body+=f'(rule "{title}"\n  (layer "{layer}")\n  (condition "{c}")\n  (constraint track_width (min 0.1mm) (opt {target}mm) (max 1mm))\n)\n'

    def test_different_layer_targets_no_merge(self):
        self.width("F.Cu","0.2","top")
        self.width("B.Cu","0.222","bottom")
        diff,text,_=self.run_layout()
        self.assertNotIn("top",diff["aliases"])
        self.assertIn("(opt 0.222mm)",text)
        self.assertNotIn("(opt 0.2mm)",text)

    def test_unscoped_width_stays_in_original_rule(self):
        for unknown in (None,"","*.Cu"):
            self.rows=self.rows[:1]
            self.body=""
            self.width("F.Cu","0.2","any-layer")
            self.rows[-1]["layer"]=unknown
            self.body=self.body.replace('  (layer "F.Cu")\n',"")
            with self.subTest(layer=unknown):
                self.assertEqual(self.run_layout()[1],self.body)

    def test_intervening_width_rule_prevents_crossing(self):
        self.width("F.Cu","0.2","top")
        self.body+='(rule "higher priority"\n  (constraint track_width (min 0.27mm))\n)\n'
        self.width("B.Cu","0.2","bottom")
        diff,_,_=self.run_layout()
        self.assertNotIn("top",diff["aliases"])
        self.assertNotIn("bottom",diff["aliases"])

    def test_inherited_differential_width(self):
        self.doc["net_settings"]["classes"].append({"name":"high","diff_pair_width":.26})
        self.width("F.Cu","0.2","top")
        self.assertIn("(opt 0.2mm)",self.run_layout()[1])

    def test_inherited_explicit_target(self):
        self.body+='(rule "earlier width"\n  (constraint track_width (opt 0.19mm))\n)\n'
        self.width("F.Cu","0.2","top")
        self.assertIn("(opt 0.2mm)",self.run_layout()[1])

    def test_tuning_profile(self):
        self.doc["tuning_profiles"]={"tuning_profiles_impedance_geometric":[{"name":"profile"}]}
        self.width("F.Cu","0.2","top")
        self.assertIn("(opt 0.2mm)",self.run_layout()[1])

    def via(self, cond, token="via_diameter"):
        self.rows.append({"name":"via","source_rule":"via","type":"RADIUS","constraint":token,
                          "source_line":10,"field":"limits","status":"MAPPED","bounds":{"min":"0.3","opt":"0.6","max":"1"},
                          "layer":None,"condition":cond})
        self.body+=f'(rule "via"\n  (condition "{cond}")\n  (constraint {token} (min 0.3mm) (opt 0.6mm) (max 1mm))\n)\n'

    def test_inherited_via_target_mismatch(self):
        self.doc["net_settings"]["classes"][0]["via_diameter"]=.6
        self.doc["net_settings"]["classes"].append({"name":"power","via_diameter":.8})
        self.via("(A.Type == 'Via') && A.Via_Type == 'Through'")
        self.assertIn("(opt 0.6mm)",self.run_layout()[1])

    def test_microvia_is_kept(self):
        self.doc["net_settings"]["classes"][0]["via_diameter"]=.6
        self.via("(A.Type == 'Via') && A.Via_Type == 'Micro'")
        self.assertIn("(opt 0.6mm)",self.run_layout()[1])


if __name__=="__main__":
    main()
