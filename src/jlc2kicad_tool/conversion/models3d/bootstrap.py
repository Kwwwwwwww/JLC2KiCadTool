"""Optional CAD backend, loaded only when STEP binding is requested."""
import os,sys
from pathlib import Path
from ...settings import TOOL_ROOT
_dll_dirs=[]
vendor=Path(os.environ.get('JLC2KICAD_CAD_RUNTIME',str(TOOL_ROOT.parent/'runtime/step3d'))).resolve()
if vendor.is_dir():
    sys.path.insert(0,str(vendor))
    if hasattr(os,'add_dll_directory'):
        for folder in sorted({p.parent for p in vendor.rglob('*.dll')}):
            _dll_dirs.append(os.add_dll_directory(str(folder)))
