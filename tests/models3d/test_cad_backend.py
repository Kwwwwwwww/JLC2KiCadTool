"""Tests that load the optional Open CASCADE backend."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import os
import unittest

from jlc2kicad_tool.conversion.models3d import cad_adapter
from OCP.Message import Message
from jlc2kicad_tool.conversion.models3d.core import Unsupported

class StepUnitTests(unittest.TestCase):
    def test_only_explicit_mm(self):
        from jlc2kicad_tool.conversion.models3d.cad_adapter import check_units
        check_units('#1 = ( LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT(.MILLI.,.METRE.) );')
        for text in ['#1=(LENGTH_UNIT() SI_UNIT($,.METRE.));','',
                     '#1=(LENGTH_UNIT() CONVERSION_BASED_UNIT(\'inch\',#2));']:
            with self.subTest(text=text),self.assertRaises(Unsupported):check_units(text)


class StepBackendTests(unittest.TestCase):
    def test_solid_reopens_with_expected_volume_and_bounds(self):
        from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
        from OCP.IFSelect import IFSelect_RetDone
        from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
        writer = STEPControl_Writer()
        self.assertEqual(writer.Transfer(BRepPrimAPI_MakeBox(1, 2, 3).Shape(), STEPControl_AsIs), IFSelect_RetDone)
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "block.step"
            self.assertEqual(writer.Write(str(path)), IFSelect_RetDone)
            result = cad_adapter.inspect_export(path)
            self.assertEqual(result["solids"], 1)
            self.assertAlmostEqual(result["volume_mm3"], 6)
            for actual, expected in zip(result["bbox_mm"], [0, 0, 0, 1, 2, 3]):
                self.assertAlmostEqual(actual, expected, places=5)

    @unittest.skipUnless(all(os.getenv(k) for k in ("JLC_TEST_EPRO2_SOURCE", "JLC_TEST_EPRO2_STEP", "JLC_TEST_DAC_BOARD")),
                         "requires the DAC source, assembly and matching unbound KiCad project")
    def test_one_real_dac_instance_cannot_complete_the_assembly(self):
        from jlc2kicad_tool.conversion.models3d import bind_step
        from jlc2kicad_tool.source.epro2 import read_epro2
        from jlc2kicad_tool.source.epro2_design import DesignCatalog
        catalog = DesignCatalog(read_epro2(Path(os.environ["JLC_TEST_EPRO2_SOURCE"]), effective=True))
        design = catalog.resolve(catalog.select()[0])
        source = Path(os.environ["JLC_TEST_EPRO2_STEP"]).resolve()
        assembly = cad_adapter.Assembly(source)
        assembly.items = assembly.items[:1]
        with TemporaryDirectory() as tmp, patch.object(cad_adapter, "Assembly", return_value=assembly):
            out = Path(tmp)
            report = {}
            board = Path(os.environ["JLC_TEST_DAC_BOARD"]).resolve()
            thresholds = [p.GetTraceLevel() for p in Message.DefaultMessenger_s().Printers()]
            bind_step.bind(design, board, source, out, report)
            self.assertEqual(thresholds, [p.GetTraceLevel() for p in Message.DefaultMessenger_s().Printers()])
            self.assertEqual(report["status"], "PARTIAL")
            counts = report["summary"]
            self.assertEqual((counts["bound"], counts["missing_declared_models"], counts["no_model_in_source"]), (1, 95, 12))
            self.assertTrue(all(r["reference"] and r["target_uuid"] for r in report["unbound"] if r["reason"] == "NO_VERIFIED_STEP_MODEL"))
            duplicate = out / "duplicate"
            duplicate.mkdir()
            assembly.items = assembly.items * 2
            result = {}
            bind_step.bind(design, board, source, duplicate, result)
            self.assertEqual(result["status"], "PARTIAL")
            self.assertEqual(result["summary"]["bound"], 0)
            self.assertEqual(result["summary"]["rejected_components"], 1)
            self.assertEqual(result["summary"]["rejected_step_instances"], 2)
            self.assertEqual(list((duplicate / "models").iterdir()), [])
