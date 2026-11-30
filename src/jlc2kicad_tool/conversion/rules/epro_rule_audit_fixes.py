"""Bounded V2 mappings supported by the format specification and source audit.

No project, reference, net name or source object id selects conversion behavior.
Source ids only associate objects. Unknown/asymmetric values reject the plan.
"""
from collections import defaultdict
from copy import deepcopy
from decimal import Decimal
import json
import math
from zipfile import ZipFile
from ...kicad.kicad_document import S, nodes, one, value, prop, read
from .epro_rule_settings import nm, apply_properties


def finite(v):
    if not isinstance(v,(int,float)) or isinstance(v,bool) or not math.isfinite(v):
        raise ValueError('missing_or_nonfinite_source_length')
    return v


def action(obj,kind,field,after,evidence):
    uid=str(value(obj,'uuid'))
    return dict(kind=kind,uuid=uid,**({'pad_uuid':uid} if kind=='pad' else {}),
                field=field,before=deepcopy(one(obj,field)),after=after,evidence=evidence)


def pad_margin_actions(pad,row):
    if len(row)<21:raise ValueError('PAD_margin_fields_missing')
    result=[]
    for indices,field in [((17,18),'solder_mask_margin'),((19,20),'solder_paste_margin')]:
        top,bot=[row[i] for i in indices]
        if top is None and bot is None:continue
        finite(top);finite(bot)
        if top!=bot:raise ValueError('asymmetric_PAD_margin_not_representable')
        evidence=dict(source_record=row,source_fields=list(indices),source_mil=[top,bot],target_mm=nm(top),
            basis='V2.2 PAD fields 17/18 mask, 19/20 paste; equal sides only',verification='SOURCE_SEMANTICS_VERIFIED')
        if field=='solder_paste_margin' and top<0:
            size=one(pad,'size')
            if not size or len(size)!=3 or any(finite(v)<=0 for v in size[1:]):raise ValueError('negative_paste_size_missing')
            if -nm(top)>=max(size[1:])/2:
                if str(pad[3]) not in ('rect','roundrect','circle','oval'):raise ValueError('full_paste_suppression_shape_unverified')
                layers=one(pad,'layers')
                if not layers:raise ValueError('paste_layers_missing')
                after=[x for x in layers if x not in ('F.Paste','B.Paste','*.Paste')]
                evidence['target_representation']='remove paste layers: negative margin fully suppresses supported pad shape'
                if after!=layers:result.append(action(pad,'pad','layers',after,evidence))
                continue
        after=[S(field),nm(top)]
        # Zero-valued local margins have no effective override in KiCad's file
        # model. Keep inheritance only if the board margin is also zero; the
        # caller verifies this separately before accepting a complete plan.
        if one(pad,field)!=after and not (top==0 and one(pad,field) is None):
            result.append(action(pad,'pad',field,after,evidence))
    return result


def source_netclass(rows):
    def default(typ):
        hits=[r[4] for r in rows if r[0]=='RULE' and str(r[1])==typ and r[3]==1]
        if len(hits)!=1:raise ValueError('default_rule_not_unique_'+typ)
        return hits[0]
    track,via,diff=default('3'),default('5'),default('10')
    raw={'track_width':track[2],'via_diameter':finite(via['defRadius'])*2,
         'via_drill':finite(via['defInner'])*2,'diff_pair_width':diff[2],'diff_pair_gap':diff[5]}
    if any(finite(v)<=0 for v in raw.values()):raise ValueError('nonpositive_default_size')
    return {k:nm(v) for k,v in raw.items()}


def pour_actions(rows,board,identities,*,minimum_width_verified=False):
    if not minimum_width_verified:raise ValueError('minimum_width_manufacturing_comparison_required')
    result=[]
    for r in rows:
        if r[0]!='POUR':continue
        if len(r)<12 or len(r[9])!=2 or r[9][0]!='SOLID' or finite(r[9][1])<=0:
            raise ValueError('unverified_POUR_strategy')
        if r[10]!=0:raise ValueError('keep_islands_mapping_not_verified')
        ids=[o['uuid'] for o in identities.get('objects',[]) if o.get('source_identity')=='POUR:'+str(r[1])]
        hits=[z for z in nodes(board,'zone') if str(value(z,'uuid')) in ids]
        if len(ids)!=1 or len(hits)!=1:raise ValueError('POUR_identity_not_unique')
        z=hits[0];e=dict(source_record=r,basis='V2.2 POUR[9] strategy/minimum fineness; [10] keep islands')
        result.append(action(z,'zone','min_thickness',[S('min_thickness'),nm(r[9][1])],e))
        fill=deepcopy(one(z,'fill'))
        if not fill or str(fill[1])!='yes':raise ValueError('zone_fill_missing')
        fill[:]=[x for x in fill if not(isinstance(x,list) and str(x[0]) in ('mode','island_removal_mode'))]
        fill.extend([[S('mode'),S('polygon')],[S('island_removal_mode'),0]])
        result.append(action(z,'zone','fill',fill,e))
    return result


