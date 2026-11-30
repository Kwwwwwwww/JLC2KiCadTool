"""Source-defined differential pairs, with explicit reversible name mapping."""
from collections import defaultdict
from copy import deepcopy
from decimal import Decimal
import json,re
from ...kicad.kicad_document import nodes,walk,one,value,read,render

BASIS='V2.2 NET pair name/polarity: 1 positive, 0 negative; KiCad 10.0.6 drc_engine.cpp MatchDpSuffix/IsNetADiffPair and pcbexpr_functions.cpp inDiffPair'

def plan_names(rows):
    nets=[r for r in rows if r[0]=='NET'];names=[str(r[1]) for r in nets]
    if len(set(names))!=len(names):raise ValueError('duplicate_source_NET')
    groups=defaultdict(list)
    for r in nets:
        if len(r)>5 and r[5]:groups[str(r[5])].append(r)
    result=[];used=set(names)
    for pair,rr in sorted(groups.items()):
        if len(rr)!=2 or {r[6] for r in rr}!={0,1} or any(isinstance(r[6],bool) for r in rr):
            raise ValueError('differential_pair_polarity_missing_or_ambiguous')
        neg=next(str(r[1]) for r in rr if r[6]==0);pos=next(str(r[1]) for r in rr if r[6]==1)
        ns=re.fullmatch(r'(.*)([PN+-])([_0-9]*)',neg);ps=re.fullmatch(r'(.*)([PN+-])([_0-9]*)',pos)
        recognized=bool(ns and ps and (ns[1],ns[3])==(ps[1],ps[3]) and (ns[2],ps[2]) in [('N','P'),('-','+')])
        base=None
        # Strip a pair of complementary suffixes only when both residual names
        # match; OUT/IN are not polarity markers. No known net name is special.
        for n,p in [('_N','_P'),('N','P'),('M','P'),('-','+')]:
            if neg.endswith(n) and pos.endswith(p) and neg[:-len(n)]==pos[:-len(p)] and pos[:-len(p)]:
                base=pos[:-len(p)].rstrip('_');break
        if not base:base=pair+'_'+'_'.join(sorted([neg,pos]))
        for r in sorted(rr,key=lambda r:r[6]):
            old=str(r[1]);new=old if recognized else base+('_P' if r[6]==1 else '_N')
            # A slash in a schematic label becomes {slash} in a native netlist.
            # Use a common literal name in the board, schematic, and rule operands.
            new = new.replace('/', '_')
            if new in used and new!=old:raise ValueError('differential_pair_target_name_collision:'+new)
            used.add(new)
            result.append(dict(old=old,new=new,source_pair=pair,source_polarity=r[6],
                polarity='P' if r[6] else 'N',source_record=r,basis=BASIS))
    return result

def rename_pcb(board,mapping):
    changes=[]
    for n in walk(board):
        if n and str(n[0])=='net' and isinstance(n[-1],str) and n[-1] in mapping:
            old=n[-1];n[-1]=mapping[old];changes.append([old,n[-1]])
    return changes

def rename_schematic(doc,mapping):
    # Never silently assume a symbol Value is merely display text: power symbols
    # can use it as a net definition. Such instances need verified symbol logic.
    for n in walk(doc):
        if n and str(n[0])=='property' and len(n)>2 and n[1]=='Value' and n[2] in mapping:
            raise ValueError('power_or_symbol_value_net_requires_verified_mapping')
    changes=[]
    for n in walk(doc):
        if n and str(n[0]) in ('label','global_label','hierarchical_label') and n[1] in mapping:
            old=n[1];n[1]=mapping[old];changes.append([old,n[1]])
    return changes


