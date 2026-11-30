import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from jlc2kicad_tool.conversion.pcb.epro2_board import _designator_layers, _footprint
from jlc2kicad_tool.kicad.kicad_document import nodes, one, value
from jlc2kicad_tool.source.epro2 import Document, Record, Epro2Error
from jlc2kicad_tool.source.epro2_design import expr


class DesignatorLayersTest(unittest.TestCase):
    def instance(self, layer, side=2):
        field = Record("ATTR", "ref", 1, 2, {"layerId": layer, "valueVisible": True,
                                             "x": 12, "y": 19, "angle": 90})
        return SimpleNamespace(ref="U1", attrs={}, fields={"Designator":field},
                               row=Record("COMPONENT", "c", 1, 1, {"layerId":side,"x":10,"y":20}))

    def test_custom_layers_require_unique_declared_identity(self):
        def declare(i, name):
            return Record("LAYER", ("LAYER",i), 1, 3, dict(layerId=i,layerType="CUSTOM",layerName=name,use=True))
        doc = Document("PCB","board",1,[declare(98,"Label A"),declare(88,"Label B")])
        placed = {i:(self.instance(i),None) for i in (88,98,3)}
        layers = expr("layers")
        mapped = _designator_layers(doc,placed,layers)
        self.assertEqual((mapped[88],mapped[98]),("User.8","User.9"))
        self.assertEqual([(x[1],x[3]) for x in layers[1:]],[("User.8","Label B"),("User.9","Label A")])
        predefined=expr("layers",[39,"User.1","user"])
        fixed=Document("PCB","board",1,[declare(50,"Shop notes")])
        self.assertEqual(_designator_layers(fixed,{50:(self.instance(50),None)},predefined)[50],"User.1")
        self.assertEqual(predefined[1][3],"Shop notes")
        for duplicate in (declare(98,"Other"),declare(88,"Label A")):
            conflict = Document("PCB","board",1,[doc.records[0],duplicate])
            with self.assertRaises(Epro2Error):
                _designator_layers(conflict,placed,expr("layers"))

    def test_reference_follows_attribute_independently_of_side(self):
        fp = Document("FOOTPRINT","pkg",1,[Record("META","m",1,1,{"title":"pkg"}),
                                            Record("CANVAS","v",1,2,{"originX":0,"originY":0})])
        board = Document("PCB","board",1,[])
        for side,source,expected in [(1,88,"User.8"),(2,88,"User.8"),(2,3,"F.SilkS"),
                                      (1,4,"B.SilkS"),(1,3,"F.SilkS"),(1,999,"F.Fab")]:
            evidence = Mock()
            result = _footprint(fp,"pkg",evidence,inst=self.instance(source,side),nets=("board",{},board),
                                designator_layers={88:"User.8",3:"F.SilkS",4:"B.SilkS"})
            ref = next(p for p in nodes(result,"property") if p[1]=="Reference")
            self.assertEqual((ref[2],value(ref,"layer")),("U1",expected))
            self.assertEqual(one(ref,"at")[1:],[.0508,.0254,90])
            self.assertEqual(one(one(one(ref,"effects"),"font"),"size")[1:],[.6858,.62865])
            self.assertIsNone(one(one(ref,"effects"),"hide"))
            self.assertEqual(evidence.issue.called,source==999)
