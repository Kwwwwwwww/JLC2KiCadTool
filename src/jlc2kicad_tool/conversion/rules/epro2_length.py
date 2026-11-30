"""Match the verified source differential length model for zero-padLen boards.

Source cL sums Vt.length and explicit component padLen. KiCad's whole-net
model also adjusts traces inside pads and counts via height. Selecting only
tracks reproduces the source subset without changing geometry or tolerance.
Nonzero internal pad lengths need a separate mapping and are not discarded.
"""
import re

from ...kicad.kicad_document import nodes, value
from ...source.epro2_design import uid
from .epro2_map import net_scope

EDITOR = '3.2.149.88089769'


def apply_length_model(plan, document, documents, board, renames, editor_version):
    report = {'enabled': editor_version == EDITOR, 'written': [], 'blocked': [],
              'evidence_level': 'SOURCE_SEMANTICS_VERIFIED',
              'basis': '3.2.149 cL.createSameNetMap, rh.getPadLenByModel, PAD/PAD_NET feed',
              'limitation': 'zero padLen only; source comparison rounding is not applied to the nominal skew limit'}
    if not report['enabled']:
        return report
    candidates = [r for r in plan.rules if r.get('type') == 'DIFFER_ENTAIL'
                  and r.get('constraint') == 'skew' and not r.get('source_length_model')]
    if not candidates:
        return report
    invalid = []

    def inspect(data, origin):
        if isinstance(data, dict):
            for key, field in data.items():
                if re.search(r'(pad|pin|die).?len', key, re.I):
                    # PAD feed uses (value || 0); PAD_NET only installs numeric
                    # overrides. Null therefore inherits the verified zero pad.
                    if key != 'padLen' or field is not None and (type(field) not in (int, float) or field != 0):
                        invalid.append({'source': origin, 'field': key, 'value': field})
                inspect(field, origin)
        elif isinstance(data, list):
            for field in data:
                inspect(field, origin)

    for doc in documents:
        if doc.kind not in ('PCB', 'FOOTPRINT'):
            continue
        for record in doc.records:
            origin = [doc.uuid, record.kind, record.identifier]
            if re.search(r'(PAD|PIN|DIE).*LEN', record.kind):
                invalid.append({'source': origin, 'reason': 'unverified internal length record'})
            inspect(record.data, origin)
    if invalid:
        report['blocked'].append({'reason': 'nonzero or unknown internal pad length', 'records': invalid})
        return report
    target = {str(value(n, 'uuid')): n for kind in ('segment', 'arc') for n in nodes(board, kind)}
    source = [r for r in document.records if r.kind in ('LINE', 'ARC')]
    for item in candidates:
        members = item.get('source_differential_members')
        if (not isinstance(members, list) or len(set(members)) != 2 or len(members) != 2
                or item.get('condition') != net_scope(members, 'A')):
            report['blocked'].append({'rule': item['name'], 'reason': 'unverified pair members or modified condition'})
            continue
        selected = [r for r in source if renames.get(r.data.get('netName'), r.data.get('netName')) in members]
        complete = {renames.get(r.data.get('netName'), r.data.get('netName')) for r in selected} == set(members)
        for record in selected:
            node = target.get(uid(document.uuid, record.kind, record.identifier))
            complete &= node is not None and value(node, 'net') == renames.get(record.data['netName'], record.data['netName'])
        if not complete:
            report['blocked'].append({'rule': item['name'], 'reason': 'source pair tracks not fully written'})
            continue
        item['condition'] = "A.Type == 'Track' && (" + item['condition'] + ')'
        item['source_length_model'] = {'sum': 'source LINE/ARC lengths; explicit internal pad lengths are zero',
                                       'via_height': False, 'pad_path_optimisation': False,
                                       'source_tracks': len(selected), 'evidence_level': report['evidence_level']}
        report['written'].append(item['name'])
    return report
