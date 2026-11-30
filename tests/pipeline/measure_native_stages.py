"""Stock Python load/rule-init and refill timers, on isolated project copies.

This complements CLI DRC provider traces; it does not subtract timings from
different commands or claim SWIG load time equals CLI startup. Saved copper
must be compared with the independent CLI acceptance before using these results.
"""
from pathlib import Path
import sys,json,shutil
from jlc2kicad_tool.native.backend import _local_environment
from jlc2kicad_tool.native.precision import prepare_profile
from jlc2kicad_tool.native.process_runner import run_process

WORKER=r'''
import os,sys,time,json,wx
from pathlib import Path
app=wx.App(False);app.SetAssertMode(wx.APP_ASSERT_SUPPRESS);wx.Log.SetActiveTarget(wx.LogStderr())
import pcbnew
assert pcbnew.Version()=='10.0.6'
stats={'version':pcbnew.Version(),'scope':'stock SWIG LoadBoard including project/rule initialization; Fill; SaveBoard'}
def measured(label,fn):
    wall=time.perf_counter();cpu=time.process_time();result=fn()
    stats[label]={'wall_seconds':time.perf_counter()-wall,'cpu_seconds':time.process_time()-cpu}
    Path(sys.argv[3]).write_text(json.dumps(stats,indent=2),encoding='utf8')
    return result
board=measured('load_and_rule_initialization',lambda:pcbnew.LoadBoard(sys.argv[1]))
assert board
filler=pcbnew.ZONE_FILLER(board)
stats['fill_return']=measured('refill',lambda:filler.Fill(board.Zones()))
measured('save',lambda:pcbnew.SaveBoard(sys.argv[2],board))
Path(sys.argv[3]).write_text(json.dumps(stats,indent=2),encoding='utf8')
os._exit(0)
'''
project=Path(sys.argv[1]).resolve();root=Path(sys.argv[2]).resolve();cli=Path(sys.argv[3]).resolve()
root.mkdir(parents=True,exist_ok=False)
copy=root/'input';shutil.copytree(project,copy,ignore=shutil.ignore_patterns('.kicad*runtime','backups','*.lck'))
runtime=prepare_profile(root/'runtime',maximum_threads=1);python=cli.with_name('python.exe')
environment=_local_environment(runtime,python)
for name in ('PYTHONPATH','PYTHONHOME'):environment.pop(name,None)
worker=root/'worker.py';worker.write_text(WORKER,encoding='utf8')
result=run_process([str(python),'-I','-B','-X','utf8',str(worker),str(copy/'project.kicad_pcb'),
    str(root/'saved.kicad_pcb'),str(root/'stages.json')],cwd=copy,env=environment,timeout=1800,measure=True,capture_output=True)
(root/'stderr.txt').write_bytes(result.stderr or b'')
(root/'process.json').write_text(json.dumps(dict(metrics=result.metrics,returncode=result.returncode),indent=2))
assert result.returncode==0,(result.returncode,result.stderr)
print((root/'stages.json').read_text(),flush=True)
