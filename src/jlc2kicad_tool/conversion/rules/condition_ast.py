"""Small, lossless Boolean envelope around KiCad condition predicates.

Opaque comparisons/calls stay atomic. We do not interpret numeric arithmetic,
change thresholds, combine rules, or change rule priority.
"""
import re
from collections import Counter


class UnsupportedCondition(ValueError):pass


def scan(text, *, top_level_operators=False):
    depth=0;quote=None;escaped=False;positions=[]
    for i,ch in enumerate(text):
        if quote:
            if escaped:escaped=False
            elif ch=='\\':escaped=True
            elif ch==quote:quote=None
            continue
        if ch in "'\"":quote=ch;continue
        if ch=='(':depth+=1
        elif ch==')':
            depth-=1
            if depth<0:raise UnsupportedCondition('unbalanced closing parenthesis')
        if not top_level_operators or (depth == 0 and ch in ')|&?;'):
            positions.append((i,depth))
    if quote or depth:raise UnsupportedCondition('unterminated quote or parenthesis')
    return positions


def _remember(pool, text, node):
    if pool is not None:
        pool.nodes[text] = node
    return node


def parse(text, *, pool=None):
    text = text.strip()
    if pool is not None:
        node = pool.nodes.get(text)
        if node is not None:
            pool.hits += 1
            return node
    if not text:raise UnsupportedCondition('empty condition')
    if text in ('0','1'):return _remember(pool, text, ('const', text == '1'))
    positions=scan(text, top_level_operators=True)
    if text[0]=='(' and next((i for i,d in positions if d==0),None)==len(text)-1:
        return _remember(pool, text, parse(text[1:-1], pool=pool))
    for token,kind in (('||','or'),('&&','and')):
        splits=[i for i,d in positions if d==0 and text.startswith(token,i)]
        if splits:
            start=0;children=[]
            for i in splits:
                children.append(parse(text[start:i], pool=pool))
                start = i + 2
            children.append(parse(text[start:], pool=pool))
            return _remember(pool, text, (kind, tuple(children)))
    if text.startswith('!') and not text.startswith('!='):
        rest=text[1:].strip()
        if rest.startswith(('(','!')) or re.fullmatch(r'[AB]\.\w+\(.*\)',rest,re.S):
            return _remember(pool, text, ('not', parse(rest, pool=pool)))
        raise UnsupportedCondition('unverified unary precedence')
    if any(text.startswith(t,i) for i,d in positions if d==0 for t in ('?',';','&','|')):
        raise UnsupportedCondition('unsupported Boolean operator')
    return _remember(pool, text, ('atom', text))


class ConditionPool:
    """Memoize exact, immutable syntax subtrees for one board conversion."""

    def __init__(self):
        self.nodes = {}
        self.hits = 0



def emit(node):
    kind=node[0]
    if kind=='atom':return node[1]
    if kind=='const':return '1' if node[1] else '0'
    if kind=='not':return '!('+emit(node[1])+')'
    return '('+(' && ' if kind=='and' else ' || ').join(emit(n) for n in node[1])+')'


def atoms(node):
    if node[0]=='atom':return {node[1]}
    if node[0]=='const':return set()
    if node[0]=='not':return atoms(node[1])
    return set().union(*(atoms(n) for n in node[1]))


def cost(node):
    if node[0]=='atom':
        text=node[1]
        return 1+text.count('memberOfGroup(')*8+text.count('intersectsArea(')*40+text.count('enclosedByArea(')*40
    if node[0]=='const':return 0
    if node[0]=='not':return 1+cost(node[1])
    return len(node[1])-1+sum(cost(n) for n in node[1])


def literal(node):
    if node[0]=='atom':return node[1],True
    if node[0]=='not' and node[1][0]=='atom':return node[1][1],False
    return None


def simple(kind, children):
    flat=[]
    for child in children:
        if child[0]==kind:flat.extend(child[1])
        else:flat.append(child)
    identity=kind=='and';out=[]
    for child in flat:
        if child[0]=='const':
            if child[1]!=identity:return ('const',not identity)
            continue
        if child not in out:out.append(child)
    if not out:return ('const',identity)
    lits=[literal(n) for n in out];lits={x for x in lits if x}
    if any((a,not b) in lits for a,b in lits):return ('const',not identity)
    opposite='or' if kind=='and' else 'and'
    sets=[set(n[1]) if n[0]==opposite else {n} for n in out]
    out=[n for i,n in enumerate(out) if not any(j!=i and (s<sets[i] or s==sets[i] and j<i) for j,s in enumerate(sets))]
    if len(out)==1:return out[0]
    return kind,tuple(out)


