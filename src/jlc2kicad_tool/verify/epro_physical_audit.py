# 只读审计源记录、飞针数据和 KiCad 板上的物理几何。
"""Read-only source/manufacturing audits; never repair physical geometry here."""
from collections import defaultdict,Counter
import math,json
from zipfile import ZipFile
from shapely.geometry import LineString
from ..kicad.kicad_document import nodes,one,value,prop,read
from ..conversion.repair.epro_regions import registration

# 提取焊盘的板上坐标、层、网络、孔和形状，供多个审计步骤共用。
def pad_details(fp,pad):
    at=one(fp,'at');pa=one(pad,'at');angle=math.radians(at[3] if len(at)>3 else 0)
    x=at[1]+pa[1]*math.cos(angle)+pa[2]*math.sin(angle)
    y=at[2]-pa[1]*math.sin(angle)+pa[2]*math.cos(angle)
    drill=one(pad,'drill');size=one(pad,'size')
    if drill:
        d=[float(v) for v in drill[1:] if isinstance(v,(int,float))]
        if len(d)==1:d*=2
        if len(d)!=2:raise ValueError('unsupported_drill')
    else:d=[0,0]
    effective_size=list(size[1:]);size_basis='pad.size'
    if str(pad[3])=='custom':
        primitives=one(pad,'primitives');pts=[]
        if not primitives:raise ValueError('custom_pad_primitives_missing')
        for g in primitives[1:]:
            if str(g[0])!='gr_poly' or value(g,'width',0)!=0 or str(value(g,'fill'))!='yes':raise ValueError('custom_pad_extent_unverified')
            poly=one(g,'pts')
            if not poly or any(str(p[0])!='xy' for p in poly[1:]):raise ValueError('custom_pad_curved_extent_unverified')
            pts.extend(p[1:] for p in poly[1:])
        effective_size=[max(p[i] for p in pts)-min(p[i] for p in pts) for i in (0,1)];size_basis='custom primitive union bounds; anchor excluded'
    return dict(uuid=str(value(pad,'uuid')),reference=prop(fp,'Reference'),number=str(pad[1]),
        position=[x,y],size=effective_size,size_basis=size_basis,drill=d,net=str(value(pad,'net')),
        layers=list(one(pad,'layers')[1:]),shape=str(pad[3]),angle=pa[3] if len(pa)>3 else 0)

# 按网络、宽度和配准后的端点匹配源走线，要求唯一结果。
def track_source_match(track,rows,shift,renames=None):
    renames=renames or {};a=one(track,'start')[1:];b=one(track,'end')[1:];layer=value(track,'layer');hits=[]
    for r in rows:
        if r[0]!='LINE' or len(r)<10:continue
        target={1:'F.Cu',2:'B.Cu',**{n:'In'+str(n-14)+'.Cu' for n in range(15,45)}}.get(r[4])
        if target!=layer or renames.get(r[3],r[3])!=value(track,'net'):continue
        if abs(float(value(track,'width'))-r[9]*.0254)>.000251:continue
        p=[r[5]*.0254+shift[0],-r[6]*.0254+shift[1]];q=[r[7]*.0254+shift[0],-r[8]*.0254+shift[1]]
        err=min(max(max(abs(u-v) for u,v in zip(a,p)),max(abs(u-v) for u,v in zip(b,q))),
                max(max(abs(u-v) for u,v in zip(a,q)),max(abs(u-v) for u,v in zip(b,p))))
        if err<=.000251:hits.append(dict(source_record=r,start_mm=p,end_mm=q,width_mm=r[9]*.0254,rounding_error_mm=err))
    if len(hits)!=1:raise ValueError('source_LINE_not_unique_within_500nm_rounding')
    return hits[0]

