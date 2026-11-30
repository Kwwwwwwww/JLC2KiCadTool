import json,os,subprocess,tempfile,unittest
from pathlib import Path
from jlc2kicad_tool.native.execution import configure,read,threads
from jlc2kicad_tool.native.precision import write_launcher,prepare_profile
from jlc2kicad_tool.native.backend import _local_environment
from jlc2kicad_tool.native.drc_timing import parse_timing,profile_environment


class NativeExecutionTest(unittest.TestCase):
    def test_threads_persist_across_backend_and_precision_and_reject_bad_settings(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            for count in (1,2,4):
                runtime=prepare_profile(root/str(count),maximum_threads=count)
                for _ in range(2):
                    _local_environment(runtime,root/'bin/kicad-cli.exe')
                    self.assertEqual(read(runtime)['maximum_threads'],count)
                    self.assertIn(f'MaximumThreads={count}',(runtime/'kicad-config/10.0/kicad_advanced').read_text())
                    self.assertIn('TriangulateSimplificationLevel=10',(runtime/'kicad-config/10.0/kicad_advanced').read_text())
            for bad in (True,0,-1,65,2.0,'4',None):
                with self.assertRaises(ValueError):threads(bad)
            configure(root,2);(root/'native-execution.json').write_text('{"schema":true,"maximum_threads":2}')
            with self.assertRaises(ValueError):read(root)

    def test_native_timing_and_missing_duplicate_inconsistent_trace(self):
        text="(KICAD_DRC_PROFILE) DRC provider 'one' took 10.5 ms\n(KICAD_DRC_PROFILE) DRC provider 'two' took 2 ms\n(KICAD_DRC_PROFILE) DRC took 20 ms"
        result=parse_timing(text);self.assertEqual(result['status'],'available')
        self.assertAlmostEqual(result['engine_outside_providers_seconds'],.0075)
        for bad in ('',text+'\n(KICAD_DRC_PROFILE) DRC took 20 ms',text.replace('20 ms','1 ms'),text.replace("'two'","'one'"),text.replace('(KICAD_DRC_PROFILE)','')):
            self.assertEqual(parse_timing(bad)['status'],'unavailable')
        old={'WXTRACE':'other','X':'yes'};new=profile_environment(old)
        self.assertEqual(old,{'WXTRACE':'other','X':'yes'})
        self.assertEqual(new['WXTRACE'],'other,KICAD_DRC_PROFILE');self.assertEqual(new['KICAD_ENABLE_WXTRACE'],'1')

    @unittest.skipUnless(os.name=='nt' and os.environ.get('JLC_TEST_ORIGINAL_KICAD'),'requires original native runtime')
    def test_launcher_reads_identical_thread_manifest(self):
        cli=Path(os.environ['JLC_TEST_ORIGINAL_KICAD'])
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder);(p/'project.kicad_pcb').write_text('(kicad_pcb)')
            for count in (1,2,4):
                write_launcher(p,cli,maximum_threads=count)
                r=subprocess.run(['powershell.exe','-NoProfile','-ExecutionPolicy','Bypass','-File',str(p/'kicad-precision.ps1'),'-Mode','DryRun'],capture_output=True,text=True,encoding='utf8',timeout=30)
                self.assertEqual(r.returncode,0,r.stderr)
                config=Path(json.loads(r.stdout)['environment']['KICAD_CONFIG_HOME'])/'10.0/kicad_advanced'
                self.assertIn(f'MaximumThreads={count}',config.read_text())


if __name__=='__main__':unittest.main()
