"""Capture stock boundary expression properties and its save normalization."""
from pathlib import Path
from tempfile import TemporaryDirectory
import json,subprocess

from ...kicad.kicad_document import nodes,read,value,write
from ...native.backend import _local_environment
from ...source.epro2 import Epro2Error


SCRIPT=r'''
from pathlib import Path
import json,os,sys,wx
app=wx.App(False);app.SetAssertMode(wx.APP_ASSERT_SUPPRESS);wx.Log.SetActiveTarget(wx.LogStderr())
import pcbnew
if pcbnew.Version()!='10.0.6':raise ValueError(pcbnew.Version())
board=pcbnew.LoadBoard(sys.argv[1]);result={}
layers={pcbnew.Edge_Cuts:'Edge.Cuts',pcbnew.Margin:'Margin',pcbnew.F_CrtYd:'F.CrtYd'}
for step in ('loaded','reopened'):
    if step=='reopened':
        pcbnew.SaveBoard(sys.argv[2],board);board=pcbnew.LoadBoard(sys.argv[2])
    rows={}
    for item in board.GetDrawings():
        if not isinstance(item,pcbnew.PCB_SHAPE) or item.GetLayer() not in layers:raise ValueError('unexpected boundary graphic')
        if item.GetShape() not in (pcbnew.SHAPE_T_SEGMENT,pcbnew.SHAPE_T_ARC):raise ValueError('unexpected boundary shape')
        row={'shape':'Arc' if item.GetShape()==pcbnew.SHAPE_T_ARC else 'Segment',
             'start':[item.GetStart().x,item.GetStart().y],'end':[item.GetEnd().x,item.GetEnd().y],
             'width':item.GetWidth(),'layer':layers[item.GetLayer()]}
        if row['shape']=='Arc':row['position']=[item.GetPosition().x,item.GetPosition().y]
        rows[item.m_Uuid.AsString()]=row
    result[step]=rows
Path(sys.argv[3]).write_text(json.dumps(result),encoding='utf8')
os._exit(0)
'''


def capture(board,keys,cli,work):
    python=Path(cli).with_name('python.exe');Path(work).mkdir(parents=True,exist_ok=True)
    minimal=[n for n in board if not isinstance(n,list) or str(n[0]) in
             ('version','generator','general','paper','layers','setup') or value(n,'uuid') in keys]
    with TemporaryDirectory(dir=work) as tmp:
        stage=Path(tmp).resolve();write(stage/'before.kicad_pcb',minimal)
        env=_local_environment(stage/'profile',python)
        for name in ('PYTHONPATH','PYTHONHOME'):env.pop(name,None)
        try:
            result=subprocess.run([str(python),'-B','-X','utf8','-c',SCRIPT,
                str(stage/'before.kicad_pcb'),str(stage/'after.kicad_pcb'),str(stage/'properties.json')],
                cwd=stage,env=env,capture_output=True,check=True,timeout=120)
            properties=json.loads((stage/'properties.json').read_bytes())
            normalized=read(stage/'after.kicad_pcb')
        except (OSError,ValueError,subprocess.SubprocessError) as error:
            raise Epro2Error(f'cannot verify stock boundary properties: {error} {getattr(error,"stderr",b"")[-1200:]!r}') from error
    if any(set(properties.get(step,{}))!=set(keys) for step in ('loaded','reopened')):
        raise Epro2Error('stock boundary property inventory changed')
    return properties,{value(n,'uuid'):n for kind in ('gr_line','gr_arc') for n in nodes(normalized,kind)}


def expression(row):
    parts=["A.Type == 'Graphic'",f"A.Shape == '{row['shape']}'",f"A.Layer == '{row['layer']}'",
           f"A.Line_Width == {row['width']/1e6:.6f}mm"]
    orders=[(row['start'],row['end'])]
    if row['shape']=='Segment':orders.append((row['end'],row['start']))
    endpoints=[' && '.join(f'A.{label}_{axis} == {n/1e6:.6f}mm' for label,point in (('Start',a),('End',b))
                          for axis,n in zip(('X','Y'),point)) for a,b in orders]
    parts.append('((' + ') || ('.join(endpoints) + '))')
    if row['shape']=='Arc':
        # Arc.Angle is not an established numeric DRC property in 10.0.6.
        # Ordered endpoints plus the native center distinguish the curve,
        # including the complementary major arc, without relying on it.
        parts.extend(f'A.Position_{axis} == {n/1e6:.6f}mm' for axis,n in zip(('X','Y'),row['position']))
    return ' && '.join(parts)
