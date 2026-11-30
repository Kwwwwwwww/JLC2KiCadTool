import json
import os
import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from jlc2kicad_tool.native.backend import CommandResult, _local_environment
from jlc2kicad_tool.native.precision import COMMIT, FILES, MANIFEST, prepare_profile, read_profile, write_launcher
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner
from jlc2kicad_tool.project.project_files import copy_project


class PrecisionProfileTest(unittest.TestCase):
    def test_generate_relocate_and_preserve_design(self):
        with tempfile.TemporaryDirectory() as name:
            root=Path(name); source=root/'中文 空格 & (pcb)'; source.mkdir()
            (source/'project.kicad_pcb').write_bytes(b'(kicad_pcb)')
            write_launcher(source,root/'KiCad & runtime'/'kicad-cli.exe')
            self.assertEqual(read_profile(source)['commit'],COMMIT)
            target=root/'moved'; copy_project(source,target)
            for filename in FILES:
                self.assertEqual((source/filename).read_bytes(),(target/filename).read_bytes())
            self.assertEqual((target/'project.kicad_pcb').read_bytes(),b'(kicad_pcb)')

    def test_reject_unknown_or_malformed_profile(self):
        with tempfile.TemporaryDirectory() as name:
            root=Path(name); (root/'project.kicad_pcb').touch(); write_launcher(root)
            initial=read_profile(root)
            for k,v in [('schema',True),('schema',2),('version','11.0'),('commit','other'),
                        ('simplification_nm',50),('simplification_nm',10.0),('runtime_bin_hint',None),('extra',1)]:
                with self.subTest(key=k,value=v):
                    (root/MANIFEST).write_text(json.dumps({**initial,k:v}))
                    with self.assertRaises(ValueError): read_profile(root)
            for text in ('{','[]','null','{}'):
                (root/MANIFEST).write_text(text)
                with self.assertRaises(ValueError): read_profile(root)
            write_launcher(root); (root/'project.kicad_pcb').unlink()
            with self.assertRaises(ValueError): read_profile(root)
            (root/MANIFEST).unlink(); self.assertIsNone(read_profile(root))

    def test_environment_and_runner_do_not_leak_profile(self):
        with tempfile.TemporaryDirectory() as name:
            root=Path(name); normal=root/'normal'; precise=root/'precise'
            normal.mkdir();precise.mkdir();(precise/'project.kicad_pcb').touch();write_launcher(precise)
            before=dict(os.environ); runner=KiCadRunner(root/'kicad-cli.exe',root/'work')
            calls=[]
            def run(cli,args,project,runtime,timeout):
                calls.append((list(args),runtime))
                _local_environment(runtime,cli)
                return CommandResult(args,0,COMMIT if args[0]=='version' else '', '')
            with patch('jlc2kicad_tool.verify.kicad_drc.run_kicad',side_effect=run):
                runner.run(['pcb','drc'],normal,'normal-before')
                runner.run(['pcb','drc'],precise,'precise')
                runner.run(['pcb','drc'],normal,'normal-after')
            self.assertEqual([p for _,p in calls],[runner.runtime,runner.runtime/'precision-10nm',runner.runtime/'precision-10nm',runner.runtime])
            self.assertNotIn('Triangulate', (runner.runtime/'kicad-config/10.0/kicad_advanced').read_text())
            self.assertIn('TriangulateSimplificationLevel=10', (runner.runtime/'precision-10nm/kicad-config/10.0/kicad_advanced').read_text())
            self.assertEqual(dict(os.environ),before)

    def test_wrong_binary_stops_before_drc(self):
        with tempfile.TemporaryDirectory() as name:
            root=Path(name);(root/'project.kicad_pcb').touch();write_launcher(root)
            for result in (CommandResult([],0,'wrong',''),CommandResult([],1,COMMIT,'failed')):
                with patch('jlc2kicad_tool.verify.kicad_drc.run_kicad',return_value=result) as run:
                    with self.assertRaisesRegex(RuntimeError,'verified original'):
                        KiCadRunner(root/'cli.exe',root/'work').run(['pcb','drc'],root,'test')
                    self.assertEqual(run.call_count,1)

    @unittest.skipUnless(os.name=='nt' and os.environ.get('JLC_TEST_ORIGINAL_KICAD'), 'requires original Windows KiCad')
    def test_original_cli_and_headless_launcher_use_same_isolated_profile(self):
        cli=Path(os.environ['JLC_TEST_ORIGINAL_KICAD'])
        before=dict(os.environ)
        with tempfile.TemporaryDirectory(prefix='precision 中文 & ') as name:
            root=Path(name);project=root/'board [copy]';project.mkdir()
            (project/'project.kicad_pcb').write_text('(kicad_pcb (version 20260131) (generator "test"))')
            write_launcher(project,cli)
            command=['powershell.exe','-NoProfile','-ExecutionPolicy','Bypass','-File',str(project/'kicad-precision.ps1'),'-Mode','DryRun']
            cp=subprocess.run(command,capture_output=True,text=True,encoding='utf8',errors='replace',timeout=30)
            self.assertEqual(cp.returncode,0,cp.stderr)
            plan=json.loads(cp.stdout)
            self.assertEqual(plan['executable'],str(cli.parent/'pcbnew.exe'))
            self.assertEqual(plan['arguments'],[str(project/'project.kicad_pcb')])
            advanced=Path(plan['environment']['KICAD_CONFIG_HOME'])/'10.0/kicad_advanced'
            self.assertTrue(advanced.is_relative_to(project))
            self.assertIn('TriangulateSimplificationLevel=10',advanced.read_text())
            result=KiCadRunner(cli,root/'work').run(['version','--format','commit'],project,'actual-version')
            self.assertEqual(result.stdout.strip(),COMMIT)
            profile=read_profile(project)
            for k,v in [('version',['10.0.6']),('commit',[COMMIT]),('schema',True),('simplification_nm',10.0),('extra',1)]:
                with self.subTest(key=k):
                    (project/MANIFEST).write_text(json.dumps({**profile,k:v}))
                    cp=subprocess.run(command,capture_output=True,text=True,encoding='utf8',errors='replace',timeout=30)
                    self.assertEqual(cp.returncode,2)
        self.assertEqual(dict(os.environ),before)


if __name__=='__main__': unittest.main()
