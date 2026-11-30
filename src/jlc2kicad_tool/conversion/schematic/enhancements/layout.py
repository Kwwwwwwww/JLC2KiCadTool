"""Validated source coordinates and KiCad default-font layout."""
from copy import deepcopy
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from html import unescape
import json,math,os
from pathlib import Path
from types import SimpleNamespace
from ....source.epro2 import read_epro2,Epro2Error
from ....source.epro2_design import component,by_parent,meta,uid
from ....kicad.kicad_document import S,nodes,one,value,read,render
from .worksheet import FrameError
UNIT = .254  # SCH source unit: 10 mil, also verified against frame geometry.


ALIGNMENTS = {
    'LEFT_BOTTOM': ('left', 'bottom'), 'LEFT_MIDDLE': ('left',), 'LEFT_TOP': ('left', 'top'),
    'CENTER_BOTTOM': ('bottom',), 'CENTER_MIDDLE': (), 'CENTER': (), 'CENTER_TOP': ('top',),
    'RIGHT_BOTTOM': ('right', 'bottom'), 'RIGHT_MIDDLE': ('right',), 'RIGHT_TOP': ('right', 'top'),
}


GRAPHICS = {'symbol', 'text', 'text_box', 'wire', 'bus', 'bus_entry', 'junction', 'no_connect',
            'label', 'global_label', 'hierarchical_label', 'directive_label', 'rectangle',
            'polyline', 'circle', 'arc', 'image', 'sheet'}


METADATA = {'version', 'generator', 'generator_version', 'uuid', 'paper', 'title_block',
            'lib_symbols', 'sheet_instances', 'embedded_fonts', 'embedded_files', 'group'}


def strict_one(node, kind):
    found = nodes(node, kind)
    if len(found) != 1:
        raise FrameError(f'Expected exactly one {kind}; found {len(found)}')
    return found[0]


def number(value_):
    if isinstance(value_, bool) or not isinstance(value_, (float, int)) or not math.isfinite(value_):
        raise FrameError(f'Invalid coordinate: {value_!r}')
    return float(value_)


def close(a, b):
    return abs(number(a) - number(b)) <= 1e-5


def translate_page(document, delta):
    """Only page-space geometry. Cached library geometry/IDs/net names stay intact."""
    def visit(node):
        if str(node[0]) in ('at', 'xy', 'start', 'end', 'mid', 'center'):
            if len(node) < 3:
                raise FrameError('Incomplete coordinate node')
            node[1:3] = [round(number(node[i+1]) + delta[i], 6) for i in range(2)]
            return
        for child in node:
            if isinstance(child, list) and child:
                visit(child)
    for child in document[1:]:
        if not isinstance(child, list) or not child:
            raise FrameError('Malformed schematic child')
        kind = str(child[0])
        if kind in GRAPHICS:
            visit(child)
        elif kind not in METADATA:
            raise FrameError(f'Unknown page object cannot be translated safely: {kind}')


def source_frame(page, docs):
    parents = by_parent(page)
    def lookup(id_, kind):
        if id_ not in docs or docs[id_].kind != kind:
            raise FrameError(f'Missing {kind} reference: {id_}')
        return docs[id_]
    design = SimpleNamespace(lookup=lookup)
    frames = []
    for row in page.records:
        if row.kind != 'COMPONENT':
            continue
        instance = component(design, row, parents[row.identifier])
        if instance.symbol and meta(lookup(instance.symbol, 'SYMBOL')).get('docType') == 20:
            frames.append((row, lookup(instance.symbol, 'SYMBOL')))
    if len(frames) != 1:
        raise FrameError(f'Expected one source docType=20 frame, found {len(frames)}')
    return frames[0]


