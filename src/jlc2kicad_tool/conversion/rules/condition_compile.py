"""Optimize already emitted conditions, after GUI grouping has fixed priorities."""
import re,time
from bisect import bisect_right
from sexpdata import loads
from .drc import _sexpr_string
from .condition_ast import optimize_carrier,optimize,parse,eligible,UnsupportedCondition
from ..pcb.epro2_footprint_vias import SCOPE
from ...kicad.kicad_document import nodes,one,value


CONDITION=re.compile(r'(?m)^[ \t]*\(condition\s+("(?:\\.|[^"\\])*")\)')
RULE=re.compile(r'(?m)^\(rule\s+("(?:\\.|[^"\\])*")')


def verify_domain(board):
    """Check the only non-Boolean invariant used by the compiler on this board."""
    items={};groups=[]
    for owner in [board,*nodes(board,'footprint')]:
        for item in owner[1:]:
            if isinstance(item,list) and item and value(item,'uuid'):
                key=value(item,'uuid')
                if key in items:raise ValueError('duplicate UUID in VIA compiler domain')
                items[key]=item
                if str(item[0])=='group' and item[1]==SCOPE:groups.append(item)
    pads=set()
    def visit(item,active):
        key=value(item,'uuid')
        if key in active:raise ValueError('cyclic VIA role group')
        if str(item[0])=='pad':
            if str(item[2])!='thru_hole':raise ValueError('source VIA role contains a non-PTH pad')
            pads.add(key)
        if str(item[0])=='group':
            for ident in (one(item,'members') or [])[1:]:
                if ident not in items:raise ValueError('VIA role contains a missing item')
                visit(items[ident],active|{key})
    for group in groups:visit(group,set())
    if not pads:raise ValueError('missing admitted source VIA pad domain')
    return len(pads)


def compact_rendered(text,rows,*,board=None):
    started=time.perf_counter()
    admitted_pads=verify_domain(board) if board is not None else None
    originals={};evidence=[]
    rules=[(m.start(),loads(m[1])) for m in RULE.finditer(text)];starts=[p for p,_ in rules]
    for row in rows:
        adapter=row.get('source_via_role_adapter')
        if adapter:originals.setdefault(row['condition'],set()).add(adapter['original_condition'])
    def replace(match):
        condition=loads(match[1])
        if SCOPE not in condition:return match[0]
        index=bisect_right(starts,match.start())-1
        if index<0:raise ValueError('generated condition has no enclosing rule')
        candidates=originals.get(condition,set())
        if len(candidates)==1 and admitted_pads is not None:
            result,proof=optimize_carrier(next(iter(candidates)),condition,SCOPE)
        else:
            try:
                eligible(parse(condition));result,proof=optimize(condition)
                proof={'status':'simplified' if result!=condition else 'unchanged',**proof}
            except (UnsupportedCondition,RecursionError) as e:
                result=condition;proof=dict(status='fallback',reason=str(e))
        evidence.append(dict(condition_index=len(evidence),native_rule_index=index,native_rule_name=rules[index][1],before=condition,after=result,**proof))
        indent=match[0][:match[0].index('(')]
        return indent+'(condition '+_sexpr_string(result)+')' if result!=condition else match[0]
    result=CONDITION.sub(replace,text)
    return result,dict(schema=1,scope=SCOPE,conditions=evidence,compilation_wall_seconds=time.perf_counter()-started,
        rule_order_scope_thresholds_unchanged=True,verified_pth_carriers=admitted_pads,stage='after all graphical and native rule layout')
