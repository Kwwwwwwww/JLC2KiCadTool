"""Restore source-proven schematic scope and PCB metadata in a guarded V2 step."""
from collections import Counter, defaultdict
from copy import deepcopy
import json
import math
import re
from uuid import NAMESPACE_URL, uuid5
from zipfile import ZipFile

from ...native.check_determinism import drc_multiset
from .epro_schematic_scope import inspect_scope
from ...kicad.kicad_document import S, nodes, one, prop, read, remove, render, set_prop, set_value, value, write


def leaf_sheets(output):
    root=read(output/'project.kicad_sch')
    leaves={}
    for sheet in nodes(root,'sheet'):
        name,path=prop(sheet,'Sheetname'),(output/prop(sheet,'Sheetfile')).resolve()
        if not name or name in leaves or not path.is_relative_to(output.resolve()):
            raise ValueError('target_sheet_association_not_unique')
        page=read(path)
        if nodes(page,'sheet') or nodes(page,'hierarchical_label') or nodes(sheet,'pin'):
            raise ValueError('target_hierarchical_ports_require_scoped_mapping')
        leaves[name]=(path,page)
    if not leaves:
        raise ValueError('target_flat_leaf_sheets_not_found')
    return leaves


def source_fields(evidence, symbol, effective):
    """Use authored instance properties, with imported device fields as fallback."""
    result={}
    pcb=evidence['pcb_fields']
    for p in nodes(symbol,'property'):
        name,text=p[1:3]
        if name in ('Reference','Footprint','Component Class'):
            continue
        explicit=pcb.get(name)
        if name=='Value' and explicit is None and text=='' and effective=='~':
            text=effective  # KiCad's netlist spelling of an empty symbol value.
        if explicit == '' and evidence['schematic_fields'].get(name)=='':
            set_prop(symbol,name,'')
            text=''
        if explicit is not None and str(explicit)!=text:
            continue
        result[name]=text
    return result


def library_aliases(output, leaves):
    from .schematic_symbol_coherence import _logical_name, _rewrite_definition, _signature
    import sexpdata

    libraries=nodes(read(output/'sym-lib-table'),'lib')
    entries=[(value(lib,'name'),value(lib,'uri').removeprefix('${KIPRJMOD}/')) for lib in libraries
             if value(lib,'uri').startswith('${KIPRJMOD}/')]
    definitions=defaultdict(list)
    actions=[]
    for alias,uri in entries:
        path=(output/uri).resolve()
        if not path.is_relative_to(output.resolve()) or not path.is_file():
            continue
        for definition in nodes(read(path),'symbol'):
            definitions[_logical_name(definition[1])].append((alias,definition[1],_signature(render(definition))))
    for path,page in leaves.values():
        cached={str(definition[1]):definition for definition in nodes(one(page,'lib_symbols') or [],'symbol')}
        for symbol in nodes(page,'symbol'):
            old=value(symbol,'lib_id')
            actual=value(symbol,'lib_name',old)
            if actual not in cached or ':' not in old:
                continue
            cache=cached[actual];item=old.partition(':')[2]
            signature=_signature(render(cache))
            matches=[(alias,name) for alias,name,sig in definitions[_logical_name(item)] if sig==signature]
            preferred=[m for m in matches if m[1]==item]
            matches=preferred or matches
            if len(matches)!=1:
                continue
            alias,new_item=matches[0]
            new=alias+':'+new_item
            if new==old and actual==old:
                continue
            if new not in cached:
                if actual!=old:
                    converted=sexpdata.loads(_rewrite_definition(render(cache),new_item,embedded=False))
                    converted[1]=new
                    one(page,'lib_symbols').append(converted)
                    cached[new]=converted
                else:
                    cache[1]=new
                    cached[new]=cache
            set_value(symbol,'lib_id',new)
            remove(symbol,'lib_name')
            actions.append({'file':path.name,'reference':prop(symbol,'Reference'),'old':old,'new':new,
                            'definition_signature':signature})
    return actions


