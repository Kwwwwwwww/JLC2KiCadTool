import os,sys,subprocess,unittest
from jlc2kicad_tool.native.process_runner import run_process
from jlc2kicad_tool.native.backend import CommandResult


class ProcessMetricsTest(unittest.TestCase):
    def test_output_exit_and_resource_evidence(self):
        code="import time,sys; a=bytearray(32*1024*1024); start=time.process_time();\nwhile time.process_time()-start<.15: pass\nprint('kept stdout');print('kept stderr',file=sys.stderr);sys.exit(3)"
        r=run_process([sys.executable,'-c',code],timeout=10,capture_output=True,text=True,measure=True)
        self.assertEqual(r.returncode,3);self.assertIn('kept stdout',r.stdout);self.assertIn('kept stderr',r.stderr)
        self.assertGreater(r.metrics['wall_seconds'],0)
        if os.name=='nt':
            self.assertEqual(r.metrics['resource_status'],'available')
            self.assertGreater(r.metrics['cpu_seconds'],.1)
            self.assertGreater(r.metrics['peak_working_set_bytes'],32*1024*1024)
            self.assertGreater(r.metrics['process_wall_seconds'],0)

    def test_timeout_preserves_metrics_and_terminates(self):
        with self.assertRaises(subprocess.TimeoutExpired) as caught:
            run_process([sys.executable,'-c',"import time;print('started',flush=True);time.sleep(30)"],
                        timeout=.5,capture_output=True,text=True,measure=True)
        self.assertIn('started',caught.exception.stdout)
        self.assertGreater(caught.exception.metrics['wall_seconds'],.4)

    def test_unmeasured_and_legacy_command_result_remain_compatible(self):
        r=run_process([sys.executable,'-c','print(1)'],timeout=10,capture_output=True,text=True)
        self.assertFalse(hasattr(r,'metrics'))
        self.assertNotIn('metrics',CommandResult([],0,'','').to_dict())


if __name__=='__main__':unittest.main()
