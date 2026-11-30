from copy import deepcopy
from types import SimpleNamespace as N
import unittest

from jlc2kicad_tool.conversion.rules.epro2_map import net_scope, rowscope
from jlc2kicad_tool.conversion.rules.epro2_track_classes import apply_track_classes


class RoutingClassTests(unittest.TestCase):
    def setup_class(self, names):
        self.settings = {"net_settings": {"classes": [{"name": "Default"}]}}
        self.model = N(nets=[N(name=n, netType="Rail", differentialName=None, line=4) for n in names],
                       rules=[N(kind="TRACK", name="base", default=True, line=1)],
                       selectors=[N(target_type="NET_CLASS", target="Rail", line=8, ruleKeyValue={"TRACK":"wide"})])
        track = rowscope(0, "A")
        scope = f"({track} && {net_scope(names, 'A')})"
        self.pours = []
        self.rows = [dict(type="TRACK", constraint="track_width", source_rule=rule, source_line=line, name=str(i),
                          layer=None, condition=condition, bounds=dict(min="0.1", opt=opt, max="1.0"))
                     for i,(rule,line,condition,opt) in enumerate([("base",1,track,"0.2"),
                         ("wide",2,scope,"0.4"),("wide",2,scope,"0.4")])]
        self.rows[2]["ordinary_track_comparison"] = {"target_nets":names}

    def run_mapping(self, comparison):
        return apply_track_classes(self.model, N(rules=self.rows, pours=self.pours), comparison, self.settings, {})[0]

    def test_recommendation_only(self):
        self.setup_class(["A1","A2"])
        result = self.run_mapping({"blocked":[]})
        self.assertEqual(result["status"],"MAPPED")
        self.assertEqual(self.settings["net_settings"]["netclass_assignments"], {"A1":["Rail"],"A2":["Rail"]})
        self.assertEqual(self.rows[1]["bounds"],dict(min="0.1",max="1.0"))
        self.assertIn("!",self.rows[0]["condition"])

    def test_uncertain_scope_preserves_every_setting(self):
        for case in ("pair","version","overrides","layers","assignments","pour"):
            names = ["LED+","LED-"] if case=="pair" else ["A1","A2"]
            self.setup_class(names)
            if case=="overrides": self.rows[2]["ordinary_track_comparison"]["target_nets"]=["A1"]
            if case=="pour": self.pours = [{"net":"A1"}]
            if case=="layers": self.rows[1]["layer"]="F.Cu"
            if case=="assignments": self.settings["net_settings"]["netclass_assignments"]={"OTHER":["Other"]}
            original=deepcopy((self.rows,self.settings))
            result=self.run_mapping(None if case=="version" else {"blocked":[]})
            self.assertEqual(result["status"],"BLOCKED",case)
            self.assertEqual((self.rows,self.settings),original,case)