def labels_for_network(page, old, new, anchor):
    """Restore a proven source net without moving its wires or existing labels."""
    local=nodes(page,'label')
    matches=[label for label in local if label[1]==old]
    if matches:
        for label in matches:
            label[0]=S('global_label')
            label[1]=new
            set_value(label,'shape',S('passive'))
        return [value(label,'uuid') for label in matches]
    point=anchor['point']
    if any(tuple(one(label,'at')[1:3])==point and label[1]!=new
           for label in local+nodes(page,'global_label') if one(label,'at')):
        return []
    uid=str(uuid5(NAMESPACE_URL,'epro-net-scope:'+str(value(page,'uuid'))+':'+anchor['key']))
    page.append([S('global_label'),new,[S('shape'),S('passive')],[S('at'),*point,0],
                 [S('effects'),[S('font'),[S('size'),1.27,1.27]],[S('justify'),S('left')]],
                 [S('uuid'),uid]])
    return [uid]


def plan_edits(output, scope, board, netlist, renames):
    layouts=leaf_sheets(output)
    alias_actions=library_aliases(output,layouts)
    candidates=defaultdict(list)
    for name,(_,page) in layouts.items():
        for symbol in nodes(page,'symbol'):
            ref=prop(symbol,'Reference')
            if ref and ref!='?' and not ref.startswith('#'):
                candidates[ref].append((name,symbol))
    symbols={ref:items[0] for ref,items in candidates.items() if len(items)==1}
    footprints={prop(fp,'Reference'):fp for fp in nodes(board,'footprint')}
    parts=defaultdict(list)
    for (_,ref),c in scope['components'].items():
        parts[ref].append(c)
    member_map=defaultdict(set)
    shifts=defaultdict(Counter)
    for (member,ref),c in scope['components'].items():
        if ref not in symbols or len(parts[ref])!=1:
            continue
        name,symbol=symbols[ref]
        member_map[member].add(name)
        obj=c['source_component']
        at=one(symbol,'at')
        shifts[name][(round(at[1]-.254*obj[3],6),round(at[2]+.254*obj[4],6))]+=1
    placements={}
    for page,counts in shifts.items():
        common=counts.most_common(2)
        if common[0][1]>=3 and common[0][1]>=.8*counts.total():
            placements[page]=common[0][0]
    units={}
    for (member,ref,unit),proof in scope.get('units',{}).items():
        pages=member_map[member]
        if len(pages)!=1:
            continue
        page,=pages
        if page not in placements:
            continue
        x,y=proof['source_component'][3:5]
        dx,dy=placements[page]
        point=(round(.254*x+dx,6), round(-.254*y+dy,6))
        hits=[(name,symbol) for name,symbol in candidates[ref] if name==page and value(symbol,'unit')==unit
              and math.dist(point,one(symbol,'at')[1:3])<=.001]
        if len(hits)==1:
            units[(member,ref,unit)]=(*hits[0],proof)

    proven_units=defaultdict(list)
    for (_,ref,_),bound in units.items():
        proven_units[ref].append(bound)
    multi_metadata={}
    for ref,total in scope.get('multi_unit_references',{}).items():
        if ref not in footprints or len(proven_units[ref])!=total or len(candidates[ref])!=total:
            continue
        fp_path=str(value(footprints[ref],'path')).rsplit('/',1)[-1]
        primary=[(page,symbol,proof) for page,symbol,proof in proven_units[ref]
                 if fp_path==value(symbol,'uuid')]
        if len(primary)==1:
            page,symbol,evidence=primary[0]
            multi_metadata[ref]=evidence
            symbols[ref]=(page,symbol)

    def target_for_pin(pin):
        ref=pin['reference']
        if ref in scope.get('multi_unit_references',{}):
            match=units.get((pin['source_member'],ref,pin['unit']))
            return match[:2] if match else None
        return symbols.get(ref)

    groups=defaultdict(list)
    for g in scope['groups']:
        for pin in g['pins']:
            groups[(pin['reference'],pin['pin'])].append((g,pin))
    edits={'library_aliases':alias_actions,'fields':[],'network_labels':[], 'isolated_pad_nets':[],
           'diagnostics':list(scope['diagnostics']),'schematic_registration_mm':placements,
           'drawing_frames':[], 'matched_multi_units':{ref:len(items) for ref,items in proven_units.items()}}
    from .schematic_symbol_coherence import _logical_name

    for frame in scope.get('drawing_frames',[]):
        pages=member_map[frame['member']]
        if len(pages)!=1:
            continue
        page,=pages
        if page not in placements or not frame['symbol_name']:
            continue
        x,y=frame['component'][3:5]
        dx,dy=placements[page]
        point=(.254*x+dx,-.254*y+dy)
        hits=[symbol for symbol in nodes(layouts[page][1],'symbol')
              if prop(symbol,'Reference') in ('','?') and not nodes(symbol,'pin')
              and _logical_name(str(value(symbol,'lib_id')).partition(':')[2])==frame['symbol_name']
              and math.dist(point,one(symbol,'at')[1:3])<=.001]
        if len(hits)==1 and str(value(hits[0],'on_board'))!='no':
            set_value(hits[0],'on_board',S('no'))
            edits['drawing_frames'].append({**frame,'target_uuid':value(hits[0],'uuid')})
    effective={value(comp,'ref'):value(comp,'value') for comp in nodes(one(netlist,'components') or [],'comp')}
    for ref,(_,symbol) in symbols.items():
        if ref not in footprints or (ref not in multi_metadata and len(parts[ref])!=1):
            continue
        evidence=multi_metadata[ref] if ref in multi_metadata else parts[ref][0]
        fp=footprints[ref]
        if value(fp,'path')=='' or not str(value(fp,'path')).endswith('/'+str(value(symbol,'uuid'))):
            continue
        for name,text in source_fields(evidence,symbol,effective.get(ref)).items():
            before=prop(fp,name,None)
            if before!=text:
                set_prop(fp,name,text)
                added=next(p for p in nodes(fp,'property') if p[1]==name)
                if before is None:
                    set_value(added,'layer','F.Fab')
                    set_value(added,'uuid',str(uuid5(NAMESPACE_URL,'epro-footprint-field:'+str(value(fp,'uuid'))+':'+name)))
                    set_value(added,'hide',S('yes'))
                    effects=one(added,'effects')
                    effects[:]=[x for x in effects if not isinstance(x,list) or str(x[0])!='hide']
                edits['fields'].append({'reference':ref,'field':name,'before':before,'after':text,
                                        'source_pair':evidence['source_pair']})

    for net in nodes(one(netlist,'nets') or [],'net'):
        old=value(net,'name')
        pins=[(value(pin,'ref'),str(value(pin,'pin'))) for pin in nodes(net,'node')]
        proven=[]
        for ref,number in pins:
            matches=groups[(ref,number)]
            if len(matches)==1 and target_for_pin(matches[0][1]):
                g,pin=matches[0]
                if pin['matched_pcb']:
                    proven.append((g,pin))
        if not proven:
            continue
        if (len(pins)==len(proven)==1 and old.startswith('unconnected-(')):
            g,pin=proven[0]
            if pin['pcb_nets']==[''] and len(g['pins'])==1 and not g['wires'] and not g['markers']:
                pads=[p for p in nodes(footprints[pin['reference']],'pad') if str(p[1])==pin['pin']]
                if len(pads)==1 and not value(pads[0],'net'):
                    set_value(pads[0],'net',old)
                    edits['isolated_pad_nets'].append({'pad_uuid':value(pads[0],'uuid'),'source':pin,'target_net':old})
            continue
        desired={g['canonical_net'] for g,pin in proven}
        if len(desired)!=1 or None in desired:
            edits['diagnostics'].append({'net':old,'reason':'source_net_not_unique','pins':pins})
            continue
        raw,=desired
        new=renames.get(raw,raw)
        if old==new:
            continue
        local=old.rsplit('/',1)[-1]
        for g,pin in proven:
            aliases={w['net_attribute'][4] for w in g['wires'] if w['net_attribute']}
            has_marker=bool(g['markers'])
            # Named aliases require authored wire names. Anonymous target nets
            # need an actual authored physical group, global symbol or wire.
            named=local==new or any(renames.get(a,a)==local for a in aliases)
            if not named and not (old.startswith('Net-(') and (g['wires'] or has_marker or len(g['pins'])>1)):
                continue
            page,symbol=target_for_pin(pin)
            if pin['source_member'] not in member_map or member_map[pin['source_member']]!={page} or page not in placements:
                continue
            dx,dy=placements[page]
            x,y=pin['position']
            anchor={'point':(round(x*.254+dx,6),round(-y*.254+dy,6)),
                    'key':str(value(symbol,'uuid'))+':'+pin['pin']}
            file,doc=layouts[page]
            if old.startswith('/') and not old.startswith('/'+page+'/'):
                continue
            uuids=labels_for_network(doc,local,new,anchor)
            if uuids:
                edits['network_labels'].append({'file':file.name,'uuids':uuids,'before':old,'after':new,
                                                'source_net':raw,'source_pin':pin,'source_wires':g['wires'],
                                                'source_markers':g['markers']})
                break
    global_names={label[1] for _,doc in layouts.values() for label in nodes(doc,'global_label')}
    for page,(path,doc) in layouts.items():
        for label in nodes(doc,'label'):
            name=label[1]
            if name not in global_names:
                continue
            groups_with_label=[g for g in scope['groups'] if any(member_map.get(w['member'])=={page}
                and w['net_attribute'] and renames.get(w['net_attribute'][4],w['net_attribute'][4])==name for w in g['wires'])]
            if not groups_with_label or any(renames.get(g['canonical_net'],g['canonical_net'])!=name for g in groups_with_label):
                continue
            label[0]=S('global_label')
            set_value(label,'shape',S('passive'))
            edits['network_labels'].append({'file':path.name,'uuids':[value(label,'uuid')],'before':name,'after':name,
                                            'source_wires':[w for g in groups_with_label for w in g['wires']]})
    return edits,layouts