def simplify(node, known=None):
    known=known or {}
    kind=node[0]
    if kind=='atom':return ('const',known[node[1]]) if node[1] in known else node
    if kind=='const':return node
    if kind=='not':
        child=simplify(node[1],known)
        if child[0]=='const':return ('const',not child[1])
        if child[0]=='not':return child[1]
        return 'not',child
    current=simple(kind,[simplify(n,known) for n in node[1]])
    if current[0] not in ('and','or'):return current
    kind=current[0]
    if kind=='and':
        children=current[1];changed=[]
        for i,child in enumerate(children):
            facts=dict(known)
            for j,sibling in enumerate(children):
                lit=literal(sibling)
                if i!=j and lit:facts[lit[0]]=lit[1]
            new_facts={k:v for k,v in facts.items() if k not in known and k in atoms(child)}
            changed.append(simplify(child,{**known,**new_facts}) if new_facts else child)
        current=simple(kind,changed)
    if current[0] not in ('and','or'):return current
    kind=current[0];opposite='or' if kind=='and' else 'and';children=current[1]
    terms=[list(n[1]) if n[0]==opposite else [n] for n in children]
    counts=Counter(n for term in terms for n in term)
    candidates=[n for n,c in counts.items() if c>1]
    best=current
    for factor in candidates:
        selected=[i for i,t in enumerate(terms) if factor in t]
        inner=simple(kind,[simple(opposite,[n for n in terms[i] if n!=factor]) for i in selected])
        combined=simple(opposite,[factor,inner])
        result=simple(kind,[combined if i==selected[0] else n for i,n in enumerate(children) if i not in selected[1:]])
        if cost(result)<cost(best):best=result
    return best


class BDD:
    """Reduced ordered Boolean decision diagram, bounded to fail closed."""
    def __init__(self, variables, limit=100000):
        self.order={v:i for i,v in enumerate(dict.fromkeys(variables))};self.nodes={};self.unique={};self.memo={};self.limit=limit
    def make(self,var,low,high):
        if low==high:return low
        key=(var,low,high)
        if key not in self.unique:
            if len(self.nodes)>=self.limit:raise UnsupportedCondition('Boolean equivalence proof exceeded node budget')
            ident=len(self.nodes)+2;self.unique[key]=ident;self.nodes[ident]=key
        return self.unique[key]
    def neg(self,a):return self.apply('xor',a,1)
    def apply(self,op,a,b):
        if a>b:a,b=b,a
        if op=='and':
            if a==0:return 0
            if a==1:return b
            if a==b:return a
        if op=='or':
            if a==0:return b
            if a==1:return 1
            if a==b:return a
        if op=='xor':
            if a==0:return b
            if a==b:return 0
        key=op,a,b
        if key in self.memo:return self.memo[key]
        if a<2 and b<2:
            result=int((a and b) if op=='and' else (a or b) if op=='or' else a!=b)
        else:
            av=self.nodes[a][0] if a>1 else float('inf');bv=self.nodes[b][0] if b>1 else float('inf');v=min(av,bv)
            al,ah=self.nodes[a][1:] if av==v else (a,a);bl,bh=self.nodes[b][1:] if bv==v else (b,b)
            result=self.make(v,self.apply(op,al,bl),self.apply(op,ah,bh))
        self.memo[key]=result;return result
    def build(self,node):
        kind=node[0]
        if kind=='const':return int(node[1])
        if kind=='atom':return self.make(self.order[node[1]],0,1)
        if kind=='not':return self.neg(self.build(node[1]))
        result=int(kind=='and')
        for child in node[1]:result=self.apply(kind,result,self.build(child))
        return result


def equivalent(a,b,domain=('const',True)):
    def ordered(node):
        if node[0]=='atom':yield node[1]
        elif node[0]=='not':yield from ordered(node[1])
        elif node[0] in ('and','or'):
            for child in node[1]:yield from ordered(child)
    bdd=BDD([*ordered(domain),*ordered(a),*ordered(b)])
    return bdd.apply('and',bdd.build(domain),bdd.apply('xor',bdd.build(a),bdd.build(b)))==0


def optimize(text):
    original=parse(text);best=original
    for _ in range(12):
        candidate=simplify(best)
        if candidate==best or cost(candidate)>=cost(best):break
        best=candidate
    def guards_first(node):
        if node[0]=='not':return 'not',guards_first(node[1])
        if node[0] not in ('and','or'):return node
        children=[guards_first(c) for c in node[1]]
        if node[0]=='and':children.sort(key=cost)
        return node[0],tuple(children)
    best=guards_first(best)
    if not equivalent(original,best):raise AssertionError('Boolean rewrite failed equivalence proof')
    return (text if best==original else emit(best)),dict(before_cost=cost(original),after_cost=cost(best),proof='universal Boolean equivalence')