def frame_geometry(document, page, row, symbol_doc):
    if row.data.get('rotation') != 0 or row.data.get('isMirror') is not False:
        raise FrameError('Only unrotated, unmirrored source frames are verified')
    canvas = [r.data for r in symbol_doc.records if r.kind == 'CANVAS']
    if len(canvas) != 1:
        raise FrameError('Missing or ambiguous frame CANVAS')
    origin = [number(canvas[0][key]) for key in ('originX', 'originY')]
    candidates = []
    rects = [r for r in symbol_doc.records if r.kind == 'RECT']
    bounds = []
    for rect in rects:
        d = rect.data
        if any(d.get(k) for k in ('rotation', 'radiusX', 'radiusY')):
            raise FrameError('Rounded/rotated frame rectangle is not verified')
        x1, x2 = sorted(number(d[k]) for k in ('dotX1', 'dotX2'))
        y1, y2 = sorted(number(d[k]) for k in ('dotY1', 'dotY2'))
        bounds.append((x1, y1, x2, y2))
    for rect, box in zip(rects, bounds):
        if box[0] < box[2] and box[1] < box[3] and all(
            box[0] <= b[0] and box[1] <= b[1] and box[2] >= b[2] and box[3] >= b[3] for b in bounds):
            candidates.append((rect, box))
    if len(candidates) != 1:
        raise FrameError('No unique enclosing rectangular source frame')
    outer, box = candidates[0]
    target_id = uid(page.uuid, 'component', row.identifier)
    placed = [s for s in nodes(document, 'symbol') if value(s, 'uuid') == target_id]
    if len(placed) != 1:
        raise FrameError('Source frame does not identify exactly one target instance')
    placed = placed[0]
    at = strict_one(placed, 'at')
    if len(at) != 4 or at[3] != 0 or nodes(placed, 'mirror'):
        raise FrameError('Target frame rotation/mirroring differs from supported source')
    libraries = [s for s in nodes(strict_one(document, 'lib_symbols'), 'symbol') if s[1] == value(placed, 'lib_id')]
    if len(libraries) != 1:
        raise FrameError('Missing or duplicate cached frame library')
    # Validate the unit scale and local-origin transform against actual imported geometry.
    expected = [round((box[0]-origin[0])*UNIT, 6), round(-(box[1]-origin[1])*UNIT, 6),
                round((box[2]-origin[0])*UNIT, 6), round(-(box[3]-origin[1])*UNIT, 6)]
    matches = []
    for unit in nodes(libraries[0], 'symbol'):
        for rect in nodes(unit, 'rectangle'):
            actual = strict_one(rect, 'start')[1:3] + strict_one(rect, 'end')[1:3]
            if all(close(a,b) for a,b in zip(actual,expected)):
                matches.append(rect)
    if len(matches) != 1:
        raise FrameError('Source/target frame bounds or coordinate scale mismatch')
    width = number(value(strict_one(matches[0], 'stroke'), 'width'))
    if width < 0 or not close(width, number(outer.data['strokeWidth']) * UNIT):
        raise FrameError('Frame stroke does not match the source')
    half = width / 2
    x1, y1 = number(at[1])+expected[0], number(at[2])-expected[1]
    x2, y2 = number(at[1])+expected[2], number(at[2])-expected[3]
    return [x1-half, y1-half, x2+half, y2+half], [
        number(at[1])-number(row.data['x'])*UNIT,
        number(at[2])-number(row.data['y'])*UNIT,
    ]