def verify_erc(before, after):
    def findings(report):
        return Counter((v.get('type'),v.get('severity'),
                        tuple(sorted(x.get('uuid','') for x in v.get('items',[]))))
                       for page in report['sheets'] for v in page['violations'])
    return [{'type':k[0],'severity':k[1],'uuids':list(k[2]),'count':n}
            for k,n in (findings(after)-findings(before)).items()]


def analyse(outputs, executable, stem):
    from ...native.backend import run_kicad

    commands={
        'netlist':['sch','export','netlist','--format','kicadsexpr','-o',stem+'.net','project.kicad_sch'],
        'erc':['sch','erc','--format','json','--severity-all','-o',stem+'-erc.json','project.kicad_sch'],
        'drc':['pcb','drc','--all-track-errors','--schematic-parity','--severity-all','--format','json',
               '-o',stem+'-drc.json','project.kicad_pcb'],
    }
    for args in commands.values():
        command=run_kicad(executable,args,outputs,outputs/'.kicad_runtime')
        if command.exit_code:
            raise ValueError('editability_analysis_failed:'+command.stderr)
    parsed=lambda name:json.loads((outputs/(stem+'-'+name+'.json')).read_text(encoding='utf-8-sig'))
    return read(outputs/(stem+'.net')),parsed('erc'),parsed('drc')


