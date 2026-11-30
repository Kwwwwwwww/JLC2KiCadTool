"""Add verified default models to project footprint libraries, independently of PCB instances.

Only a single declared source model configuration per library footprint is
supported. A verified existing instance supplies the default; its geometry is
never averaged or altered. Per-instance PCB models remain unchanged.
"""
from __future__ import annotations
import argparse
from collections import defaultdict
from copy import deepcopy
import json
import math
from pathlib import Path
import shutil
import sexpdata
from .core import Unsupported, sha256


def nodes(node, tag):
    return [n for n in node if isinstance(n,list) and n and str(n[0])==tag]


def one(node, tag):
    found=nodes(node,tag)
    if len(found)!=1:raise Unsupported(f'expected one {tag}, found {len(found)}')
    return found[0]


def strip_models(node):
    return [n for n in node if not (isinstance(n,list) and n and str(n[0])=='model')]


def model_numbers(node, field):
    row=one(node,field)
    xyz=one(row,'xyz')
    if len(xyz)!=4 or any(type(v) not in (int,float) or not math.isfinite(v) for v in xyz[1:]):
        raise Unsupported(f'invalid model {field}')
    return xyz[1:]


def model_equal(a,b,tolerance=1e-7):
    if str(a[1])!=str(b[1]):return False
    def extras(node):
        return [n for n in node[2:] if not (isinstance(n,list) and n and str(n[0]) in ('offset','rotate','scale'))]
    if extras(a)!=extras(b):return False
    return all(abs(x-y)<=tolerance for k in ('offset','rotate','scale') for x,y in zip(model_numbers(a,k),model_numbers(b,k)))


def report_model(binding):
    m=binding['model'];S=sexpdata.Symbol
    return [S('model'),m['path']]+[[S(k),[S('xyz'),*m[k]]] for k in ('offset','scale','rotate')]


def declared_config(component):
    raw=component['raw'];attrs=raw['attributes']
    if not attrs.get('3D Model') or not attrs.get('3D Model Transform') or not raw.get('footprint_uuid'):
        raise Unsupported('missing source model configuration')
    try:values=tuple(float(v) for v in attrs['3D Model Transform'].split(','))
    except (ValueError,AttributeError):raise Unsupported('invalid source model configuration')
    if len(values)!=9 or not all(math.isfinite(v) for v in values):raise Unsupported('invalid source transform')
    return raw['footprint_uuid'],attrs['3D Model'],values


def choose_default(candidates, max_offset_delta_mm=0.001):
    """Sharing guard: same source configuration, geometry audit and orientation.

    The 1 um limit is a generic acceptance threshold for library-default sharing,
    not a coordinate correction. Report every measured difference and preserve
    the board's exact per-instance models.
    """
    if not candidates:raise Unsupported('no verified model candidate')
    if len({declared_config(c['source']) for c in candidates})!=1:
        raise Unsupported('conflicting source model configurations require separate library variants')
    selected=min(candidates,key=lambda c:c['binding']['target_uuid'])
    sm=selected['model'];ss=selected['stats']
    worst=0.
    for c in candidates:
        stats=c['stats']
        if (type(stats.get('solids')) is not int or stats['solids']<=0 or
            type(stats.get('volume_mm3')) not in (int,float) or not math.isfinite(stats['volume_mm3']) or stats['volume_mm3']<=0 or
            len(stats.get('bbox_mm',[]))!=6 or any(type(v) not in (int,float) or not math.isfinite(v) for v in stats['bbox_mm'])):
            raise Unsupported('invalid model geometry evidence')
        for key in ('scale','rotate'):
            if any(abs(a-b)>1e-7 for a,b in zip(model_numbers(sm,key),model_numbers(c['model'],key))):
                raise Unsupported('different model orientation or scale requires a library variant')
        if any(not isinstance(n,list) or not n or str(n[0]) not in ('offset','rotate','scale') for n in c['model'][2:]):
            raise Unsupported('unsupported model visibility or other property')
        delta=math.dist(model_numbers(sm,'offset'),model_numbers(c['model'],'offset'))
        worst=max(worst,delta)
        if delta>max_offset_delta_mm:
            raise Unsupported('model local offsets differ beyond the library sharing tolerance')
        if ss['solids']!=stats['solids'] or abs(ss['volume_mm3']-stats['volume_mm3'])>max(1e-7,abs(ss['volume_mm3'])*1e-9):
            raise Unsupported('model geometry audit conflict')
        if len(ss['bbox_mm'])!=6 or len(stats['bbox_mm'])!=6 or any(abs(a-b)>1e-7 for a,b in zip(ss['bbox_mm'],stats['bbox_mm'])):
            raise Unsupported('model local bounds conflict')
    return selected,worst


