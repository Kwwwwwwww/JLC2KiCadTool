"""Fail-closed predicate preservation for derived source boundary objects.

Only boolean operators and known graphic properties are reduced. The other
object remains symbolic. This is an implementation gate, not a native DRC.
"""
from decimal import Decimal
import re

from ...source.epro2 import Epro2Error


def _segments(text, operator):
    depth=0;quote=False;escaped=False;last=0;parts=[];index=0
    while index<len(text):
        char=text[index]
        if quote:
            if escaped:escaped=False
            elif char=='\\':escaped=True
            elif char=="'":quote=False
        elif char=="'":quote=True
        elif char=='(':depth+=1
        elif char==')':
            depth-=1
            if depth<0:raise Epro2Error('unbalanced boundary condition')
        elif depth==0 and text.startswith(operator,index):
            parts.append(text[last:index].strip());index+=len(operator);last=index;continue
        index+=1
    if depth or quote:raise Epro2Error('unbalanced boundary condition')
    return parts+[text[last:].strip()] if parts else None


def _outer(text):
    if not(text.startswith('(') and text.endswith(')')):return False
    depth=0;quote=False;escaped=False
    for index,char in enumerate(text):
        if quote:
            if escaped:escaped=False
            elif char=='\\':escaped=True
            elif char=="'":quote=False
        elif char=="'":quote=True
        elif char=='(':depth+=1
        elif char==')':
            depth-=1
            if depth==0:return index==len(text)-1
    return False


def reduce_condition(text, side, known):
    text=(text or '1').strip()
    while _outer(text):text=text[1:-1].strip()
    for operator in ('||','&&'):
        parts=_segments(text,operator)
        if parts:
            args=[reduce_condition(part,side,known) for part in parts]
            absorbing=operator=='||';neutral=not absorbing
            if any(arg is absorbing for arg in args):return absorbing
            flat=[]
            for arg in args:
                if arg is neutral:continue
                flat.extend(arg[1:] if isinstance(arg,tuple) and arg[0]==operator else [arg])
            flat=sorted(set(flat),key=repr)
            return neutral if not flat else flat[0] if len(flat)==1 else (operator,*flat)
    if text.startswith('!'):
        inner=reduce_condition(text[1:],side,known)
        return not inner if isinstance(inner,bool) else ('!',inner)
    if text in ('0','1'):return text=='1'
    match=re.fullmatch(re.escape(side)+r"\.memberOfGroup\('([^']*)'\)",text)
    if match:return match[1] in known['groups']
    match=re.fullmatch(re.escape(side)+r"\.(Type|Layer|Shape|Line_Width)\s*(==|!=)\s*(.+)",text)
    if match:
        field,operator,literal=match.groups()
        try:
            val=Decimal(literal[:-2]) if field=='Line_Width' and literal.endswith('mm') else literal.strip("'")
        except ArithmeticError as error:raise Epro2Error('unsupported boundary property literal') from error
        equal=known[field]==val
        return equal if operator=='==' else not equal
    return re.sub(r'\s+',' ',text)


def verify_conditions(before,after,pairs):
    """pairs contain source/target static properties for each applicable role."""
    if len(before)!=len(after):raise Epro2Error('boundary adaptation changed rule order/count')
    checked=0
    for old,new in zip(before,after):
        if old['name']!=new['name'] or old['constraint']!=new['constraint']:
            raise Epro2Error('boundary adaptation changed rule identity/order')
        kind=old['constraint']
        if kind=='assertion':continue
        if old['bounds']!=new['bounds']:raise Epro2Error('boundary adaptation changed numeric bounds')
        if kind not in ('edge_clearance','physical_hole_clearance'):continue
        for role,left,right in pairs:
            if (kind=='physical_hole_clearance')!=(role=='drill'):continue
            for side in ('A','B'):
                a=reduce_condition(old.get('condition'),side,left)
                b=reduce_condition(new.get('condition'),side,right)
                props=set(re.findall(re.escape(side)+r'\.([A-Za-z_]+)',repr((a,b))))-{'NetName'}
                if a!=b or props:
                    raise Epro2Error(f"boundary condition is not proven equivalent: {old['name']} / {role} / {side}")
                checked+=1
    return checked