# Only controlled, side-effect-free comparison predicates and Boolean query
# functions are eligible. Unknown functions/precedence stay in the old adapter.
PROPERTY=r'(?:Type|Pad_Type|Via_Type|NetName|NetClass|Width|Line_Width|Diameter|Hole|Hole_Size_X|Hole_Size_Y|Size_X|Size_Y|Fabrication_Property|Shape|Layer|Reference|Net|Name|Position_X|Position_Y|Start_X|Start_Y|End_X|End_Y|Center_X|Center_Y|Radius|isPlated)'
QUOTED=r"'(?:\\.|[^'\\])*'"
PREDICATE=re.compile(rf"[AB]\.{PROPERTY}\s*(?:==|!=|>=|<=|>|<)\s*(?:{QUOTED}|[AB]\.{PROPERTY}|-?\d+(?:\.\d+)?(?:mm|mil)?|true|false)")
QUERY=re.compile(rf"(?:[AB]\.(?:memberOfGroup|memberOf|intersectsArea|enclosedByArea|existsOnLayer|hasNetclass)\(\s*{QUOTED}\s*\)|AB\.isCoupledDiffPair\(\))")


def arithmetic_comparison(text):
    """Validate a pure numeric predicate without evaluating or rewriting it."""
    pieces=re.split(r'(==|!=|>=|<=|>|<)',text)
    if len(pieces)!=3:return False
    numeric_property=r'(?:Width|Line_Width|Diameter|Hole|Hole_Size_X|Hole_Size_Y|Size_X|Size_Y|Position_X|Position_Y|Start_X|Start_Y|End_X|End_Y|Center_X|Center_Y|Radius)'
    token=re.compile(rf'\s*(?:([AB]\.{numeric_property})|(\d+(?:\.\d+)?(?:mm|mil)?)|([()+*\-]))')
    def numeric(part):
        pos=0;stack=0;operand=True
        while pos<len(part.rstrip()):
            match=token.match(part,pos)
            if not match:return False
            pos=match.end();symbol=match[3]
            if operand:
                if symbol in ('+','-'):continue
                if symbol=='(':stack+=1;continue
                if match[1] or match[2]:operand=False;continue
                return False
            if symbol==')':
                stack-=1
                if stack<0:return False
            elif symbol in ('+','-','*'):operand=True
            else:return False
        return not operand and stack==0
    return numeric(pieces[0]) and numeric(pieces[2])


def eligible(node):
    if any(not (PREDICATE.fullmatch(a) or QUERY.fullmatch(a) or arithmetic_comparison(a)) for a in atoms(node)):
        raise UnsupportedCondition('unverified predicate or function')


def carrier_domain(a,b,scope):
    """Only positive enum equality exclusivity + admitted carrier invariant.

    No assumptions about missing A/B, !=, dimensions, or unknown properties.
    Scope is reserved by the materializer and verified as PTH pad membership.
    """
    all_atoms=atoms(a)|atoms(b);clauses=[]
    for side in ('A','B'):
        group=f"{side}.memberOfGroup('{scope}')"
        if group not in all_atoms:continue
        pad=f"{side}.Type == 'Pad'";pth=f"{side}.Pad_Type == 'Through-hole'"
        all_atoms.update((pad,pth))
        # Nested role groups are also members: membership alone does not imply
        # a pad. Only members that are pads carry the admitted PTH invariant.
        clauses.append(('or',(('not',('atom',group)),('not',('atom',pad)),('atom',pth))))
    enums={}
    for atom in sorted(all_atoms):
        match=re.fullmatch(r"([AB])\.(Type|Pad_Type|Via_Type)\s*==\s*'([^']+)'",atom)
        allowed={'Type':{'Track','Via','Pad','Zone','Graphic','Text','Footprint','Group','Dimension'},
                 'Pad_Type':{'SMD','Through-hole','NPTH','Edge connector'},
                 'Via_Type':{'Through','Blind/buried','Micro'}}
        if match and match[3] in allowed[match[2]]:enums.setdefault(match.group(1,2),{}).setdefault(match[3],[]).append(atom)
    for options in enums.values():
        items=list(options.items())
        for i,(value,lefts) in enumerate(items):
            for left in lefts[1:]:
                clauses.append(('not',('or',(('and',(('atom',left),('not',('atom',lefts[0])))),('and',(('not',('atom',left)),('atom',lefts[0])))))))
            for _,rights in items[i+1:]:
                clauses.append(('not',('and',(('atom',lefts[0]),('atom',rights[0])))))
    return simple('and',clauses)


def optimize_carrier(original,adapted,scope):
    """Fail closed to the already verified role adapter, with an audit reason."""
    try:
        a,b=parse(original),parse(adapted);eligible(a);eligible(b)
        if equivalent(a,b,carrier_domain(a,b,scope)):
            return original,dict(status='original_retained',proof='equivalence under admitted PTH carrier invariant')
        result,proof=optimize(adapted)
        return result,dict(status='simplified' if result!=adapted else 'unchanged',**proof)
    except (UnsupportedCondition,RecursionError) as e:
        return adapted,dict(status='fallback',reason=str(e))
