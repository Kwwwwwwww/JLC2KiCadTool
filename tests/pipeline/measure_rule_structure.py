"""Isolated cost controls, never acceptance: fixed geometry/bounds, vary conditions.

Usage: python measure_rule_structure.py OUTPUT CLI
Native provider timings include geometry AND matching; paired differences are
cost proxies, not profiler attribution. Constant-area controls are diagnostic only.
"""
from copy import deepcopy
from pathlib import Path
import json,sys,statistics
from test_matrix_ir_native import fixture
from jlc2kicad_tool.conversion.rules.matrix_ir import compile_matrices
from jlc2kicad_tool.conversion.rules.epro2_emit import render_rules
from jlc2kicad_tool.kicad.kicad_document import nodes,one,write
from jlc2kicad_tool.source.epro2_design import expr,uid
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner

root=Path(sys.argv[1]).resolve();root.mkdir(parents=True,exist_ok=False)
cli=Path(sys.argv[2]).resolve();board,original=fixture()
board[:]=[x for x in board if not isinstance(x,list) or str(x[0])!='segment']
one(one(board,'gr_rect'),'end')[1:]=[1000,1000]
object_count=2400
for i in range(object_count):
    x=50+(i//40)*4;y=50+(i%40)*.4
    board.append(expr('segment',expr('start',x,y),expr('end',x+2,y),expr('width',.2),expr('layer','F.Cu'),
        expr('net',f'N{i}'),expr('uuid',uid('cost-probe','track',str(i)))))
original.rules=[original.rules[0]]+[
    {**deepcopy(r),'name':r['name']+f' interval-copy-{i}'} for i in range(8) for r in original.rules[1:]]
compiled=deepcopy(original);proof=compile_matrices(compiled)
assert proof['removed_rules']>200
results={};reference=None
for label,plan,constant in [('expanded-area',original,False),('compiled-area',compiled,False),
                           ('expanded-constant',original,True),('compiled-constant',compiled,True),
                           ('sparse-geometry',compiled,True)]:
    project=root/label;project.mkdir();p=deepcopy(plan)
    if constant:
        for r in p.rules:
            if r.get('condition'):
                r['condition']=r['condition'].replace("A.intersectsArea('scope')",'1 == 0').replace("B.intersectsArea('scope')",'1 == 0')
    geometry=deepcopy(board)
    if label=='sparse-geometry':
        for i,track in enumerate(nodes(geometry,'segment')):
            x=30+(i//20)*8;y=30+(i%20)*5
            one(track,'start')[1:]=[x,y];one(track,'end')[1:]=[x+2,y]
    write(project/'project.kicad_pcb',geometry)
    (project/'project.kicad_pro').write_text(json.dumps({'board':{'design_settings':{'rules':{'min_clearance':.05}}}}))
    (project/'project.kicad_dru').write_text(render_rules(p),encoding='utf8')
    runner=KiCadRunner(cli,root/(label+'-work'));runs=[]
    for i in range(3):
        raw=runner.drc(project,str(i),parity=False)
        canonical={k:sorted(json.dumps(v,sort_keys=True) for v in raw.get(k,[])) for k in ('violations','unconnected_items')}
        if reference is None:reference=canonical
        if label!='sparse-geometry':
            assert reference==canonical,(label,i,'diagnostic altered findings')
        else:
            from collections import Counter
            # Positions and display witnesses necessarily move in this control.
            signature=lambda d:Counter((r['type'],r['severity']) for r in d.get('violations',[]))
            old=json.loads((root/'compiled-constant-work/drc/0.json').read_bytes())
            assert signature(old)==signature(raw),(label,i,'geometry control changed violation classes')
        payload=json.loads((runner.commands/f'{i}.json').read_bytes());runs.append(payload['metrics'])
    results[label]=dict(rules=len(p.rules),runs=runs,median_wall=statistics.median(m['wall_seconds'] for m in runs),
        median_clearance=statistics.median(next(s['wall_seconds'] for s in m['drc_timing']['providers'] if s['provider']=='clearance') for m in runs))
    (root/'results.json').write_text(json.dumps(dict(diagnostic_only=True,object_count=object_count,
        caveat='constant-area controls valid only for these synthetic objects outside the area; no production rule disabled',results=results),indent=2))
    print(label,results[label]['median_wall'],results[label]['median_clearance'],flush=True)
