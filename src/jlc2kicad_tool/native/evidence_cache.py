"""Opt-in content-addressed evidence for closed, portable direct-write projects.

Only complete native DRC invocations are reusable. Conversion and semantic
audits always run. A hit is labelled old evidence, never a fresh measurement.
"""
from pathlib import Path
import hashlib,json,os,platform,shutil,tempfile,time

SCHEMA=2
class CacheIneligible(ValueError):pass

def digest(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda:stream.read(1024*1024),b''):h.update(block)
    return h.hexdigest()

def encoded(value):return json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode('utf8')

def tree(root,exclude=()):
    root=Path(root).resolve(strict=True);result={}
    for folder,dirs,files in os.walk(root,followlinks=False):
        dirs[:]=sorted(d for d in dirs if (Path(folder)/d).relative_to(root).as_posix() not in exclude)
        for name in [*dirs,*sorted(files)]:
            path=Path(folder)/name
            if path.is_symlink() or (hasattr(path,'is_junction') and path.is_junction()):raise CacheIneligible('external link in dependency tree')
            if name in files:result[path.relative_to(root).as_posix()]=digest(path)
    return result

def project_inputs(project):
    from ..verify.epro2_readback import libraries,project_file
    from ..project.project_files import design_assets
    from ..kicad.kicad_document import read,nodes,prop
    from ..source.epro2_design import LIBRARY
    from ..kicad.kicad_document import value
    project=Path(project).resolve();libraries(project)
    pending=['project.kicad_sch'];visited=set()
    while pending:
        name=pending.pop()
        if name in visited:continue
        path=project_file(project,name);visited.add(name)
        document=read(path)
        if any(not str(value(s,'lib_id')).startswith(LIBRARY+':') for s in nodes(document,'symbol')):
            raise CacheIneligible('schematic uses a non-project library')
        pending.extend(prop(s,'Sheetfile') for s in nodes(document,'sheet'))
    board=read(project_file(project,'project.kicad_pcb'))
    if any(not str(fp[1]).startswith(LIBRARY+':') for fp in nodes(board,'footprint')):
        raise CacheIneligible('PCB uses a non-project footprint library')
    files=design_assets(project)
    for name in ('project.kicad_pcb','project.kicad_pro','project.kicad_dru','fp-lib-table','sym-lib-table',*visited):
        files[name]=project_file(project,name)
    # Strictly scoped to the converter's self-contained library layout.
    for path in files.values():
        if path.is_symlink() or not path.resolve().is_relative_to(project):raise CacheIneligible('external design dependency')
    return {name:digest(path) for name,path in sorted(files.items())}

def options(arguments):
    if arguments[:2]!=['pcb','drc'] or arguments[-1]!='project.kicad_pcb':raise CacheIneligible('not a supported DRC invocation')
    allowed={'--severity-all','--all-track-errors','--schematic-parity','--refill-zones','--save-board'}
    result=[];output=None;i=2
    while i<len(arguments)-1:
        arg=arguments[i]
        if arg in allowed:result.append(arg);i+=1
        elif arg=='--format' and arguments[i+1]=='json':result.extend((arg,'json'));i+=2
        elif arg=='-o' and output is None:output=Path(arguments[i+1]);i+=2
        else:raise CacheIneligible('unsupported DRC parameter')
    if output is None or '--format' not in result or '--severity-all' not in result:raise CacheIneligible('incomplete DRC parameters')
    return result,output

def fingerprint(cli,arguments,project,runtime):
    from .backend import _local_environment
    cli=Path(cli).resolve();project=Path(project).resolve();runtime=Path(runtime).resolve()
    args,output=options(arguments);environment=_local_environment(runtime,cli)
    normalized={}
    for k,v in environment.items():
        for p,label in ((str(runtime),'<profile>'),(str(project),'<project>'),(str(cli.parent.parent),'<runtime>')):
            v=v.replace(p,label)
        normalized[k]=v
    config=tree(runtime/'kicad-config')
    common=runtime/'kicad-config/10.0/kicad_common.json'
    if common.is_file():
        settings=json.loads(common.read_bytes());working=settings.get('system',{}).get('working_dir')
        # KiCad persists the invocation's cwd. Moving a closed project changes
        # this incidental absolute path, not its configuration or resolution.
        if isinstance(working,str) and os.path.normcase(working)==os.path.normcase(str(project)):
            settings['system']['working_dir']='<project>'
            config['10.0/kicad_common.json']=hashlib.sha256(encoded(settings)).hexdigest()
    from .font_dependencies import dependencies
    fonts=dependencies(cli,environment,runtime,project)
    design=project_inputs(project)
    # These are optional user design libraries / examples, never DRC runtime
    # modules. Closed local-library references above are a mandatory precondition.
    unused=('share/kicad/3dmodels','share/kicad/footprints','share/kicad/symbols','share/kicad/demos','share/doc')
    return dict(schema=SCHEMA,design=design,native_runtime=tree(cli.parent.parent,exclude=unused),
        runtime_excluded_unused_design_assets=list(unused),
        executable=cli.relative_to(cli.parent.parent).as_posix(),native_config=config,
        font_dependencies=fonts,system=platform.platform(),arguments=args,
        environment_sha256=hashlib.sha256(encoded(normalized)).hexdigest())