def plan_pair_clearance(rows, names):
    """Map V2 RULE 10 to one ordinary clearance rule per declared track pair."""
    basis=('V2 NET pair name/polarity and DIFF_PAIR selector; RULE 10 data[4] minimum gap. '
           'KiCad 10.0.6 pcbexpr_functions.cpp isCoupledDiffPairFunc uses A and B for clearance.')
    rules=[r for r in rows if r[0]=='RULE' and len(r)==5 and str(r[1])=='10' and r[3] in (0,1)]
    defaults=[r for r in rules if r[3]==1]
    pairs=[]
    skipped=[]
    router={}
    by_name=defaultdict(list)
    for rule in rules:
        by_name[rule[2]].append(rule)
    groups=defaultdict(list)
    selectors=defaultdict(list)
    for entry in names:
        groups[entry['source_pair']].append(entry)
    for row in rows:
        if (row[0]=='RULE_SELECTOR' and len(row)==4 and isinstance(row[1],list)
                and len(row[1])==2 and row[1][0]=='DIFF_PAIR'):
            selectors[row[1][1]].append(row)

    def parse(rule):
        fields=rule[4]
        if not isinstance(fields,list) or len(fields)<7 or fields[0] not in ('mm','mil'):
            raise ValueError('unsupported_RULE_10_layout')
        requested=fields[1:6]
        if any(not isinstance(v,(int,float)) or isinstance(v,bool) for v in requested):
            raise ValueError('unsupported_RULE_10_numeric_fields')
        values=[Decimal(str(v)) for v in requested]
        if any(not n.is_finite() or n<=0 for n in values):
            raise ValueError('unsupported_RULE_10_numeric_fields')
        minimum,width,maximum,gap,preferred=values
        if not minimum<=width<=maximum or preferred<gap:
            raise ValueError('inconsistent_RULE_10_range')
        return width*Decimal('.0254'),gap*Decimal('.0254'),preferred*Decimal('.0254')

    if len(defaults)==1:
        try:
            width,_,gap=parse(defaults[0])
            router={'diff_pair_width':float(width),'diff_pair_gap':float(gap)}
        except ValueError:
            pass
    existing_pairs=defaultdict(set)
    for entry in plan_names(rows):
        existing_pairs[entry['source_pair']].add((entry['old'],entry['new']))
    for pair, group in sorted(groups.items()):
        declared=selectors[pair]
        try:
            if len(group)!=2 or {(e['old'],e['new']) for e in group}!=existing_pairs.get(pair):
                raise ValueError('diffpair_renames_do_not_match_source')
            if len(declared)>1:
                raise ValueError('diffpair_selector_not_unique')
            selected=declared[0][3] if declared else {}
            if not isinstance(selected,dict) or any(str(k)!='10' for k in selected):
                raise ValueError('unverified_diffpair_selector_fields')
            named=next(iter(selected.values()),None)
            relations=by_name[named] if selected and isinstance(named,str) else defaults if not selected else []
            if len(relations)!=1:
                raise ValueError('diffpair_referenced_rule_not_unique')
            rule,=relations
            _,gap,_=parse(rule)
            a,b=sorted(e['new'] for e in group)
            # The evaluator supports wildcard matching in string comparisons.
            # Accept literals without expression/wildcard metacharacters only.
            if any(not net or any(c in net for c in "'\"\\*?[]\r\n") for net in (a,b)):
                raise ValueError('unsupported_diffpair_net_literal')
            condition=("AB.isCoupledDiffPair() && (A.Type == 'Track' || A.Type == 'Arc') "
                       "&& (B.Type == 'Track' || B.Type == 'Arc') "
                       f"&& ((A.NetName == '{a}' && B.NetName == '{b}') "
                       f"|| (A.NetName == '{b}' && B.NetName == '{a}'))")
            pairs.append({'source_pair':pair,'source_record':rule,'selector':declared,
                          'target_nets':[a,b],'name':f'EPRO RULE 10 pair {pair}',
                          'condition':condition,'clearance_mm':str(gap),'basis':basis})
        except (ValueError,TypeError) as error:
            skipped.append({'source_pair':pair,'selector':declared,'reason':str(error)})
    return {'pairs':pairs,'skipped':skipped,'router_defaults':router,'basis':basis,
            'pending_source_probe':'RULE 10 tail and source DRC threshold below/above the minimum'}


def render_pair_clearance(plan):
    return ''.join(
        f"\n# Source RULE 10 {json.dumps(row['source_record'][2],ensure_ascii=False)}, data[4] minimum gap; "
        f"DIFF_PAIR {json.dumps(row['source_pair'],ensure_ascii=False)}.\n"
        f"(rule {json.dumps(row['name'],ensure_ascii=False)}\n"
        f"  (condition {json.dumps(row['condition'],ensure_ascii=False)})\n"
        f"  (constraint clearance (min {row['clearance_mm']}mm))\n)\n"
        for row in plan['pairs']
    )

