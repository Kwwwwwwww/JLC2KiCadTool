"""Read the stock Fontconfig dependency closure in the native isolated environment.

Fontconfig may rebuild its isolated font cache when it enters its built-in
fallback. Both its effective dependencies and that cache are fingerprinted.
https://fontconfig.pages.freedesktop.org/fontconfig/fontconfig-devel/
"""
from pathlib import Path
import ctypes,json,os,re,subprocess,sys


def probe(binary_directory):
    binary_directory=Path(binary_directory).resolve()
    with os.add_dll_directory(str(binary_directory)):
        lib=ctypes.CDLL(str(binary_directory/'fontconfig-1.dll'))
        lib.FcInitLoadConfig.argtypes=[];lib.FcInitLoadConfig.restype=ctypes.c_void_p
        lib.FcConfigDestroy.argtypes=[ctypes.c_void_p];lib.FcConfigDestroy.restype=None
        lib.FcStrListNext.argtypes=[ctypes.c_void_p];lib.FcStrListNext.restype=ctypes.c_char_p
        lib.FcStrListDone.argtypes=[ctypes.c_void_p];lib.FcStrListDone.restype=None
        lib.FcGetVersion.argtypes=[];lib.FcGetVersion.restype=ctypes.c_int
        lib.FcConfigGetSysRoot.argtypes=[ctypes.c_void_p];lib.FcConfigGetSysRoot.restype=ctypes.c_char_p
        config=lib.FcInitLoadConfig()
        if not config:raise ValueError('Fontconfig configuration failed')
        try:
            if lib.FcConfigGetSysRoot(config):raise ValueError('unverified Fontconfig sysroot')
            result={'version':lib.FcGetVersion()}
            for key,name in (('font_dirs','FcConfigGetFontDirs'),('config_dirs','FcConfigGetConfigDirs'),('config_files','FcConfigGetConfigFiles'),('cache_dirs','FcConfigGetCacheDirs')):
                function=getattr(lib,name);function.argtypes=[ctypes.c_void_p];function.restype=ctypes.c_void_p
                listing=function(config)
                if not listing:raise ValueError('Fontconfig dependency list unavailable')
                values=[]
                try:
                    while True:
                        value=lib.FcStrListNext(listing)
                        if value is None:break
                        values.append(value.decode('utf8'))
                finally:lib.FcStrListDone(listing)
                result[key]=values
            return result
        finally:lib.FcConfigDestroy(config)


def snapshot(raw,roots,*,allow_empty_config=False):
    from .evidence_cache import CacheIneligible,tree,digest
    if (not isinstance(raw,dict) or set(raw)!={'version','font_dirs','config_dirs','config_files','cache_dirs'}
            or type(raw['version']) is not int or raw['version']<=0):
        raise CacheIneligible('invalid Fontconfig dependency manifest')
    result={'version':raw['version']}
    for key in ('font_dirs','config_dirs','config_files','cache_dirs'):
        values=raw[key]
        if not isinstance(values,list) or not values and (key=='font_dirs' or key=='config_files' and not allow_empty_config):
            raise CacheIneligible('empty Fontconfig dependencies')
        entries=[]
        for value in values:
            if not isinstance(value,str) or not value or not Path(value).is_absolute():
                raise CacheIneligible('unresolved Fontconfig dependency path')
            path=Path(value)
            for part in (path,*path.parents):
                if part.is_symlink() or (hasattr(part,'is_junction') and part.is_junction()):
                    raise CacheIneligible('linked Fontconfig dependency')
            path=path.resolve();label=path.as_posix()
            for root,prefix in roots:
                if path.is_relative_to(root):
                    label=prefix+'/'+path.relative_to(root).as_posix();break
            if not path.exists():state={'missing':True}
            elif key=='config_files' and path.is_file():state={'sha256':digest(path)}
            elif key!='config_files' and path.is_dir():state={'files':tree(path)}
            else:raise CacheIneligible('unexpected Fontconfig dependency type')
            entries.append({'path':label,**state})
        # Preserve Fontconfig search order as part of the identity.
        result[key]=entries
    return result


def dependencies(cli,environment,runtime,project):
    from .evidence_cache import CacheIneligible
    cli=Path(cli).resolve();python=cli.parent/'python.exe'
    if os.name!='nt' or not python.is_file():raise CacheIneligible('Fontconfig probe requires the stock Windows Python runtime')
    try:
        completed=subprocess.run([str(python),'-I','-B','-X','utf8',str(Path(__file__).resolve()),str(cli.parent)],
            env=environment,cwd=project,capture_output=True,text=True,encoding='utf8',timeout=30)
        if completed.returncode:raise CacheIneligible('Fontconfig probe failed')
        raw=json.loads(completed.stdout)
    except (subprocess.TimeoutExpired,OSError,ValueError) as error:
        raise CacheIneligible('Fontconfig dependencies unavailable: '+str(error)) from error
    if not isinstance(raw,dict):raise CacheIneligible('invalid Fontconfig probe result')
    diagnostic=completed.stderr.strip();fallback=False
    if diagnostic:
        # 2.17.1 fcinit.c discards the failed configuration and constructs its
        # built-in fallback. We admit only the observed missing Windows user
        # folder case; all other diagnostics remain ineligible.
        patterns=(r'Fontconfig error: ".+", line \d+: SHGetFolderPathA failed',
                  r'Fontconfig error: Cannot load config file from .+')
        fallback=(raw.get('version')==21701 and raw.get('config_files')==[]
                  and all(any(re.fullmatch(p,line) for p in patterns) for line in diagnostic.splitlines()))
        if not fallback:raise CacheIneligible('unverified Fontconfig configuration diagnostic')
    roots=[(Path(runtime).resolve(),'<profile>'),(Path(project).resolve(),'<project>'),(cli.parent.parent,'<runtime>')]
    caches=raw.get('cache_dirs')
    if not isinstance(caches,list):raise CacheIneligible('invalid Fontconfig cache directory list')
    for value in caches:
        if not isinstance(value,str) or not value or not Path(value).is_absolute():raise CacheIneligible('unresolved Fontconfig cache path')
        if not Path(value).resolve().is_relative_to(roots[0][0]):raise CacheIneligible('Fontconfig cache outside isolated profile')
    for root,label in roots:diagnostic=diagnostic.replace(str(root),label).replace(root.as_posix(),label)
    return {**snapshot(raw,roots,allow_empty_config=fallback),
            'configuration_status':'verified_windows_folder_fallback' if fallback else 'loaded',
            'configuration_diagnostics':diagnostic}


if __name__=='__main__':
    print(json.dumps(probe(sys.argv[1]),ensure_ascii=False))
