"""One explicit thread configuration for isolated native execution profiles."""
import json
from pathlib import Path

MANIFEST='native-execution.json'

def threads(value):
    if type(value) is not int or not 1<=value<=64:
        raise ValueError('maximum_threads must be an integer between 1 and 64')
    return value

def configure(runtime,maximum_threads=1):
    runtime=Path(runtime);runtime.mkdir(parents=True,exist_ok=True)
    spec={'schema':1,'maximum_threads':threads(maximum_threads)}
    (runtime/MANIFEST).write_text(json.dumps(spec,sort_keys=True)+'\n',encoding='utf8')
    return spec

def read(runtime):
    path=Path(runtime)/MANIFEST
    if not path.exists():return {'schema':1,'maximum_threads':1}
    spec=json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(spec,dict) or set(spec)!={'schema','maximum_threads'} or type(spec['schema']) is not int or spec['schema']!=1:
        raise ValueError('unsupported native execution configuration')
    threads(spec['maximum_threads']);return spec
