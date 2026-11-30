"""Native rendering checks shared by production schematic conversion."""
import os,subprocess,shutil,json
from pathlib import Path
from copy import deepcopy
from decimal import Decimal,ROUND_FLOOR,ROUND_CEILING
import xml.etree.ElementTree as ET
from .layout import *
from .worksheet import WORKSHEET_NAME
from .svg_page_identity import verify_page_exports
from .native_svg_bounds import painted_bounds,BoundsError
from ....kicad.kicad_document import prop,walk
def page_files(folder):
    root=read(folder/'project.kicad_sch')
    result=[('1','project.kicad_sch')]
    for sheet in nodes(root,'sheet'):
        pages=[n[1] for n in walk(one(sheet,'instances') or []) if n and str(n[0])=='page']
        filename=prop(sheet,'Sheetfile')
        if len(pages)!=1 or Path(filename).name!=filename or not filename.endswith('.kicad_sch'):
            raise ValueError('Only uniquely numbered flat source sheets are supported')
        result.append((str(pages[0]),filename))
    if len({p for p,f in result})!=len(result) or len({f for p,f in result})!=len(result):
        raise ValueError('Duplicate page number or filename')
    if {p.name for p in folder.glob('*.kicad_sch')}!={f for p,f in result}:
        raise ValueError('Unassociated schematic files')
    return result


def export_pages(native,folder,label):
    directory=native.audit/label;directory.mkdir()
    args = ['sch', 'export', 'svg', '--no-background-color', '--default-font', 'KiCad Font']
    pages = page_files(folder)
    native.invoke([*args, '--output', directory, folder/'project.kicad_sch'], label)
    return verify_page_exports(native, folder, label, directory, pages, args)

def measure_page(doc,svg):
    measured=painted_bounds(svg);paper=one(doc,'paper')
    # The native page subsystem quantizes custom sizes to whole mils (0.0254
    # mm). Compare within one native quantum, still rejecting wrong-page data.
    if len(paper)==4 and paper[1]=='User' and any(abs(a-b)>0.0255 for a,b in zip(paper[2:],measured['paper_mm'])):
        raise BoundsError('Native SVG paper dimensions do not match the associated schematic')
    return measured


def expand_to_ink(doc,measurement):
    bbox=measurement['paint_bbox_mm'];width,height=measurement['paper_mm']
    if bbox is None or measurement['all_ink_inside']:
        return {'changed':False,'translation_mm':[0,0],'paper_mm':[width,height]}
    # SVG coordinates are serialized to 0.0001 mm. A one-quantum guard and
    # outward 0.001 mm rounding prevent clipping due to replot quantization.
    def quant(x,mode):return float(Decimal(str(x)).quantize(Decimal('.001'),rounding=mode))
    left=quant(bbox[0]-.0001,ROUND_FLOOR) if bbox[0]<0 else 0
    top=quant(bbox[1]-.0001,ROUND_FLOOR) if bbox[1]<0 else 0
    right=quant(bbox[2]+.0001,ROUND_CEILING) if bbox[2]>width else width
    bottom=quant(bbox[3]+.0001,ROUND_CEILING) if bbox[3]>height else height
    # Reserve one additional native paper quantum against binary-to-mil
    # truncation. This changes only paper size, never object scale or spacing.
    def paper_size(x):
        units=(Decimal(str(x))/Decimal('.0254')).to_integral_value(rounding=ROUND_CEILING)+1
        return float(units*Decimal('.0254'))
    size=[paper_size(right-left),paper_size(bottom-top)];delta=[-left,-top]
    if any(not 10<=n<=1200 for n in size):raise BoundsError('Ink extent exceeds verified page range; no scaling applied')
    before=deepcopy(doc)
    translate_page(doc,delta)
    one(doc,'paper')[:]=[S('paper'),'User',*size]
    restored=deepcopy(doc);translate_page(restored,[-x for x in delta]);one(restored,'paper')[:]=one(before,'paper')
    if restored!=before:raise AssertionError('Full-tree reversal failed')
    return {'changed':True,'translation_mm':delta,'paper_before_mm':[width,height],
            'paper_mm':size,'ink_before_mm':bbox,'all_other_data_preserved':True}


def display_signature(folder):
    result={}
    for p in folder.glob('*.kicad_sch'):
        d=read(p);result[p.name]={'paper':one(d,'paper'),'items':[]}
        for item in d[1:]:
            if not isinstance(item,list) or not item:continue
            kind=str(item[0])
            if kind=='symbol':
                result[p.name]['items'].extend((value(item,'uuid'),f[1],f[2],one(f,'at'),one(f,'effects')) for f in nodes(item,'property'))
            elif kind in ('text','global_label','hierarchical_label'):
                result[p.name]['items'].append((value(item,'uuid'),kind,item[1],one(item,'at'),one(item,'effects')))
        result[p.name]['items'].sort(key=repr)
    return result