def insert_library_model(text,model):
    original=sexpdata.loads(text)
    if str(original[0])!='footprint':raise Unsupported('library file is not a footprint')
    existing=nodes(original,'model')
    if existing:
        if len(existing)==1 and model_equal(existing[0],model):return text,False
        raise Unsupported('existing library model conflicts; no overwrite performed')
    clean=text.rstrip()
    if not clean.endswith(')'):raise Unsupported('unsupported trailing library content')
    model_text='(model '+json.dumps(str(model[1]))+'\n'+''.join(
        '\t\t('+k+' (xyz '+' '.join(f'{v:.9f}' for v in model_numbers(model,k))+'))\n'
        for k in ('offset','scale','rotate'))+'\t)'
    result=clean[:-1]+'\n\t'+model_text+'\n)\n'
    if strip_models(sexpdata.loads(result))!=original:
        raise Unsupported('non-model library geometry changed')
    return result,True


def local_libraries(project):
    table=sexpdata.loads((project/'fp-lib-table').read_text(encoding='utf-8-sig'))
    result={}
    for lib in nodes(table,'lib'):
        name=str(one(lib,'name')[1]);uri=str(one(lib,'uri')[1])
        if name in result:raise Unsupported('duplicate footprint library nickname')
        if str(one(lib,'type')[1])!='KiCad' or not uri.startswith('${KIPRJMOD}/'):
            continue
        directory=(project/uri[len('${KIPRJMOD}/'):]).resolve()
        if not directory.is_relative_to(project) or directory.suffix!='.pretty':
            raise Unsupported('library path escapes project or is not .pretty')
        result[name]=directory
    return result


