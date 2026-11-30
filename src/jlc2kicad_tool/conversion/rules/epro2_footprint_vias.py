"""Preserve source VIA selection when its native object is a footprint pad."""
from copy import deepcopy
import re
from ...source.epro2 import Epro2Error
from ..pcb.epro2_footprint_vias import SCOPE,EDITOR
from ...kicad.kicad_document import nodes,one,value
from .epro2_map import quoted

STRINGS=re.compile(r"'(?:\\.|[^'\\])*'")
COMPARISON=re.compile(r"\b([AB])\.(Type|Via_Type|Pad_Type)\s*(==|!=)\s*'([^']+)'")
DIAMETER=re.compile(r"\b([AB])\.(Diameter|Hole)\s*(==|!=|>=|<=|>|<)\s*(-?\d+(?:\.\d+)?mm)")


def carrier(side):
    return f"({side}.Type == 'Pad' && {side}.memberOfGroup({quoted(SCOPE)}))"


def adapt_condition(text):
    """Rewrite only supported property comparisons outside quoted data strings."""
    if not text:return text
    quoted_spans=[m.span() for m in STRINGS.finditer(text)]
    def inside(pos):return any(a<=pos<b for a,b in quoted_spans)
    def compare(m):
        if inside(m.start()):return m.group()
        side,kind,op,wanted=m.groups();c=carrier(side);old=m.group()
        if kind=='Type' and wanted=='Via' or kind=='Via_Type' and wanted=='Through':
            return f'({old} || {c})' if op=='==' else f'({old} && !{c})'
        if kind=='Type' and wanted=='Pad' or kind=='Pad_Type':
            return f'({old} && !{c})' if op=='==' else f'({old} || {c})'
        if kind=='Via_Type':
            return f'({old} && !{c})' if op=='==' else f'({old} || {c})'
        return old
    result=COMPARISON.sub(compare,text)
    spans=[m.span() for m in STRINGS.finditer(result)]
    def diameter(m):
        if any(a<=m.start()<b for a,b in spans):return m.group()
        side,prop,op,number=m.groups();c=carrier(side)
        native='Size' if prop=='Diameter' else 'Hole_Size'
        join=' || ' if op=='!=' else ' && '
        dimensions=join.join(f'{side}.{native}_{axis} {op} {number}' for axis in ('X','Y'))
        return f"((!{c} && {m.group()}) || ({c} && ({dimensions})))"
    result=DIAMETER.sub(diameter,result)
    # Every remaining diameter reference must have been one of the admitted
    # native branches. Unknown arithmetic/property encodings are not guessed.
    bare=STRINGS.sub("''",text)
    if len(re.findall(r'\b[AB]\.(?:Diameter|Hole)\b',bare))!=len([m for m in DIAMETER.finditer(text) if not inside(m.start())]):
        raise Epro2Error('unverified source VIA diameter or hole expression')
    return result


def valid_carrier_rule(row):
    proof=row.get('footprint_via_carrier')
    if not isinstance(proof,dict) or proof.get('editor')!=EDITOR or proof.get('scope')!=SCOPE:return False
    if row.get('status')!='MAPPED' or not row.get('condition'):return False
    if row.get('constraint')=='assertion':
        bounds=proof.get('diameter_bounds',{})
        terms=[f'A.Size_{axis} {op} {bounds[k]}mm' for k,op in [('min','>='),('max','<=')] if k in bounds for axis in ('X','Y')]
        return bool(terms) and row.get('bounds')=={'expression':' && '.join(terms)}
    if row.get('constraint')=='disallow':return row.get('bounds')=={'style':'pad'} and bool(proof.get('keepout_uuid'))
    return row.get('constraint') in ('hole_size','annular_width')


def apply(plan, board, context):
    if not context['items']:return None
    changed=[];extra=[];proof=dict(editor=EDITOR,scope=SCOPE)
    for row in plan.rules:
        old=row.get('condition') or ''
        if row['type']=='RADIUS' and row['constraint'] in ('via_diameter','hole_size'):
            if not row.get('through_via_comparison'):continue
            copy=deepcopy(row);copy.pop('through_via_comparison',None)
            copy['condition']=f"{carrier('A')} && ({adapt_condition(old)})"
            copy['name']+=' source footprint VIA';copy['footprint_via_carrier']=deepcopy(proof)
            if row['constraint']=='via_diameter':
                bounds=deepcopy(row['bounds']);copy['footprint_via_carrier']['diameter_bounds']=bounds
                copy['constraint']='assertion'
                copy['bounds']={'expression':' && '.join(f'A.Size_{axis} {op} {bounds[k]}mm'
                    for k,op in [('min','>='),('max','<=')] if k in bounds for axis in ('X','Y'))}
            extra.append(copy)
            continue
        new=adapt_condition(old)
        if new!=old:
            row['condition']=new;row['source_via_role_adapter']={'original_condition':old,**proof}
            changed.append(row['name'])
    if not any(r['constraint']=='assertion' for r in extra) or not any(r['constraint']=='hole_size' for r in extra):
        raise Epro2Error('no verified RADIUS bounds for admitted footprint VIA carriers')
    zones=[*nodes(board,'zone'),*(z for fp in nodes(board,'footprint') for z in nodes(fp,'zone'))]
    for zone in zones:
        keep=one(zone,'keepout')
        if not keep:continue
        if str(value(keep,'pads'))=='not_allowed':raise Epro2Error('native pad-only keepout cannot safely contain source VIA carriers')
        if str(value(keep,'vias'))!='not_allowed':continue
        key=value(zone,'uuid');name=value(zone,'name')
        if not name or sum(value(z,'name')==name for z in zones)!=1:
            raise Epro2Error('VIA keepout needs a uniquely named native area')
        extra.append(dict(type='REGION',name=f'EPRO2 footprint VIA keepout {key}',source_rule=name,source_line=0,
            field='prohibitType.VIA',source_value='VIA',status='MAPPED',layer=None,
            condition=f"{carrier('A')} && A.intersectsArea({quoted(name)})",constraint='disallow',bounds={'style':'pad'},
            footprint_via_carrier={**proof,'keepout_uuid':key}))
    for row in extra:
        if not valid_carrier_rule(row):raise Epro2Error('invalid source VIA native carrier rule')
        plan.rules.append(row);plan.coverage.append(row)
    return dict(adapted_rules=changed,carrier_rules=[r['name'] for r in extra],scope=SCOPE,
        geometry_and_source_bounds_changed=False,source_via_identity_preserved=True)