def repair_text(target, source, shift):
    """No arbitrary XY compensation: keep the source anchor and map justification."""
    d = source.data
    if not isinstance(d.get('value'), str) or target[1] != unescape(d['value']):
        raise FrameError('Text content mismatch')
    if d.get('rotation') != 0:
        raise FrameError('Rotated text alignment is not verified')
    if d.get('fontFamily') not in (None, '', 'default'):
        raise FrameError('Custom font metrics are outside this alignment repair')
    if d.get('underline') not in (None, False) or d.get('strikeout') not in (None, False):
        raise FrameError('Underline/strikeout mapping is not verified')
    align = d.get('align')
    if align is None:
        if d.get('version') != '2.0':
            raise FrameError('Null alignment is only evidenced for TEXT version 2.0')
        align = 'LEFT_BOTTOM'
    if align not in ALIGNMENTS:
        raise FrameError(f'Unknown alignment: {align!r}')
    at = strict_one(target, 'at')
    expected = [number(d[k])*UNIT+shift[i] for i,k in enumerate(('x','y'))]
    if len(at) != 4 or at[3] != 0 or not all(close(a,b) for a,b in zip(at[1:3], expected)):
        raise FrameError('Target text no longer matches the source coordinate transform')
    effects = strict_one(target, 'effects')
    font = strict_one(effects, 'font')
    size = strict_one(font, 'size')
    if len(size) != 3 or any(number(x) <= 0 for x in size[1:]):
        raise FrameError('Invalid target font size')
    # This repair retains (rather than invents a replacement for) the existing
    # converter's font-height mapping. Refuse unrelated/manual size changes.
    if 'fontSize' not in d or number(d['fontSize']) <= 0:
        raise FrameError('Explicit positive source font size is required')
    expected_size = max(.254, number(d['fontSize']) * UNIT * .6)
    if any(not close(x, expected_size) for x in size[1:]):
        raise FrameError('Target font size differs from the source conversion mapping')
    if nodes(font, 'face'):
        raise FrameError('Target font was changed; do not replace custom typography')
    justify = ALIGNMENTS[align]
    diagnostic = None
    if '\n' in d['value']:
        # Source multiline baseline/line-height semantics are not fully verified.
        # Fix horizontal drift only; preserve existing vertical layout explicitly.
        previous = one(effects, 'justify') or [S('justify')]
        vertical = tuple(str(x) for x in previous[1:] if str(x) in ('top','bottom'))
        justify = tuple(x for x in justify if x in ('left','right')) + vertical
        diagnostic = 'multiline_vertical_and_line_spacing_preserved_not_reinterpreted'
    for key in ('fontWeight','italic'):
        if d.get(key) is not None and type(d[key]) is not bool:
            raise FrameError(f'Unknown {key} value')
    effects[:] = [x for x in effects if not (isinstance(x,list) and x and str(x[0])=='justify')]
    if justify:
        effects.append([S('justify'), *(S(x) for x in justify)])
    for key, token in [('fontWeight','bold'),('italic','italic')]:
        if d.get(key) is None:
            continue
        font[:] = [x for x in font if not ((isinstance(x,S) and str(x)==token) or
                     (isinstance(x,list) and x and str(x[0])==token))]
        if d.get(key):
            font.append(S(token))
    return diagnostic


def preserving_page_plan(document, frame_bbox):
    """Contain the entire original viewport AND the verified frame, never crop.

    Keeping the original viewport avoids guessing font/symbol/image extents.
    This protects previously visible content, not content already outside the
    input page. Only measured User paper is supported; named sizes aren't guessed.
    """
    paper = strict_one(document, 'paper')
    if len(paper) != 4 or paper[1] != 'User':
        raise FrameError('Viewport preservation requires explicit User paper dimensions')
    old_width, old_height = map(number, paper[2:4])
    if not (10 <= old_width <= 1200 and 10 <= old_height <= 1200):
        raise FrameError('Original page dimensions exceed verified custom-page range')
    if len(frame_bbox) != 4:
        raise FrameError('Incomplete frame bounds')
    x1, y1, x2, y2 = map(number, frame_bbox)
    if x1 >= x2 or y1 >= y2:
        raise FrameError('Invalid frame bounds')
    # Round outwards so serialization cannot shrink either input rectangle.
    # Binary arithmetic can yield -1e-14 at a zero border or 264160000.00000003
    # for an existing serialized dimension. Remove sub-picometre numerical noise
    # before decimal directed rounding; otherwise every rerun grows the page.
    def rounded_out(x, mode):
        stable = Decimal(str(round(x, 12)))
        return float(stable.quantize(Decimal('0.000001'), rounding=mode))
    floor6 = lambda x: rounded_out(x, ROUND_FLOOR)
    ceil6 = lambda x: rounded_out(x, ROUND_CEILING)
    left, top = floor6(min(0, x1)), floor6(min(0, y1))
    right, bottom = ceil6(max(old_width, x2)), ceil6(max(old_height, y2))
    dimensions = [round(right-left, 6), round(bottom-top, 6)]
    if any(d > 1200 for d in dimensions):
        raise FrameError('Combined viewport exceeds verified custom-page range; no scaling or cropping')
    delta = [round(-left, 6), round(-top, 6)]
    return {'paper_policy': 'preserve_input_viewport_and_include_verified_frame',
            'paper_before_mm': [old_width, old_height], 'paper_mm': dimensions,
            'translation_mm': delta, 'original_viewport_preserved': True}


