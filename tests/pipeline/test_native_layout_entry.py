import inspect
from unittest import TestCase
from unittest.mock import patch

from jlc2kicad_tool.cli import main
from jlc2kicad_tool.pipeline.epro2_direct import convert_direct
from jlc2kicad_tool.conversion.rules.epro2_emit import render_rules
from jlc2kicad_tool.conversion.rules.epro2_gui import render_graphical_rules
from jlc2kicad_tool.conversion.rules.native_layout.rule_blocks import Block
from jlc2kicad_tool.conversion.rules.native_layout.rule_layout import metadata, short_dimensions
from jlc2kicad_tool.source.epro2 import Epro2Error
from types import SimpleNamespace


class NativeLayoutEntry(TestCase):
    def test_short_metric_bounds_preserve_precision_and_leave_expressions_literal(self):
        rule = "  (constraint track_width (min 0.000010mm) (opt 0.100000mm) (max 1.020030mm))"
        self.assertEqual(short_dimensions(rule), "  (constraint track_width (min 0.00001mm) (opt 0.1mm) (max 1.02003mm))")
        for line in ('  (condition "A.Name == \'0.400000mm\'")',
                     '  (constraint assertion "A.Name == \'0.400000mm\'")'):
            self.assertEqual(short_dimensions(line), line)


    def test_region_edge_band_has_its_own_title_and_retains_condition(self):
        block=Block("edge", '(rule "edge"\n  (condition "A.Type == \'Via\'")\n  (constraint disallow vias)\n)\n')
        row=dict(type="SAFE",bounds={"disallow":["vias"]},edge_band="region",
                 source_types=["Board edge","Via"])
        before=block.text
        name,note,panel=metadata(block,[row],{})
        self.assertEqual(name,"区域板边禁布 · 过孔")
        self.assertEqual(panel,"Custom → Custom rule")
        self.assertEqual(before,block.text)

    def test_convert_enables_layout_and_rejects_the_retired_flag(self):
        from contextlib import redirect_stderr
        from io import StringIO
        args = ["convert", "input.epro2", "-o", "new-output"]
        with patch("jlc2kicad_tool.pipeline.epro2_direct.convert_direct", return_value=0) as convert:
            self.assertEqual(main(args), 0)
        arguments = inspect.signature(convert_direct).bind(*convert.call_args.args, **convert.call_args.kwargs)
        arguments.apply_defaults()
        self.assertTrue(arguments.arguments["gui_rules"])
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
            main([*args, "--gui-rules"])
        self.assertEqual(error.exception.code, 2)

    def test_thermal_native_constraints_keep_values_conditions_and_order(self):
        rows = [dict(name=str(i), source_line=12, type="COPPER", source_rule="source",
                     field="mulPad.content[layerId=1].spoWidth", layer="F.Cu",
                     condition="A.Type == 'Pad'", constraint=kind, bounds={"min":"0.254000"},
                     status="MAPPED", source_value=10)
                for i, kind in enumerate(("thermal_spoke_width", "thermal_relief_gap", "thermal_spoke_width"))]
        report = dict(rules=[], pours=[], selectors=[], board_constraints=[], row_types=[])
        text, _ = render_graphical_rules(rows, report)
        def code(raw):
            return [s.strip() for s in raw.splitlines() if s.strip() and not s.lstrip().startswith("#")]
        self.assertEqual(code(text), code(render_rules(SimpleNamespace(rules=rows))))
        for change in ({"constraint":"unknown"}, {"type":"Unknown"}, {"status":"BLOCKED"},
                       {"bounds":{"min":"NaN"}}, {"bounds":{"other":"0.2"}}):
            with self.subTest(change=change), self.assertRaises(Epro2Error):
                render_graphical_rules([{**rows[0], **change}], report)
