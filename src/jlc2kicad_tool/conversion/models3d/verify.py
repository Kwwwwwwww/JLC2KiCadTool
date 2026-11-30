"""Portable model dependency closure and native serialization signatures."""
from hashlib import sha256
from pathlib import Path,PurePosixPath
from ...kicad.kicad_document import nodes,one,read,value
from .core import Unsupported

def model_records(node, project, *, decimals=6):
    records=[]
    for model in nodes(node,'model'):
        name=model[1]
        if not isinstance(name,str) or not name.startswith('${KIPRJMOD}/models/'):
            raise Unsupported('3D model must use a project-relative models/ asset')
        rel=PurePosixPath(name[len('${KIPRJMOD}/'):])
        if rel.is_absolute() or '..' in rel.parts or '\\' in name or ':' in str(rel):raise Unsupported('3D model path escapes project')
        path=(project/str(rel)).resolve(strict=True)
        if not path.is_relative_to(project.resolve()) or not path.is_file():raise Unsupported('Missing/local 3D model asset')
        transforms=[]
        for key in ('offset','scale','rotate'):
            axis=one(one(model,key) or [],'xyz')
            if axis is None or len(axis)!=4:raise Unsupported('Invalid 3D transform')
            transforms.append(tuple(round(float(v), decimals) for v in axis[1:]))
        records.append((name,sha256(path.read_bytes()).hexdigest(),tuple(transforms)))
    return sorted(records)

def signature(project, *, library_folder=None, decimals=6):
    project=Path(project);board=read(project/'project.kicad_pcb')
    result={'board':{value(fp,'uuid'):model_records(fp,project,decimals=decimals) for fp in nodes(board,'footprint')},'library':{}}
    files=(Path(library_folder).glob('*.kicad_mod') if library_folder else project.glob('*.pretty/*.kicad_mod'))
    for path in files:result['library'][path.name]=model_records(read(path),project,decimals=decimals)
    return result