def audit_paired_nets(board, netlist):
    selected=defaultdict(set)
    for n in nodes(one(netlist,'nets') or [],'net'):
        for pin in nodes(n,'node'):
            selected[(value(pin,'ref'),str(value(pin,'pin')))].add(value(n,'name'))
    mismatches=[]
    checked=0
    for f in nodes(board,'footprint'):
        if not value(f,'path'):
            continue
        ref=prop(f,'Reference')
        for pad in nodes(f,'pad'):
            number=str(pad[1])
            if not number or str(pad[2])=='np_thru_hole':
                continue
            expected=selected[(ref,number)]
            actual=value(pad,'net')
            if not actual and not expected:
                continue
            checked+=1
            if {actual}!=expected:
                mismatches.append({'reference':ref,'pin':number,'pcb_net':actual,'schematic_nets':sorted(expected)})
    return {'checked':checked,'mismatches':mismatches}


def connected_pin_types(scope, layouts, baseline):
    """Undo an inferred no-connect only for a source-proven connected pin."""
    symbols=defaultdict(list)
    for _,page in layouts.values():
        for symbol in nodes(page,'symbol'):
            symbols[prop(symbol,'Reference')].append((symbol,page))
    emitted={(m['reference'],m['pin']):m for m in baseline['mismatches']
             if len(m['schematic_nets'])==1 and m['schematic_nets'][0].startswith('unconnected-(')}
    overrides,proof={},[]
    for group in scope['groups']:
        if not group['wires'] or len(group['pins'])<2 or not group['canonical_net']:
            continue
        for pin in group['pins']:
            key=(pin['reference'],pin['pin'])
            targets=symbols[key[0]]
            if (key not in emitted or len(targets)!=1 or pin.get('source_pin_type')!='Undefined'
                    or pin.get('source_explicit_no_connect') or not pin['matched_pcb']
                    or pin['pcb_nets']!=[group['canonical_net']]):
                continue
            symbol,page=targets[0]
            lib_id=value(symbol,'lib_name',value(symbol,'lib_id'))
            definitions=[d for d in nodes(one(page,'lib_symbols') or [],'symbol') if d[1]==lib_id]
            from ...kicad.kicad_document import walk
            pins=[p for d in definitions for p in walk(d) if p and str(p[0])=='pin'
                  and str(value(p,'number'))==pin['pin']]
            if len(pins)!=1 or str(pins[0][1])!='no_connect':
                continue
            overrides[key]=('unspecified','source_undefined_pin_is_wired_and_PCB_net_agrees')
            proof.append({'source_pin':pin,'wires':group['wires'],'target':emitted[key]})
    return overrides,proof