# 要求飞针数据使用已验证的 mil 单位，配准后对照源引脚和目标焊盘。
def flying_probe_audit(archive,rows,board,renames=None):
    renames=renames or {}
    with ZipFile(archive) as z:
        names=[n for n in z.namelist() if n.endswith('FlyingProbeTesting.json')]
        if len(names)!=1:raise ValueError('flying_probe_file_not_unique')
        data=json.loads(z.read(names[0]))
    if data.get('lengthUnit')!='mil':raise ValueError('flying_probe_units_unverified')
    pins=[dict(zip(data['pins']['fields'],r)) for r in data['pins']['rows']]
    shift=registration(rows,board);pads=[pad_details(f,p) for f in nodes(board,'footprint') for p in nodes(f,'pad')]
    comparisons=[]
    for p in pins:
        xy=[p['PIN_X']*.0254+shift[0],-p['PIN_Y']*.0254+shift[1]]
        candidates=[q for q in pads if math.dist(q['position'],xy)<=.001]
        # Duplicate manufacturing rows / PAD aliases are retained, not falsely
        # counted as different physical pads. Multiple colocated pads stay ambiguous.
        e={'source':p,'expected_position_mm':xy,'target_candidates':candidates,'status':'unresolved'}
        if len(candidates)==1:
            q=candidates[0];size=[p['PAD_SIZEX']*.0254,p['PAD_SIZEY']*.0254]
            holes=[p['HOLE_SIZE']*.0254,p['HOLE_LEN']*.0254]
            delta=(q['angle']-p['PAD_ANGLE'])%180
            if abs(delta-90)<.001:size.reverse()
            differences=[]
            for field,left,right in [('size',q['size'],size),('drill',sorted(q['drill']),sorted(holes))]:
                if max(abs(a-b) for a,b in zip(left,right))>.001:differences.append({'field':field,'target_mm':left,'source_mm':right})
            if q['net']!=renames.get(p['NET_NAME'],p['NET_NAME']):differences.append({'field':'net','source':p['NET_NAME'],'target':q['net']})
            e.update(status='mismatch' if differences else 'matched',differences=differences,
                position_error_mm=math.dist(q['position'],xy),target_uuid=q['uuid'])
        else:e['reason']='position_match_missing_or_ambiguous'
        comparisons.append(e)
    from ..kicad.net_partitions import compare_net_partitions
    left=defaultdict(list);right=defaultdict(list)
    for e in comparisons:
        pin=e['source'];identity=[pin['PIN_NAME'],str(pin['PIN_NO'])]
        left[pin['NET_NAME']].append(identity)
        if e.get('target_uuid'):
            q=e['target_candidates'][0]
            right[q['net'] or ('isolated',q['uuid'])].append(identity)
    partitions=compare_net_partitions([{'pins':p} for p in left.values()],[{'pins':p} for p in right.values()])
    return dict(schema='jlc2kicad-flying-probe/v1',registration_mm=shift,position_tolerance_mm=.001,
        source_pin_count=len(pins),source_net_count=len({p['NET_NAME'] for p in pins}),
        counts=dict(Counter(c['status'] for c in comparisons)),pins=comparisons,assigned_net_partition_differences=partitions,
        connectivity={'status':'pending','reason':'label/name comparison is not a physical copper connectivity computation'})

# 对 DRC 违规、未连接项和原理图一致性发现尝试归因，并保留原始发现。
def classify_source_errors(rows,board,drc,flying,renames=None,*,policy=None):
    from .epro_acceptance import policy_proof
    shift=registration(rows,board);segments={str(value(s,'uuid')):s for s in nodes(board,'segment')}
    pads={p['uuid']:p for f in nodes(board,'footprint') for p in [pad_details(f,x) for x in nodes(f,'pad')]}
    default=[r for r in rows if r[0]=='RULE' and str(r[1])=='1' and r[3]==1]
    threshold=default[0][4][1][0][0]*.0254 if len(default)==1 else None
    result=[]
    for category in ('violations','unconnected_items','schematic_parity'):
        for v in drc.get(category,[]):
            e={'category':category,'violation':v,'classification':'UNRESOLVED','reason':'no source proof assigned yet'}
            ids=[i['uuid'] for i in v.get('items',[])]
            try:
                if v['type']=='clearance' and len(ids)==2 and all(u in segments for u in ids):
                    pair=[track_source_match(segments[u],rows,shift,renames) for u in ids]
                    gap=LineString([pair[0]['start_mm'],pair[0]['end_mm']]).distance(LineString([pair[1]['start_mm'],pair[1]['end_mm']]))-sum(p['width_mm']/2 for p in pair)
                    if threshold is not None and gap<threshold:
                        e.update(classification='RULE_ALIGNED',additional_classifications=['等待源 DRC'],reason='Source LINE clearance itself is below source track/track rule',
                            evidence=dict(source_lines=pair,source_clearance_mm=gap,source_rule_mm=threshold,source_rule=default[0]))
                elif v['type']=='annular_width' and len(ids)==1 and ids[0] in pads:
                    matches=[p for p in flying['pins'] if p.get('target_uuid')==ids[0] and p['status']=='matched']
                    equal=[p for p in matches if p['source']['PAD_SIZEX']==p['source']['PAD_SIZEY']==p['source']['HOLE_SIZE']==p['source']['HOLE_LEN']>0]
                    if equal and policy:
                        proof=policy_proof(policy,v,'manufacturing_pad_diameter_equals_drill',
                            {'flying_probe_rows':[p['source'] for p in equal],'target_pad':pads[ids[0]]})
                        if proof:e.update(proof)
            except (ValueError,KeyError,IndexError,TypeError) as exc:e['reason']=str(exc)
            result.append(e)
    return result
