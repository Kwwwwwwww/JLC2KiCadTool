import unittest
from copy import deepcopy
from xml.etree import ElementTree as ET
import sexpdata

from jlc2kicad_tool.conversion.pcb.epro2_no_connect import bind_board, plan
from jlc2kicad_tool.verify.epro2_readback import _board_inventory, _roundtrip_geometry


class NativeNoConnectTests(unittest.TestCase):
    def setUp(self):
        self.pin = dict(ref="X1", pin="1", source_group="a", source_component_identity="source",
                        marked_no_connect=True, no_connect_markers=[{"line": 3}])
        self.topology = {"pins": [self.pin], "source_groups": {}}
        self.pad = dict(target="footprint pad net", reference="X1", number="1", uuid="pad-id",
                        source_net="", source_component_identity="source", line=7)
        self.xml = ET.fromstring('<export><nets><net name="unconnected-(X1-Pad1)">'
                                 '<node ref="X1" pin="1" pintype="passive+no_connect" pinfunction="test"/>'
                                 '</net></nets></export>')
        self.board = '(kicad_pcb\n\t(footprint "lib:p"\n\t\t(property "Reference" "X1")\n' \
                     '\t\t(pad "1" smd rect\n\t\t\t(uuid "pad-id")\n\t\t)\n\t)\n)'

    def rows(self):
        return plan(self.topology, [self.pad], self.xml)

    def test_singleton_uses_native_fields_and_is_idempotent(self):
        rows = self.rows()
        board = bind_board(self.board, rows)
        self.assertEqual(rows[0]["status"], "BOUND")
        for field in ('(net "unconnected-(X1-Pad1)")', '(pintype "passive+no_connect")', '(pinfunction "test")'):
            self.assertIn(field, board)
        retry = self.rows()
        self.assertEqual(bind_board(board, retry), board)
        self.assertEqual(retry[0]["status"], "BOUND")

    def test_unmarked_and_ambiguous_source(self):
        self.pin["marked_no_connect"] = False
        self.assertEqual(self.rows(), [])
        self.pin["marked_no_connect"] = True
        for change in ({"source_net":"VCC"}, {"source_pcb_net":"VCC"}, {"no_connect_markers":[]},
                       {"no_connect_markers":[1,2]}, {"source_component_identity":"another"}):
            with self.subTest(change=change):
                altered = dict(self.pin, **change)
                self.assertEqual(plan(dict(self.topology, pins=[altered]), [self.pad], self.xml)[0]["status"], "BLOCKED")
        for topo in (dict(self.topology, pins=[self.pin,self.pin]),
                     dict(self.topology, source_groups={"a":[{"type":"LINE"}]})):
            self.assertTrue(all(r["status"]=="BLOCKED" for r in plan(topo, [self.pad], self.xml)))
        for bindings in ([], [dict(self.pad,source_net="GND")], [self.pad,self.pad]):
            self.assertEqual(plan(self.topology, bindings, self.xml)[0]["status"], "BLOCKED")

    def test_native_readback_rejects_lost_nc_type_or_changed_pin_function(self):
        text = bind_board(self.board, self.rows()).replace('(property "Reference"', '(uuid "fp-id") (property "Reference"')
        original = _board_inventory(sexpdata.loads(text))
        for old, new in [('passive+no_connect', 'passive'), ('(pinfunction "test")', '(pinfunction "other")')]:
            changed = _board_inventory(sexpdata.loads(text.replace(old, new)))
            self.assertEqual([r["uuid"] for r in _roundtrip_geometry(original, changed)["differences"]], ["pad-id"])

    def test_native_node_cannot_merge_pins_or_share_a_name(self):
        for mode in ("missing", "two nets", "two pins", "duplicate label", "ordinary pin"):
            with self.subTest(mode=mode):
                xml = deepcopy(self.xml)
                nets = xml.find("nets")
                net = nets[0]
                if mode=="missing": nets.remove(net)
                if mode=="two nets": nets.append(deepcopy(net))
                if mode=="two pins": ET.SubElement(net,"node",ref="Y1",pin="2")
                if mode=="duplicate label": ET.SubElement(nets,"net",name=net.get("name"))
                if mode=="ordinary pin": net[0].set("pintype","passive")
                self.assertEqual(plan(self.topology, [self.pad], xml)[0]["status"], "BLOCKED")

    def test_other_copper_or_conflicting_pad_is_preserved(self):
        for board, reserved in [
            (self.board, {"unconnected-(X1-Pad1)"}),
            (self.board.replace('(footprint ', '(via (net "unconnected-(X1-Pad1)"))\n\t(footprint '), set()),
            (self.board.replace('(uuid "pad-id")','(uuid "other")'), set()),
            (self.board.replace('(uuid "pad-id")','(net "GND")\n\t\t\t(uuid "pad-id")'), set()),
            (self.board.replace('(pad "1" smd rect', '(pad "1" smd rect (uuid "duplicate"))\n\t\t(pad "1" smd rect'),set()),
        ]:
            with self.subTest(board=board, reserved=reserved):
                rows = self.rows()
                self.assertEqual(bind_board(board, rows, reserved), board)
                self.assertEqual(rows[0]["status"], "BLOCKED")