def plan_local_margins(source,rows,board,output,identities,board_margins):
    """Expand footprint PAD definitions using unique source/library association."""
    attrs=defaultdict(dict)
    for r in rows:
        if r[0]=='ATTR' and len(r)>8:attrs[r[3]][r[7]]=r[8]
    byref=defaultdict(list)
    for cid,a in attrs.items():
        if a.get('Footprint'):byref[a.get('Designator')].append((cid,a['Footprint']))
    byid=defaultdict(list)
    for i in identities.get('objects',[]):
        if i.get('kind')=='footprint' and str(i.get('source_identity')).startswith('COMPONENT:'):
            byid[i['uuid']].append(i['source_identity'].split(':',1)[1])
    library_sources=defaultdict(set);fps=nodes(board,'footprint')
    for fp in fps:
        for cid,fid in byref[prop(fp,'Reference')]:library_sources[str(fp[1])].add(fid)
    actions=[];audit=[];files={};lib_actions=defaultdict(dict);library_source_fields={}
    with ZipFile(source) as archive:
        for fp in fps:
            ids=byid[str(value(fp,'uuid'))];ref=prop(fp,'Reference')
            if len(ids)==1 and attrs[ids[0]].get('Footprint'):fid=attrs[ids[0]]['Footprint']
            elif len(byref[ref])==1:fid=byref[ref][0][1]
            elif len(library_sources[str(fp[1])])==1:fid=next(iter(library_sources[str(fp[1])]))
            else:raise ValueError('PAD_source_footprint_not_unique:'+ref)
            records=[json.loads(x) for x in archive.read('FOOTPRINT/'+fid+'.efoo').decode('utf8').splitlines() if x.strip()]
            canvas=[r for r in records if r[0]=='CANVAS']
            if len(canvas)!=1 or value(fp,'layer')!='F.Cu':raise ValueError('PAD_transform_not_verified')
            lib,name=str(fp[1]).split(':',1);path=(output/(lib+'.pretty')/(name+'.kicad_mod')).resolve()
            if not path.is_relative_to(output.resolve()):raise ValueError('library_outside_output')
            if path not in files:files[path]={'path':path,'before':path.read_bytes(),'after':read(path)}
            for r in records:
                if r[0]!='PAD':continue
                xy=((r[6]-canvas[0][1])*.0254,-(r[7]-canvas[0][2])*.0254)
                def match(obj):
                    hits=[p for p in nodes(obj,'pad') if str(p[1])==str(r[5]) and one(p,'at') and
                          all(abs(float(one(p,'at')[i+1])-xy[i])<=.000251 for i in (0,1))]
                    if len(hits)!=1:raise ValueError('PAD_geometry_not_unique:'+ref+':'+str(r[1]))
                    return hits[0]
                p=match(fp);lp=match(files[path]['after']);la=pad_margin_actions(lp,r);pa=pad_margin_actions(p,r)
                source_key=(path,str(value(lp,'uuid')));source_values=r[17:21]
                if source_key in library_source_fields and library_source_fields[source_key]!=source_values:
                    raise ValueError('shared_library_has_conflicting_source_PAD_fields')
                library_source_fields[source_key]=source_values
                for index,field in [(17,'solder_mask_margin'),(19,'solder_paste_margin')]:
                    if r[index]==0 and r[index+1]==0 and board_margins[field]!=0:
                        raise ValueError('zero_local_margin_cannot_override_nonzero_board_margin')
                for a in pa:
                    if a['after'][1]==0 and board_margins[a['field']]!=0:
                        raise ValueError('zero_local_margin_cannot_override_nonzero_board_margin')
                actions.extend(pa)
                for a in la:
                    key=(a['uuid'],a['field'])
                    if key in lib_actions[path] and lib_actions[path][key]['after']!=a['after']:raise ValueError('conflicting_library_PAD_margin')
                    lib_actions[path][key]=a
                audit.append(dict(reference=ref,source_footprint=fid,source_pad=r[1],target_uuid=str(value(p,'uuid')),
                    source_fields=r[17:21],status='mapped' if pa else 'inherit_or_already_equal',target_actions=pa))
    changes=[]
    for path,f in files.items():
        if lib_actions[path]:
            apply_properties(f['after'],list(lib_actions[path].values()));changes.append(f)
    return actions,changes,audit


def stackup_audit(rows,board):
    """Store source detail; full stackup deferred by user, never invent εr/loss."""
    layers=[r for r in rows if r[0]=='LAYER_PHYS']
    if any(len(r)!=7 or r[6]!=1 for r in layers):raise ValueError('layer_phys_active_state_unverified')
    if not layers or len({r[1] for r in layers})!=len(layers):raise ValueError('stackup_missing_or_duplicate_layer')
    if any(finite(r[3])<0 for r in layers):raise ValueError('negative_stackup_thickness')
    thickness=float(sum(Decimal(str(r[3])) for r in layers)*Decimal('.0254'))
    return {'source_records':layers,'source_thickness_mm':thickness,'status':'deferred',
            'board_thickness_status':'mapped','reason':'KiCad 10.0.6 cannot persist undefined dielectric properties; user chose board thickness only',
            'action':action(one(board,'general'),'general','thickness',[S('thickness'),round(thickness,6)],
                {'source_field':'LAYER_PHYS[3] sum','source_scale':'mil','exact_source_mm':thickness,'serialization_resolution_mm':.000001})}