def repair_page(document, page, docs):
    before = deepcopy(document)
    frame, symbol_doc = source_frame(page, docs)
    bbox, shift = frame_geometry(document, page, frame, symbol_doc)
    page_plan = preserving_page_plan(document, bbox)
    diagnostics, changed_texts = [], []
    for row in (r for r in page.records if r.kind == 'TEXT'):
        id_ = uid(page.uuid, row.identifier, 'graphic')
        matches = [t for t in nodes(document, 'text') if value(t,'uuid') == id_]
        if len(matches) != 1:
            raise FrameError(f'Text {row.identifier} has {len(matches)} target associations')
        target = matches[0]
        old = deepcopy(target)
        try:
            note = repair_text(target, row, shift)
        except (FrameError, KeyError, TypeError) as exc:
            target[:] = old
            diagnostics.append({'record':row.identifier, 'status':'retained', 'reason':str(exc)})
            continue
        changed_texts.append({'record':row.identifier, 'uuid':id_, 'text':row.data['value'],
                              'source_align':row.data.get('align'), 'justify':list(map(str,(one(one(target,'effects'),'justify') or [])[1:])),
                              'source_font_size':row.data['fontSize'],
                              'target_font_size_mm':one(one(one(target,'effects'),'font'),'size')[1:],
                              'bold':row.data.get('fontWeight') is True, 'italic':row.data.get('italic') is True})
        if note:
            diagnostics.append({'record':row.identifier, 'status':'partial_verified_horizontal', 'reason':note})
    delta = page_plan['translation_mm']
    width, height = page_plan['paper_mm']
    translate_page(document, delta)
    paper = strict_one(document,'paper')
    paper[:] = [S('paper'), 'User', width, height]
    # Prove no hidden geometry or electrical edits: reverse the page translation,
    # restore only the allowed text effects/page setting, and compare whole trees.
    restored = deepcopy(document)
    translate_page(restored, [-x for x in delta])
    strict_one(restored,'paper')[:] = deepcopy(strict_one(before,'paper'))
    originals = {value(t,'uuid'):t for t in nodes(before,'text')}
    for t in nodes(restored,'text'):
        strict_one(t,'effects')[:] = deepcopy(strict_one(originals[value(t,'uuid')],'effects'))
    if restored != before:
        raise FrameError('Invariant failed: changes outside text effects and uniform page translation')
    return {'page':meta(page)['title'], 'source_page':page.uuid, 'frame_bbox_before_mm':bbox,
            **page_plan, 'texts':changed_texts,
            'diagnostics':diagnostics, 'electrical_and_relative_geometry_invariant':True}


def view_profile(output, project_name, runtime):
    cfg = output / '.nl2pcb-view/config/10.0'
    cfg.mkdir(parents=True)
    settings = {'meta':{'version':3}, 'appearance':{'show_page_limits':False,'default_font':'KiCad Font'}}
    (cfg/'eeschema.json').write_text(json.dumps(settings,indent=2)+'\n',encoding='utf-8')
    try:
        runtime_path = '%~dp0' + os.path.relpath(runtime,output).replace('/','\\')
    except ValueError:  # Different Windows drives cannot have a relative path.
        runtime_path = str(runtime)
    runtime_path = runtime_path.replace('%', '%%') if not runtime_path.startswith('%~dp0') else '%~dp0' + runtime_path[5:].replace('%', '%%')
    project_name = project_name.replace('%', '%%')
    launcher = f'''@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
set "KICAD_CONFIG_HOME=%~dp0.nl2pcb-view\\config"
set "KICAD_CACHE_HOME=%~dp0.nl2pcb-view\\cache"
set "KICAD_BIN={runtime_path}"
if not exist "%KICAD_BIN%\\eeschema.exe" (
  echo KiCad 10 runtime not found. Update KICAD_BIN in this launcher.
  pause
  exit /b 2
)
"%KICAD_BIN%\\eeschema.exe" "%~dp0{project_name}"
'''
    (output/'open-schematic-no-page-boundary.cmd').write_text(launcher,encoding='utf-8',newline='\r\n')