def repair_empty_footprint_link(scope, layouts, board):
    footprints=defaultdict(set)
    by_ref={prop(f,'Reference'):f for f in nodes(board,'footprint')}
    for (_,ref),component in scope['components'].items():
        source_id=component['source_pair']['pcb']['footprint_id']
        if source_id and ref in by_ref:
            footprints[source_id].add(str(by_ref[ref][1]))
    source_only={c['designator']:c for c in scope['schematic_only'] if c['designator'] and c['footprint_id']}
    actions=[]
    for _,doc in layouts.values():
        for sym in nodes(doc,'symbol'):
            ref=prop(sym,'Reference')
            source=source_only.get(ref)
            old=prop(sym,'Footprint')
            if not source or ref in by_ref or not old.endswith(':'):
                continue
            matches=footprints[source['footprint_id']]
            if len(matches)==1:
                target,=matches
                if target.startswith(old):
                    set_prop(sym,'Footprint',target)
                    actions.append({'reference':ref,'old':old,'new':target,'source_schematic':source,
                                    'basis':'same authored footprint identity as local library template'})
    return actions


def repair_library_circles(source, scope, board, drc, output, *, permit_variants=False):
    """Synchronize a source-backed library circle rounded differently on import."""
    from ...verify.epro_source_parity import strict_rows
    from hashlib import sha256

    footprints=nodes(board,'footprint')
    ids={value(f,'uuid'):f for f in footprints}
    components=defaultdict(list)
    for (_,ref),component in scope['components'].items():
        components[ref].append(component['source_pair']['pcb']['footprint_id'])
    actions=[]
    rewritten={}
    with ZipFile(source) as archive:
        for f in drc.get('violations',[]):
            if f['type']!='lib_footprint_mismatch' or len(f['items'])!=1:
                continue
            uid=f['items'][0]['uuid']
            footprint=ids[uid]
            name=str(footprint[1])
            catalog,item=name.partition(':')[::2]
            templates=[lib for lib in nodes(read(output/'fp-lib-table'),'lib') if value(lib,'name')==catalog]
            refs=[prop(fp,'Reference') for fp in footprints if fp[1]==footprint[1]]
            reference=prop(footprint,'Reference')
            if len(templates)!=1 or len(components[reference])!=1:
                continue
            source_id,=components[reference]
            shared=len(refs)>1
            if shared:
                if (not permit_variants or any(len(components[ref])!=1 for ref in refs)
                        or sum(components[ref][0]==source_id for ref in refs)!=1):
                    continue
            uri=value(templates[0],'uri')
            if not uri.startswith('${KIPRJMOD}/'):
                continue
            path=(output/uri.removeprefix('${KIPRJMOD}/')/(item+'.kicad_mod')).resolve()
            if not path.is_relative_to(output.resolve()) or not path.is_file():
                continue
            target=read(path)
            records=strict_rows(archive,f'FOOTPRINT/{source_id}.efoo')
            canvases=[r for r in records if r[0]=='CANVAS']
            if len(canvases)!=1:
                continue
            canvas,=canvases
            for record in records:
                if not (len(record)==8 and record[0]=='POLY' and record[4]==3 and not record[3]
                        and len(record[6])==4 and record[6][0]=='CIRCLE'):
                    continue
                _,x,y,r=record[6]
                center=((x-canvas[1])*.0254,-(y-canvas[2])*.0254)
                expected=tuple(round(v/.0005)*.0005 for v in center)
                radius=r*.0254
                def hits(doc):
                    candidates=[]
                    for circle in nodes(doc,'fp_circle'):
                        if value(circle,'layer')!='F.SilkS':
                            continue
                        a,b=[one(circle,k)[1:3] for k in ('center','end')]
                        if (math.dist(a,center)<=.00051 and abs(math.dist(a,b)-radius)<=.00001
                                and abs(value(one(circle,'stroke') or [],'width',0)-record[5]*.0254)<=.00026):
                            candidates.append(circle)
                    return candidates
                placed, library=hits(footprint),hits(target)
                if len(placed)!=1 or len(library)!=1:
                    continue
                a,b=placed[0],library[0]
                if math.dist(one(a,'center')[1:3],expected)>1e-8:
                    continue
                old=[one(b,k)[1:3] for k in ('center','end')]
                new=[one(a,k)[1:3] for k in ('center','end')]
                if old==new or max(math.dist(l,r) for l,r in zip(old,new))>.00051:
                    continue
                for key,coords in zip(('center','end'),new):
                    set_value(b,key,*coords)
                action={'reference':reference,'footprint_uuid':uid,'source_footprint':source_id,
                        'source_record':record,'source_center_mm':center,'before':old,'after':new,
                        'board_unchanged':True}
                destination=path
                if shared:
                    signature=sha256(json.dumps([source_id,item,new],ensure_ascii=False).encode('utf8')).hexdigest()[:12]
                    variant=f'{item}__src_{signature}'
                    target[1]=variant
                    destination=path.with_name(variant+'.kicad_mod')
                    if destination.exists() and read(destination)!=target:
                        raise ValueError('source_footprint_variant_name_collision')
                    action.update(previous_lib_id=name,new_lib_id=f'{catalog}:{variant}',
                                  shared_library_references=sorted(refs),
                                  other_source_footprints={ref:components[ref][0] for ref in refs if ref!=reference})
                action['library_file']=str(destination.relative_to(output))
                actions.append(action)
                rewritten[destination]=target
                if shared:
                    # A shared variant is accepted only for one uniquely
                    # proven difference. Verify the full result with native DRC.
                    break
    return actions,rewritten