class NativeEvidenceCache:
    def __init__(self,root):self.root=Path(root).resolve();self.root.mkdir(parents=True,exist_ok=True)

    def execute(self,cli,arguments,project,runtime,timeout,run):
        from .backend import CommandResult
        started=time.monotonic()
        try:spec=fingerprint(cli,arguments,project,runtime);_,output=options(arguments)
        except (CacheIneligible,ValueError,OSError) as e:
            result=run(cli,arguments,project,runtime,timeout)
            result.evidence_cache=dict(status='bypass',reason=str(e));return result
        fingerprint_seconds=time.monotonic()-started
        key=hashlib.sha256(encoded(spec)).hexdigest();entry=self.root/key
        try:
            manifest=json.loads((entry/'manifest.json').read_bytes())
            if manifest['key']!=key or encoded(manifest['inputs'])!=encoded(spec):raise ValueError('cache input mismatch')
            expected={'drc.json'}|({'project.kicad_pcb'} if '--save-board' in arguments else set())
            if not isinstance(manifest['artifacts'],dict) or set(manifest['artifacts'])!=expected:raise ValueError('unexpected cache artifact list')
            if any(digest(entry/name)!=sha for name,sha in manifest['artifacts'].items()):raise ValueError('corrupt cache artifact')
            result=manifest['command']
            if result['exit_code']!=0:raise ValueError('failed command is not reusable')
            output.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(entry/'drc.json',output)
            if '--save-board' in arguments:shutil.copy2(entry/'project.kicad_pcb',Path(project)/'project.kicad_pcb')
            command=CommandResult([str(cli),*arguments],0,result['stdout'],result['stderr'],None)
            command.evidence_cache=dict(status='hit',key=key,original_metrics=result.get('metrics'),
                source_manifest=str(entry/'manifest.json'),measurement='reused evidence; no native process ran',
                fingerprint_seconds=fingerprint_seconds,cache_wall_seconds=time.monotonic()-started)
            return command
        except (OSError,ValueError,KeyError,TypeError):pass
        result=run(cli,arguments,project,runtime,timeout)
        result.evidence_cache=dict(status='miss',key=key,fingerprint_seconds=fingerprint_seconds)
        if result.exit_code or not output.is_file():return result
        raw=json.loads(output.read_bytes())
        if not all(isinstance(raw.get(k),list) for k in ('violations','unconnected_items','schematic_parity')):return result
        after=fingerprint(cli,arguments,project,runtime)
        a={**spec,'design':{**spec['design']}};b={**after,'design':{**after['design']}}
        if '--save-board' in arguments:
            a['design'].pop('project.kicad_pcb');b['design'].pop('project.kicad_pcb')
        if a!=b:
            result.evidence_cache['store']='declined: dependencies changed during native run';return result
        # A corrupt pre-existing entry is ignored, never overwritten in place.
        if entry.exists():
            result.evidence_cache['store']='declined: existing invalid entry';return result
        with tempfile.TemporaryDirectory(prefix='.pending-',dir=self.root) as staging:
            stage=Path(staging);shutil.copy2(output,stage/'drc.json')
            artifacts={'drc.json':digest(stage/'drc.json')}
            if '--save-board' in arguments:
                shutil.copy2(Path(project)/'project.kicad_pcb',stage/'project.kicad_pcb')
                artifacts['project.kicad_pcb']=digest(stage/'project.kicad_pcb')
            manifest=dict(key=key,inputs=spec,artifacts=artifacts,command=result.to_dict())
            (stage/'manifest.json').write_bytes(encoded(manifest))
            # Publish a complete immutable directory atomically on Windows.
            try:stage.rename(entry)
            except FileExistsError:result.evidence_cache['store']='declined: another writer';return result
        result.evidence_cache['store']='stored';return result