def repair_diffpairs(source,pcb_id,output,executable):
    from ...source.epro_net_audit import source_records
    from ..repair.epro_repair import save,run_drc,transactional_stage
    from ...verify.epro_acceptance import classified_regression
    from ...kicad.physical_geometry import physical_snapshot
    entries=plan_names(source_records(source,pcb_id));mapping={r['old']:r['new'] for r in entries if r['old']!=r['new']}
    if not mapping:
        save(output/'net-rename-map.json',{'schema':'jlc2kicad-net-renames/v1','status':'already_recognized_or_no_pairs','entries':entries})
        return {'status':'no_change','pair_count':len(entries)//2}
    board=read(output/'project.kicad_pcb');changed=deepcopy(board);rename_pcb(changed,mapping)
    oldsnap=physical_snapshot(board,include_nets=True);newsnap=physical_snapshot(changed,include_nets=True)
    actions=[{'pad_uuid':uid,'field':'net','before':oldsnap[uid].get('net'),'after':v.get('net')}
             for uid,v in newsnap.items() if v.get('net')!=oldsnap[uid].get('net')]
    side=[];sch=[]
    for path in output.glob('*.kicad_sch'):
        if '-side-' in path.name and '-before' in path.name:continue  # immutable transaction backups
        doc=read(path);changes=rename_schematic(doc,mapping)
        if changes:side.append(dict(path=path,before=path.read_bytes(),after=doc));sch.append(dict(file=path.name,changes=changes))
    if entries and not sch and list(output.glob('*.kicad_sch')):raise ValueError('source_diffpair_schematic_definitions_not_found')
    dru=output/'project.kicad_dru';text=dru.read_text(encoding='utf8');new=text
    # Exact quoted net-name literals only. Ambiguous escaping is rejected.
    for old,replacement in mapping.items():
        if any(c in old+replacement for c in "'\\\""):raise ValueError('escaped_net_name_rule_mapping_unverified')
        new=new.replace("'"+old+"'","'"+replacement+"'")
    if new!=text:side.append(dict(path=dru,before=dru.read_bytes(),after_bytes=new.encode('utf8')))
    pro=output/'project.kicad_pro';project=json.loads(pro.read_text(encoding='utf-8-sig'))
    # Nonempty assignment patterns may intentionally use wildcards. Do not
    # guess their intended scope after a rename.
    settings=project.get('net_settings',{})
    if settings.get('netclass_patterns') or settings.get('netclass_assignments'):
        raise ValueError('netclass_assignment_rename_requires_explicit_scope_mapping')
    proposal={'schema':'jlc2kicad-net-renames/v1','entries':entries,'schematic_changes':sch,
              'schematic_status':'updated' if sch else 'not_present',
              'basis':BASIS,'policy':'names only; complete geometry and connectivity partition unchanged'}
    save(output/'net-rename-proposal.json',proposal)
    def prove(category,v):
        # New differential errors are retained only when their reported numeric
        # constraint exactly agrees with the generated source rule.
        if category!='violations':return None
        desc=v.get('description','')
        report=json.loads((output/'drc-conversion-report.json').read_text(encoding='utf8'))
        generated=[r for r in report.get('generated_rules',[]) if r.get('rule_type')=='10' and r.get('name','missing') in desc]
        if len(generated)!=1:return None
        typ=v.get('type');rule=generated[0]
        types={'track_width':'track_width','diff_pair_gap_out_of_range':'diff_pair_gap','diff_pair_gap':'diff_pair_gap'}
        target=types.get(typ)
        if target is None:return None
        numbers=re.search(r'(?:min|minimum) ([0-9.]+) mm; actual ([0-9.]+) mm',desc)
        if not numbers:return None
        constraints=[c for c in rule['constraints'] if c.startswith('(constraint '+target+' ')]
        if len(constraints)!=1:return None
        match=re.search(r'\(min ([0-9.]+)mm\)',constraints[0])
        if not match or abs(float(match[1])-float(numbers[1]))>.00005 or float(numbers[2])>=float(match[1]):return None
        return dict(classification='RULE_ALIGNED',verified=True,reason='Named source differential constraint now matches the source-defined pair',
                    evidence=dict(generated_rule=rule,source_rule_type='10',constraint=target,source_mm=float(match[1]),actual_mm=float(numbers[2])))
    result=transactional_stage(output,'diffpair-rename',actions,
        lambda b,a:rename_pcb(b,mapping),lambda label:run_drc(executable,output,label),
        allowed_fields=('net',),file_changes=side,renamed_nets=mapping,regression=lambda b,a:classified_regression(b,a,prove),
        verify=lambda b:all(value(n,'net') not in mapping for n in walk(b) if n))
    if result['status'] in ('success','no_change'):
        save(output/'net-rename-map.json',{**proposal,'status':'applied'})
    return {'status':result['status'],'report':'diffpair-rename-report.json'}
