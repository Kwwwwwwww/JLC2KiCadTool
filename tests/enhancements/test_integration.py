import json,unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from contextlib import redirect_stderr
from io import StringIO
from test_layout import fixture
from jlc2kicad_tool.cli import main
from jlc2kicad_tool.conversion.models3d.integration import select_step
from jlc2kicad_tool.conversion.models3d.verify import model_records
from jlc2kicad_tool.conversion.models3d.core import Unsupported
from jlc2kicad_tool.project.project_files import copy_project,asset_hashes
from jlc2kicad_tool.conversion.schematic.enhancements.source_fidelity import source_ledger
from jlc2kicad_tool.conversion.schematic.enhancements.source_semantics_repair import unresolved_graphics
from types import SimpleNamespace
import subprocess
from jlc2kicad_tool.conversion.schematic.enhancements.native_checks import Native
from jlc2kicad_tool.kicad.kicad_document import S

class IntegrationTests(unittest.TestCase):
    def test_native_timeout_retains_output_and_raises_reportable_error(self):
        with TemporaryDirectory() as d:
            native=Native.__new__(Native);native.audit=Path(d);native.cli=Path('kicad-cli');native.env={}
            error=subprocess.TimeoutExpired('kicad-cli',240,output=b'partial output')
            with patch('subprocess.run',side_effect=error),self.assertRaisesRegex(RuntimeError,'timed out'):
                native.invoke(['version'],'timeout')
            self.assertIn(b'partial output',(Path(d)/'timeout.log').read_bytes())
    def test_restored_image_removed_from_unresolved_only_on_matching_page(self):
        row=SimpleNamespace(kind='OBJ',identifier='image',data={},line=1)
        page=SimpleNamespace(uuid='page',kind='SCH_PAGE',records=[row])
        self.assertEqual(len(unresolved_graphics([page],{}, {('other-page','image')})['unsupported_graphics']),1)
        self.assertEqual(unresolved_graphics([page],{}, {('page','image')})['unsupported_graphics'],[])
    def test_ledger_excludes_structured_pcb_ids(self):
        page,docs,*_=fixture()
        coverage={'objects':[{'document':'pcb','record':['NET','GND']}],
                  'diagnostics':[{'document':'pcb','record':['RULE','scope']}]}
        r=source_ledger([page],docs,coverage,set())
        self.assertTrue(r['objects']);self.assertTrue(all(x['document']!='pcb' for x in r['objects']))
    def test_step_cli_dispatch(self):
        with patch('jlc2kicad_tool.pipeline.epro2_direct.convert_direct',return_value=1) as run:
            self.assertEqual(main(['convert','source.epro2','-o','new','--step','assembly.step']),1)
            self.assertEqual(run.call_args.kwargs['step'],'assembly.step')
            self.assertTrue(run.call_args.kwargs['import_3d'])
    def test_step_schematic_only_conflict_rejected(self):
        with redirect_stderr(StringIO()),self.assertRaises(SystemExit):
            main(['convert','source.epro2','-o','new','--step','assembly.step','--schematic-only'])
    def test_schematic_only_dispatch(self):
        with patch('jlc2kicad_tool.pipeline.epro2_direct.convert_direct',return_value=1) as run:
            self.assertEqual(main(['convert','source.epro2','-o','new','--schematic-only']),1)
            self.assertTrue(run.call_args.kwargs['schematic_only'])
    def test_backend_failure_writes_one_final_report(self):
        from jlc2kicad_tool.conversion.models3d.integration import apply
        from jlc2kicad_tool.project.project_files import save_json
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            with patch("jlc2kicad_tool.conversion.models3d.bind_step.bind", side_effect=ImportError("missing OCP")), patch(
                    "jlc2kicad_tool.conversion.models3d.integration.save_json", wraps=save_json) as written:
                with self.assertRaises(ImportError):
                    apply(None, project, root / "assembly.step", root / "work")
            written.assert_called_once()
            self.assertEqual(json.loads((project / "binding-report.json").read_text(encoding="utf8"))["status"], "FAILED")
            self.assertFalse((project / "models").exists())

    def test_no_step_is_optional(self):
        with TemporaryDirectory() as d:self.assertIsNone(select_step(Path(d)/'source.epro2'))
    def test_unique_differently_named_assembly_and_flat_directory(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            source = folder / "design.epro2"
            source.touch()
            (folder / "3D").mkdir()
            step = folder / "3D" / "assembled.stp"
            step.touch()
            self.assertEqual(select_step(source), step)
            (folder / "second.epro2").touch()
            self.assertIsNone(select_step(source))
            self.assertEqual(select_step(source, step), step)

    def test_ambiguous_step_requires_selection(self):
        with TemporaryDirectory() as d:
            p=Path(d);(p/'3D').mkdir();(p/'board.step').touch();(p/'3D/board.stp').touch()
            with self.assertRaises(Unsupported):select_step(p/'board.epro2')
            self.assertEqual(select_step(p/'board.epro2',p/'board.step'),p/'board.step')
    def test_missing_explicit_step_is_not_silently_skipped(self):
        with self.assertRaises(Unsupported):select_step('source.epro2','missing-assembly.step')
    def test_model_transform_matches_written_nine_decimals_at_rounding_boundary(self):
        from jlc2kicad_tool.conversion.models3d.core import insert_models
        from jlc2kicad_tool.conversion.models3d.verify import signature
        with TemporaryDirectory() as tmp:
            project = Path(tmp)
            (project / "models").mkdir()
            (project / "models/m.step").write_text("fixture")
            raw = '(kicad_pcb (footprint "lib:part" (uuid "u") (property "Reference" "R1")))'
            placement = {"path": "${KIPRJMOD}/models/m.step", "offset": [0.0, 0.005073500378, 0.0],
                         "scale": [1, 1, 1], "rotate": [0, 0, 0]}
            (project / "project.kicad_pcb").write_text(insert_models(raw, {"u": placement}))
            transform = signature(project, decimals=9)["board"]["u"][0][2]
            expected = tuple(tuple(round(v, 9) for v in placement[key]) for key in ("offset", "scale", "rotate"))
            self.assertEqual(transform, expected)
            self.assertNotEqual(round(transform[0][1], 6), round(placement["offset"][1], 6))

    def test_model_missing_asset_and_path_escape(self):
        with TemporaryDirectory() as d:
            for path in ('${KIPRJMOD}/models/missing.step','${KIPRJMOD}/models/../../external.step'):
                with self.assertRaises((Unsupported,FileNotFoundError)):
                    model_records([S('footprint'),'fp',[S('model'),path]],Path(d))
    def test_resource_copy_and_hash_include_models_and_worksheet(self):
        with TemporaryDirectory() as d:
            root=Path(d);src=root/'source';src.mkdir();(src/'models').mkdir();(src/'.nl2pcb-view/config').mkdir(parents=True)
            (src/'project.kicad_sch').write_text('(kicad_sch)')
            (src/'nl2pcb_no_native_frame.kicad_wks').write_text('(kicad_wks)')
            (src/'models/a.step').write_text('asset');(src/'.nl2pcb-view/config/eeschema.json').write_text('{}')
            copy_project(src,root/'moved')
            self.assertEqual(asset_hashes(src),asset_hashes(root/'moved'))
            self.assertTrue((root/'moved/.nl2pcb-view/config/eeschema.json').exists())
            before=asset_hashes(src);(src/'models/a.step').write_text('changed')
            self.assertNotEqual(before,asset_hashes(src))

if __name__=='__main__':unittest.main()
