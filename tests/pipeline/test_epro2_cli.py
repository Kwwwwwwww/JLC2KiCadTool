"""EPRO2 routing and explicit refusal of the retired native importer."""
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from jlc2kicad_tool.cli import main
from jlc2kicad_tool.native.backend import CommandResult
from jlc2kicad_tool.native.precision import COMMIT
from jlc2kicad_tool.project.project_files import asset_hashes
from jlc2kicad_tool.settings import TOOL_ROOT, default_kicad_cli


class Epro2CliTest(unittest.TestCase):
    def test_default_runtime_is_stock_installation(self):
        with patch.dict('os.environ'):
            import os
            os.environ.pop('JLC2KICAD_RUNTIME', None)
            self.assertEqual(default_kicad_cli(), (TOOL_ROOT.parent / 'runtime/kicad-10.0/bin/kicad-cli.exe').resolve())

    def test_convert_preserves_options_and_failure_status(self):
        with patch('jlc2kicad_tool.pipeline.epro2_direct.convert_direct', return_value=1) as convert:
            self.assertEqual(main(['convert', 'board.epro2', '-o', 'new', '--design', '2', '--no-verify', '--discard-work']), 1)
        self.assertEqual(convert.call_args.kwargs, dict(selection='2', verify=False, keep_work=False, native_threads=1,
                                                       native_cache=None, step=None, import_3d=True, schematic_only=False,
                                                       drc_before_save=False))

    def test_batch_only_dispatches_epro2_and_reports_incomplete(self):
        with TemporaryDirectory() as tmp, redirect_stdout(StringIO()):
            folder = Path(tmp)
            for name in ('a.epro2', 'b.EPRO2'):
                project = folder / name[0]
                project.mkdir()
                (project / name).touch()
            (folder / 'retired.epro').touch()
            with patch('jlc2kicad_tool.pipeline.epro2_direct.convert_direct', side_effect=[0,1]) as convert:
                self.assertEqual(main(['batch', str(folder), '-o', str(folder/'out'), '--drc-before-save']), 1)
            self.assertEqual([c.args[0].name for c in convert.call_args_list], ['a.epro2', 'b.EPRO2'])
            self.assertTrue(all(c.kwargs['drc_before_save'] for c in convert.call_args_list))

    def test_native_configuration_reaches_conversion_and_invalid_threads_stop(self):
        with patch('jlc2kicad_tool.pipeline.epro2_direct.convert_direct',return_value=0) as convert:
            self.assertEqual(main(['convert','board.epro2','-o','new','--native-threads','4','--native-cache','cache',
                                   '--drc-before-save']),0)
            self.assertTrue(convert.call_args.kwargs['drc_before_save'])
            self.assertEqual(convert.call_args.kwargs['native_threads'],4)
            self.assertEqual(convert.call_args.kwargs['native_cache'],'cache')
        for options in (['--native-threads','0'], ['--drc-before-save','--no-verify'],
                        ['--drc-before-save','--schematic-only']):
            with self.subTest(options=options), redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                main(['convert','board.epro2','-o','new',*options])

    def test_retired_commands_and_bad_extensions_fail_before_output(self):
        with TemporaryDirectory() as tmp, redirect_stderr(StringIO()):
            output = Path(tmp) / 'out'
            for args in (['accept', 'golden/dac'], ['verify', 'old'], ['convert', 'old.epro', '-o', str(output)],
                         ['convert', 'unknown.zip', '-o', str(output)], ['inspect', 'old.epro']):
                with self.subTest(args=args), self.assertRaises(SystemExit) as error:
                    main(args)
                self.assertEqual(error.exception.code, 2)
            self.assertFalse(output.exists())

    def test_batch_without_epro2_does_not_create_output(self):
        with TemporaryDirectory() as tmp, redirect_stderr(StringIO()):
            folder = Path(tmp); (folder/'old.epro').touch()
            self.assertEqual(main(['batch', str(folder), '-o', str(folder/'out')]), 2)
            self.assertFalse((folder/'out').exists())

    def test_inspect_reads_effective_source_design(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp)/'design.epro2'; lines = []
            for kind, key, meta in [('BOARD','board',{'title':'Example'}), ('SCH','sch',{'board':'board'}),
                                    ('PCB','pcb',{'board':'board'}), ('SCH_PAGE','page',{'schematic':'sch'})]:
                lines.extend([json.dumps({'type':'DOCHEAD'})+'||'+json.dumps({'docType':kind,'uuid':key})+'|',
                              json.dumps({'type':'META','ticket':1})+'||'+json.dumps(meta)+'|'])
            with ZipFile(source,'w') as archive:
                archive.writestr('project2.json','{}'); archive.writestr('snapshot.epru','\n'.join(lines)+'\n')
            stream = StringIO()
            with redirect_stdout(stream): self.assertEqual(main(['inspect',str(source)]),0)
            report = json.loads(stream.getvalue())
            board, = report['boards']
            self.assertEqual((board['name'],board['pcb_ids'],board['schematic_ids']), ('Example',['pcb'],['sch']))
            sch, = report['schematics']
            self.assertEqual(sch['page_ids'], ['page'])
            self.assertFalse(board['diagnostics'])

    def test_doctor_rejects_nonstock_commit_and_failed_probe(self):
        with TemporaryDirectory() as tmp:
            cli = Path(tmp)/'kicad-cli.exe'; cli.touch()
            for commit, code, expected in ((COMMIT,0,0),('custom-build',0,2),(COMMIT,1,2)):
                with self.subTest(commit=commit, code=code), redirect_stdout(StringIO()), patch(
                    'jlc2kicad_tool.native.backend.run_analysis_kicad',
                    side_effect=[CommandResult([],0,'10.0.6',''),CommandResult([],code,commit,'')]):
                    self.assertEqual(main(['--kicad-cli',str(cli),'doctor']),expected)

    def test_asset_hashes_change_with_design_and_ignore_reports(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp); board = root/'project.kicad_pcb'; board.write_text('first')
            initial = asset_hashes(root)
            (root/'report.json').write_text('{}')
            self.assertEqual(asset_hashes(root),initial)
            board.write_text('second')
            self.assertNotEqual(asset_hashes(root),initial)
