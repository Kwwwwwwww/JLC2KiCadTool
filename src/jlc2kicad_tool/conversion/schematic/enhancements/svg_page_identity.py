"""Pair unmodified native plots with a second plot carrying native page identity."""
import hashlib
import json
import xml.etree.ElementTree as ET
from uuid import uuid4
from .native_svg_bounds import IDENTITY, STYLE_KEYS, multiply, transform


def plot_identity(path, prefix=None):
    root = ET.parse(path).getroot()
    ns = '{http://www.w3.org/2000/svg}'
    if root.tag != ns + 'svg':
        raise ValueError(f'Invalid SVG: {path.name}')
    markers = []
    glyph_markers = []
    digest = hashlib.sha256()

    def visit(element, inherited, matrix):
        tag = element.tag
        text = element.text or ''
        if prefix and tag == ns + 'text' and text.startswith(prefix):
            markers.append(text[len(prefix):])
            return
        if prefix and tag == ns + 'g' and element.get('class') == 'stroked-text':
            desc = element.findtext(ns + 'desc') or ''
            if desc.startswith(prefix):
                glyph_markers.append(desc[len(prefix):])
                return
        # The worksheet changes how KiCad groups primitives. Carry inherited
        # styles and transforms down to each drawable before comparing it.
        style = inherited
        declarations = element.get('style')
        presentation = {k:v for k,v in element.attrib.items() if k in STYLE_KEYS}
        if declarations or presentation:
            style = {**inherited, **presentation}
            for item in (declarations or '').split(';'):
                if item.strip():
                    key, val = item.split(':', 1)
                    style[key.strip()] = val.strip()
        if element.get('transform'):
            matrix = multiply(matrix, transform(element.get('transform')))
        if tag not in (ns + 'g', ns + 'title'):
            fields = sorted((k,v) for k,v in element.attrib.items()
                            if k not in STYLE_KEYS and k not in ('style','transform'))
            paint = dict(style)
            # Stroke and fill do not paint raster images or SVG descriptions.
            if tag in (ns + 'image', ns + 'desc'):
                paint = {k:v for k,v in paint.items() if not k.startswith(('fill','stroke'))}
            else:
                paint.setdefault('fill-opacity', '1')
            for key in ('opacity','fill-opacity','stroke-opacity'):
                if key in paint:
                    paint[key] = float(paint[key])
            digest.update(repr((tag, fields, sorted(paint.items()), matrix, text.strip())).encode('utf-8'))
        for child in element:
            visit(child, style, matrix)

    visit(root, {}, IDENTITY)
    if prefix and (len(markers) != 1 or glyph_markers != markers):
        raise ValueError(f'Missing or ambiguous native sheet identity in {path.name}')
    return (markers[0] if markers else None), digest.hexdigest()


def verify_page_exports(native, folder, label, directory, pages, args):
    witnesses = native.audit / (label + '-identity')
    witnesses.mkdir()
    prefix = 'verify-' + uuid4().hex + '-'
    worksheet = witnesses / 'identity.kicad_wks'
    worksheet.write_text('(kicad_wks (version 20231118) (generator jlc2kicad) '
                         '(setup (textsize 1 1)) (tbtext "' + prefix +
                         '${FILENAME}|${#}" (name "identity") (pos 4 4 ltcorner) '
                         '(font (size 1 1))))', encoding='utf-8')
    native.invoke([*args, '--drawing-sheet', worksheet, '--output', witnesses,
                   folder / 'project.kicad_sch'], label + '-identity')
    expected = {f'{name}|{number}': name for number, name in pages}
    actual = {p.name for p in directory.glob('*.svg')}
    tagged = {p.name for p in witnesses.glob('*.svg')}
    if actual != tagged:
        raise ValueError(f'Native SVG file set mismatch in {label}: '
                         f'only in plain export {sorted(actual-tagged)}, '
                         f'only in identity export {sorted(tagged-actual)}')
    result = {}
    manifest = []
    for filename in sorted(actual):
        identity, witness_digest = plot_identity(witnesses / filename, prefix)
        name = expected.get(identity)
        if name is None or name in result:
            raise ValueError(f'Unexpected or duplicate native sheet identity {identity!r} in {filename}')
        path = directory / filename
        _, digest = plot_identity(path)
        if digest != witness_digest:
            raise ValueError(f'Native SVG content differs for {identity} in {filename}')
        result[name] = path
        manifest.append(dict(sheet=name, page=identity.rsplit('|',1)[1], svg=filename,
                             geometry_text_sha256=digest))
    missing = set(expected.values()) - set(result)
    if missing:
        raise ValueError(f'Native SVG file set in {label} is missing sheets {sorted(missing)}')
    (native.audit / (label + '-pages.json')).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    return result