def apply_library_variants(board, schematic_documents, actions):
    """Change only the library reference of a verified board/symbol instance."""
    footprints={value(fp,'uuid'):fp for fp in nodes(board,'footprint')}
    writes=[]
    for action in actions:
        if 'new_lib_id' not in action:
            continue
        fp=footprints.get(action['footprint_uuid'])
        old=action['previous_lib_id']
        if fp is None or fp[1]!=old or prop(fp,'Reference')!=action['reference']:
            raise ValueError('stale_source_footprint_variant')
        symbol_id=value(fp,'path').rsplit('/',1)[-1]
        matches=[s for page in schematic_documents for s in nodes(page,'symbol')
                 if value(s,'uuid')==symbol_id and prop(s,'Reference')==action['reference']]
        if not symbol_id or len(matches)!=1 or prop(matches[0],'Footprint')!=old:
            raise ValueError('source_footprint_variant_symbol_association_not_unique')
        writes.append((fp,matches[0],action['new_lib_id']))
    for fp,symbol,library_id in writes:
        fp[1]=library_id
        set_prop(symbol,'Footprint',library_id)


def stabilize_schematic_metadata(source_identity, board, root, pages):
    """Stabilize generated schematic identities while preserving references."""
    from ...native.check_determinism import key
    from ...kicad.kicad_document import walk

    if not source_identity or any(nodes(page,'sheet') for page in pages.values()):
        raise ValueError('verified_flat_schematic_hierarchy_required')
    documents=(board,root,*pages.values())
    references=Counter(token for document in documents for node in walk(document)
                       for item in node if isinstance(item,str) for token in item.split('/'))
    drawables={'rectangle','text','wire','junction','label','global_label','no_connect'}
    retained=Counter()
    old_to_new={}
    seen_names=set()
    source_key=f'jlc2kicad/v2/schematic/{source_identity}/'
    def uid(role):
        return str(uuid5(NAMESPACE_URL,source_key+role))
    def register(node, role):
        old=value(node,'uuid')
        if not old or old in old_to_new:
            raise ValueError('generated_schematic_identity_not_unique')
        old_to_new[old]=uid(role)
        return node,old_to_new[old]

    identities=[register(root,'root')]
    for sheet in nodes(root,'sheet'):
        name=prop(sheet,'Sheetfile')
        if name not in pages or name in seen_names:
            raise ValueError('generated_schematic_sheet_identity_not_unique')
        seen_names.add(name)
        identities.extend((register(sheet,'sheet-link/'+name),register(pages[name],'sheet-document/'+name)))
    if seen_names!=pages.keys():
        raise ValueError('schematic_page_not_in_root')
    physical_links={str(value(fp,'path')).rsplit('/',1)[-1] for fp in nodes(board,'footprint')}
    generated=[]
    reserved_refs=set()
    for name,page in sorted(pages.items()):
        for symbol in nodes(page,'symbol'):
            ref=prop(symbol,'Reference')
            match=re.fullmatch(r'#(PWR|SHORT)[0-9]+',ref)
            if not match or str(value(symbol,'on_board'))!='no' or prop(symbol,'Footprint'):
                reserved_refs.add(ref)
                continue
            if value(symbol,'uuid') in physical_links:
                raise ValueError('generated_reference_unexpectedly_linked_to_pcb')
            at=value(symbol,'at')
            if not isinstance(at,(int,float)) or not value(symbol,'lib_id'):
                raise ValueError('generated_schematic_symbol_identity_unavailable')
            position=one(symbol,'at')[1:]
            signature=key((name,position,value(symbol,'unit'),value(symbol,'lib_id'),prop(symbol,'Value')))
            generated.append((match[1],signature,ref,symbol))
    if len({(i[0],i[1]) for i in generated})!=len(generated):
        raise ValueError('generated_schematic_symbols_at_identical_location')
    counts=Counter()
    aliases=[]
    for family,signature,old,node in sorted(generated,key=lambda x:(x[0],x[1])):
        counts[family]+=1
        ref=f'#{family}{counts[family]:04d}'
        if ref in reserved_refs:
            raise ValueError('automatic_reference_conflicts_with_authored_symbol')
        identity=register(node,'automatic-symbol/'+family+'/'+signature)
        identities.append(identity)
        pin_numbers=[p[1] for p in nodes(node,'pin')]
        if len(set(pin_numbers))!=len(pin_numbers):
            raise ValueError('generated_schematic_pin_number_not_unique')
        for pin in nodes(node,'pin'):
            identities.append(register(pin,'automatic-pin/'+family+'/'+signature+'/'+str(pin[1])))
        aliases.append((node,old,ref))

    # Native pin identities can be assigned in the source container's
    # traversal order. Rebind unreferenced pins to the symbol and pin number.
    # Drawables have no footprint association; a referenced UUID is preserved.
    for name,page in sorted(pages.items()):
        occurrences=Counter()
        for element in page:
            if not isinstance(element,list) or not element or str(element[0]) not in drawables:
                continue
            kind=str(element[0])
            identity=one(element,'uuid')
            if not identity or references[value(element,'uuid')]!=1:
                retained[kind]+=1
                continue
            signature=key([child for child in element if child is not identity])
            occurrences[signature]+=1
            identities.append(register(element,f'drawable/{name}/{signature}/{occurrences[signature]}'))
        for symbol in nodes(page,'symbol'):
            symbol_id=value(symbol,'uuid')
            if symbol_id in old_to_new:
                continue  # Pins of generated power/short symbols already have identities.
            pins=nodes(symbol,'pin')
            if not symbol_id or len({p[1] for p in pins})!=len(pins):
                retained['pin']+=len(pins)
                continue
            for pin in pins:
                old=value(pin,'uuid')
                if not old or references[old]!=1:
                    retained['pin']+=1
                    continue
                identities.append(register(pin,'symbol-pin/'+symbol_id+'/'+str(pin[1])))

    for node,new in identities:
        set_value(node,'uuid',new)
    for document in documents:
        for part in walk(document):
            if part and str(part[0])=='path' and len(part)>1 and isinstance(part[1],str):
                tokens=part[1].split('/')
                part[1]='/'.join(old_to_new.get(t,t) for t in tokens)
    for node,old,ref in aliases:
        set_prop(node,'Reference',ref)
        for part in walk(one(node,'instances') or []):
            if part and str(part[0])=='reference' and len(part)==2 and part[1]==old:
                part[1]=ref
    for page in pages.values():
        symbols=nodes(page,'symbol')
        for symbol in symbols:
            pins=nodes(symbol,'pin')
            if len({p[1] for p in pins})==len(pins):
                positions=[i for i,n in enumerate(symbol) if isinstance(n,list) and n and str(n[0])=='pin']
                for index,pin in zip(positions,sorted(pins,key=lambda n:str(n[1]))):
                    symbol[index]=pin
    independent=drawables|{'sheet','symbol'}
    for page in (root,*pages.values()):
        positions=[i for i,node in enumerate(page) if isinstance(node,list) and node and str(node[0]) in independent]
        for index,node in zip(positions,sorted((page[i] for i in positions),key=key)):
            page[index]=node
    return {'automatic_references':dict(counts),'path_identity_count':len(identities),
            'authored_component_identifiers_preserved':True,'sort_unique_pins':True,
            'stable_unlinked_schematic_metadata':True,'retained_unverified_metadata':dict(retained)}