def sync_libraries(project, report, board_path=None):
    project=Path(project).resolve();board_path=Path(board_path or report['output_board']).resolve()
    if board_path.parent!=project:raise Unsupported('board must belong to output project')
    before_board=sha256(board_path)
    before_schematics={p.name:sha256(p) for p in project.glob('*.kicad_sch')}
    board=sexpdata.loads(board_path.read_text(encoding='utf-8-sig'))
    source={c['uid']:c for c in report['source_components']}
    bound={b['target_uuid']:b for b in report['bindings']}
    if len(bound)!=len(report['bindings']):raise Unsupported('duplicate target binding')
    stats={m['sha256']:m['reopened'] for m in report['models']}
    groups=defaultdict(list)
    for fp in nodes(board,'footprint'):
        uid=str(one(fp,'uuid')[1]);groups[str(fp[1])].append((uid,fp))
    libraries=local_libraries(project)
    result={'status':'COMPLETE','entries':[],'diagnostics':[],'no_model_libraries':[],
            'scope':'project footprint library defaults; board instance models retained',
            'sharing_offset_tolerance_mm':0.001,'CROSS_PROJECT_VERIFIED':False}
    pending=[]
    for lib_id,items in sorted(groups.items()):
        evidence={'library_id':lib_id,'instance_uuids':[uid for uid,_ in items]}
        try:
            if not any(uid in bound for uid,_ in items):
                result['no_model_libraries'].append(evidence);continue
            if not all(uid in bound for uid,_ in items):
                raise Unsupported('mixed bound/unbound instances cannot share a library default')
            if lib_id.count(':')!=1:raise Unsupported('ambiguous library identifier')
            nickname,name=lib_id.split(':')
            if nickname not in libraries:raise Unsupported('not a local project library')
            path=(libraries[nickname]/(name+'.kicad_mod')).resolve()
            if path.parent!=libraries[nickname]:raise Unsupported('unsafe footprint name')
            if not path.is_file():raise Unsupported('library footprint file missing')
            candidates=[]
            for uid,fp in items:
                binding=bound[uid];models=nodes(fp,'model')
                if len(models)!=1 or not model_equal(models[0],report_model(binding)):
                    raise Unsupported('PCB model no longer agrees with binding evidence')
                relative=binding['model']['path']
                if not relative.startswith('${KIPRJMOD}/'):raise Unsupported('model is not project-relative')
                model_path=(project/relative[len('${KIPRJMOD}/'):]).resolve()
                if not model_path.is_relative_to(project) or not model_path.is_file():raise Unsupported('model asset missing or outside project')
                if sha256(model_path)!=binding['model_sha256']:raise Unsupported('model asset checksum conflict')
                candidates.append({'binding':binding,'model':models[0],'source':source[binding['source_id']],
                                   'stats':stats[binding['model_sha256']]})
            selected,delta=choose_default(candidates)
            original=path.read_text(encoding='utf-8-sig')
            root=sexpdata.loads(original)
            if str(root[1])!=name:raise Unsupported('library root name does not match identifier')
            text,changed=insert_library_model(original,selected['model'])
            entry={**evidence,'path':str(path.relative_to(project)),'model_path':str(selected['model'][1]),
                   'representative_uuid':selected['binding']['target_uuid'],
                   'max_instance_offset_delta_mm':delta,'updated':changed,
                   'non_model_ast_unchanged':True,'before_sha256':sha256(path)}
            result['entries'].append(entry)
            pending.append((path,text,changed,entry))
        except (Unsupported,KeyError,ValueError) as error:
            result['diagnostics'].append({**evidence,'reason':str(error)})
    # Preflight every group before applying any library write.
    backup_root=project/'validation/library-before-3d'
    for path,text,changed,entry in pending:
        if changed:
            backup=backup_root/path.relative_to(project)
            backup.parent.mkdir(parents=True,exist_ok=True)
            if not backup.exists():shutil.copy2(path,backup)
            if sha256(path)!=entry['before_sha256']:raise Unsupported('library changed during preflight')
            temp=path.with_suffix('.kicad_mod.step3d-tmp')
            if temp.exists():raise Unsupported('stale library temporary file')
            temp.write_text(text,encoding='utf-8',newline='\n');temp.replace(path)
        entry['after_sha256']=sha256(path)
    result['board_unchanged']=sha256(board_path)==before_board
    result['schematics_unchanged']=all(sha256(project/name)==digest for name,digest in before_schematics.items())
    if not result['board_unchanged'] or not result['schematics_unchanged']:raise Unsupported('project changed during library binding')
    result['summary']={'libraries_with_models':len(result['entries']),'updated_files':sum(x['updated'] for x in result['entries']),
                       'covered_board_instances':sum(len(e['instance_uuids']) for e in result['entries']),
                       'libraries_without_models':len(result['no_model_libraries']),'rejected_groups':len(result['diagnostics'])}
    if result['diagnostics']:result['status']='COMPLETE_WITH_REJECTIONS'
    (project/'library-binding-report.json').write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    return result


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('project',type=Path);args=parser.parse_args()
    report=json.loads((args.project/'binding-report.json').read_text(encoding='utf-8'))
    result=sync_libraries(args.project,report)
    print(json.dumps(result['summary'],ensure_ascii=False))
    raise SystemExit(0 if not result['diagnostics'] else 2)