def normalize_display(signature):
    # Native save spells style booleans as (bold yes)/(italic yes) instead of
    # compact tokens and may reorder child effects. Compare semantic fields.
    out={}
    for name,data in signature.items():
        items=[]
        for ident,kind,text,at,effects in data['items']:
            font=one(effects or [],'font') or []
            enabled=lambda key:S(key) in font or value(font,key)==S('yes')
            hide=S('hide') in (effects or []) or value(effects or [],'hide')==S('yes')
            items.append((ident,kind,text,tuple(at or []),tuple(one(font,'size') or []),
                          value(font,'face'),enabled('bold'),enabled('italic'),hide,
                          tuple(sorted(map(str,(one(effects or [],'justify') or [])[1:])))))
        out[name]=items  # Physical paper size is compared from native SVG below.
    return out


def preserve_electrical_values(before,after,frame_ids=()):
    def signature(d):
        out=[]
        for s in nodes(d,'symbol'):
            ident=value(s,'uuid')
            lib_id=value(s,'lib_id')
            if ident in frame_ids:
                if nodes(s,'pin') or value(s,'on_board')!=S('no') or value(s,'in_bom')!=S('no'):
                    raise ValueError('Frame exemption must be non-electrical')
                lib_id=None
            out.append((ident,lib_id,value(s,'unit'),
                        sorted((p[1],p[2]) for p in nodes(s,'property')),
                        nodes(s,'pin'),nodes(s,'instances')))
        return sorted(out,key=lambda x:x[0])
    return signature(before)==signature(after)

def net_signature(path):
    tree=ET.parse(path)
    nets=sorted((net.get('name'), sorted(tuple(sorted(node.attrib.items())) for node in net.findall('node')))
                for net in tree.findall('./nets/net'))
    components=sorted((c.get('ref'),c.findtext('value'),c.findtext('footprint')) for c in tree.findall('./components/comp'))
    return components,nets


def schematic_copy(source,target):
    target.mkdir()
    for file in source.glob('*.kicad_sch'):
        shutil.copy2(file,target/file.name)
    shutil.copy2(source/'project.kicad_pro',target/'project.kicad_pro')
    if (source/WORKSHEET_NAME).exists():shutil.copy2(source/WORKSHEET_NAME,target/WORKSHEET_NAME)

class Native:
    def __init__(self, audit, profile, cli):
        self.audit, self.cli = audit, Path(cli)
        self.env = os.environ.copy()
        for key in ('PYTHONHOME', 'PYTHONPATH', 'KICAD_RUN_FROM_BUILD_DIR'):
            self.env.pop(key, None)
        self.env['KICAD_CONFIG_HOME'] = str(profile / '.nl2pcb-view/config')
        for key, name in [('KICAD_CACHE_HOME', 'cache'), ('APPDATA', 'roaming'), ('LOCALAPPDATA', 'local')]:
            directory = audit / name
            directory.mkdir()
            self.env[key] = str(directory)
        self.env['PATH'] = str(self.cli.parent) + os.pathsep + self.env.get('PATH', '')

    def invoke(self, args, label):
        try:
            result = subprocess.run([str(self.cli), *map(str, args)], cwd=self.audit, env=self.env,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=240)
        except subprocess.TimeoutExpired as exc:
            output=exc.stdout or b''
            if isinstance(output,str):output=output.encode('utf-8')
            (self.audit / (label + '.log')).write_bytes(output+b'\nKiCad timed out after 240 seconds\n')
            raise RuntimeError(f'{label}: KiCad timed out; see native log') from exc
        (self.audit / (label + '.log')).write_bytes(result.stdout)
        if result.returncode:
            raise RuntimeError(f'{label}: KiCad exit {result.returncode}; see native log')
        return result.stdout.decode('utf-8', errors='replace').strip()

    def netlist(self, folder, label):
        path = self.audit / (label + '.xml')
        self.invoke(['sch', 'export', 'netlist', '--format', 'kicadxml', '--output', path,
                     folder / 'project.kicad_sch'], label)
        return path

    def svg(self, folder, label):
        directory = self.audit / label
        directory.mkdir()
        self.invoke(['sch', 'export', 'svg', '--output', directory, folder / 'project.kicad_sch'], label)
        files = list(directory.glob('*.svg'))
        valid = len(files) == len(list(folder.glob('*.kicad_sch'))) and all(
            ET.parse(f).getroot().tag.endswith('svg') and f.stat().st_size > 200 for f in files)
        return {'passed': valid, 'pages_including_root': len(files), 'directory': str(directory)}