def repair_editability(source, pcb_id, output, executable):
    """Run inside the step-local lock. The caller restores files on failure."""
    from ...kicad.physical_geometry import compare_physical, physical_snapshot
    from ...verify.epro_acceptance import acceptance_policy
    from ..repair.epro_repair import graphic_snapshot, save
    from ...verify.epro_source_parity import audit_source_parity, parity_proof

    label='source-editability'
    report_name=label+'-report.json'
    try:
        if not (output/'project.kicad_sch').is_file():
            return {'status':'no_change','reason':'no_schematic'}
        scope=inspect_scope(source,pcb_id)
        path=output/'project.kicad_pcb'
        board=read(path)
        before_board=deepcopy(board)
        net,erc_before,drc_before=analyse(output,executable,label+'-before')
        rename=output/'net-rename-map.json'
        renames={r['old']:r['new'] for r in json.loads(rename.read_text(encoding='utf-8'))['entries']} if rename.is_file() else {}
        edits,layouts=plan_edits(output,scope,board,net,renames)
        edits['schematic_only_library_links']=repair_empty_footprint_link(scope,layouts,board)
        edits['footprint_library_rounding'],libraries=repair_library_circles(source,scope,board,drc_before,output)
        result={'status':'candidate','report':report_name,'basis':scope['basis'],'data_modifications':edits}
        save(output/report_name,result)
        for file,doc in [*layouts.values(),*libraries.items()]:
            write(file,doc)
        write(path,board)
        actual=read(path)
        before=physical_snapshot(before_board,include_nets=True)
        after=physical_snapshot(actual,include_nets=True)
        for row in edits['isolated_pad_nets']:
            uid=row['pad_uuid']
            before[uid]['net']=after[uid]['net']
        geometry=compare_physical(before,after)
        if geometry['status']!='success' or graphic_snapshot(before_board)!=graphic_snapshot(actual):
            raise ValueError('editability_modified_board_geometry')
        net,erc_after,drc_after=analyse(output,executable,label+'-after')
        save(output/(label+'-before.json'),drc_before)
        save(output/(label+'-after.json'),drc_after)
        policy=acceptance_policy(source,output)
        source_parity=audit_source_parity(source,pcb_id,output,actual,policy)
        parity=[{'violation':v,'proof':parity_proof(policy,v,source_parity,actual)}
                for v in drc_after['schematic_parity']]
        reconciled={r['footprint_uuid'] for r in edits['footprint_library_rounding']}
        baseline={**drc_before,'schematic_parity':[],
                  'violations':[v for v in drc_before['violations'] if not (v['type']=='lib_footprint_mismatch'
                                and any(i['uuid'] in reconciled for i in v['items']))]}
        same_drc=drc_multiset(baseline)==drc_multiset({**drc_after,'schematic_parity':[]})
        added_erc=verify_erc(erc_before,erc_after)
        net_audit=audit_paired_nets(actual,net)
        erc_kinds=lambda d:dict(Counter(v['type'] for page in d['sheets'] for v in page['violations']))
        erc_counts=erc_kinds(erc_after)
        result.update(geometry=geometry,pcb_drc_unchanged=same_drc,paired_nets=net_audit,parity=parity,
                      erc={'before':erc_kinds(erc_before),'after':erc_counts,'new_findings':added_erc})
        if not same_drc or added_erc or net_audit['mismatches'] or any(not p['proof'] for p in parity):
            result.update(status='rolled_back',reason='editability_parity_erc_or_pcb_regression')
        elif erc_counts.get('lib_symbol_issues') or erc_counts.get('footprint_link_issues'):
            result.update(status='rolled_back',reason='editability_unresolved_library_link')
        else:
            result['status']='success'
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, IndexError) as error:
        result={'status':'rolled_back','reason':str(error),'report':report_name}
    save(output/report_name,result)
    return result
