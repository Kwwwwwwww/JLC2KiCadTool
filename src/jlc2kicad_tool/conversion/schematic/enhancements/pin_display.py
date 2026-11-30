"""Uniform symbol-level hiding and explicit pin font sizes; no pin rewiring."""
from copy import deepcopy
from types import SimpleNamespace
from .layout import S,nodes,one,value,number,uid,meta,by_parent,component,UNIT,FrameError,read
from jlc2kicad_tool.conversion.schematic.epro2_schematic import symbol_parts,symbol_origin,symbol_pins

def apply_pin_group(library,entries,kind):
    """entries are already uniquely associated (target pin, source ATTR)."""
    if not entries:raise FrameError('No associated pins')
    visibility=[r.data.get('valueVisible') for _,r in entries]
    if any(type(v) is not bool for v in visibility):raise FrameError('Pin visibility default unverified')
    if len(set(visibility))!=1:raise FrameError('Mixed pin visibility needs per-pin equivalent representation')
    sizes=[];unspecified=0
    for pin,row in entries:
        d=row.data
        if d.get('keyVisible') not in (None,False):raise FrameError('Visible pin attribute key unsupported')
        if any(d.get(k) not in (None,False) for k in ('underline','strikeout','italic','fontWeight')):
            raise FrameError('Pin decoration outside verified subset')
        target=one(one(one(pin,kind),'effects'),'font')
        if target is None or one(target,'size') is None:raise FrameError('Target pin font missing')
        if d.get('fontSize') is None:
            unspecified+=1
            continue
        size=number(d['fontSize'])*UNIT*.6
        if size<=0:raise FrameError('Pin requires explicit positive font size')
        sizes.append((target,round(max(.254,size),6)))
    # All preconditions validated before modifying this name/number group.
    control='pin_names' if kind=='name' else 'pin_numbers'
    configs=nodes(library,control)
    if len(configs)>1:raise FrameError('Duplicate symbol pin display controls')
    config=configs[0] if configs else [S(control)]
    config[:]=[x for x in config if not(x==S('hide') or isinstance(x,list) and x and str(x[0])=='hide')]
    if not visibility[0]:config.append([S('hide'),S('yes')])
    if not configs and not visibility[0]:library.append(config)
    for font,size in sizes:one(font,'size')[1:]=[size,size]
    return {'visible':visibility[0],'pins':len(entries),'sizes_mm':sorted(set(size for _,size in sizes)),
            'unspecified_sizes_retained':unspecified,'source_font_sizes_verified':unspecified==0}

def repair_pin_display(document,page,docs,project_library):
    out={'mapped':[],'diagnostics':[]};parents=by_parent(page)
    design=SimpleNamespace(lookup=lambda k,t:docs[k]);processed=set()
    targets={value(s,'uuid'):s for s in nodes(document,'symbol')}
    for row in page.records:
        if row.kind!='COMPONENT':continue
        try:
            inst=component(design,row,parents[row.identifier]);source=docs[inst.symbol]
            if meta(source).get('docType')!=2:continue
            target=targets.get(uid(page.uuid,'component',row.identifier))
            if target is None:continue
            libid=value(target,'lib_id')
            if libid in processed:continue
            processed.add(libid)
            source_pins=[r for r in source.records if r.kind=='PIN']
            if any(parents.get(k) for pin in source_pins for k in (f'{row.identifier}-{pin.identifier}',f'{row.identifier}{pin.identifier}')):
                raise FrameError('Instance pin overrides require effective display resolver')
            libs=[s for s in nodes(one(document,'lib_symbols'),'symbol') if s[1]==libid]
            if len(libs)!=1:raise FrameError('Missing/ambiguous pin library')
            library=libs[0];parts=symbol_parts(source);pins=symbol_pins(source,parts,symbol_origin(source));attrs=by_parent(source)
            entries={'name':[],'number':[]}
            for pin in pins:
                units=[u for u in nodes(library,'symbol') if u[1].endswith(f'_{pin.unit}_1')]
                matches=[p for u in units for p in nodes(u,'pin') if str(value(p,'number'))==pin.number]
                if len(matches)!=1 or str(value(matches[0],'name'))!=pin.name:raise FrameError('Pin text association ambiguous or overridden')
                for kind,keys in [('name',('Pin Name','NAME')),('number',('Pin Number','NUMBER'))]:
                    fields=[a for a in attrs[pin.row.identifier] if a.data.get('key') in keys]
                    if len(fields)!=1:raise FrameError('Pin attribute association ambiguous')
                    entries[kind].append((matches[0],fields[0]))
            changes=[]
            for kind,items in entries.items():
                try:
                    result=apply_pin_group(library,items,kind)
                    changes.append({'kind':kind,**result})
                except (ValueError,KeyError,TypeError) as exc:
                    out['diagnostics'].append({'record':row.identifier,'symbol':source.uuid,'kind':kind,'reason':str(exc)})
            if changes:
                short=libid.split(':',1)[-1];external=[s for s in nodes(project_library,'symbol') if s[1]==short]
                if len(external)!=1:raise FrameError('Missing/ambiguous external pin library')
                cloned=deepcopy(library);cloned[1]=short;external[0][:]=cloned
                out['mapped'].append({'record':row.identifier,'symbol':source.uuid,'lib_id':libid,'groups':changes})
        except (ValueError,KeyError,TypeError) as exc:
            out['diagnostics'].append({'record':row.identifier,'reason':str(exc)})
    return out

def pin_display_signature(folder):
    result={}
    for f in folder.glob('*.kicad_sch'):
        values=[]
        for lib in nodes(one(read(f),'lib_symbols') or [],'symbol'):
            controls=[]
            for key in ('pin_names','pin_numbers'):
                n=one(lib,key) or []
                controls.append(S('hide') in n or value(n,'hide')==S('yes'))
            for unit in nodes(lib,'symbol'):
                for pin in nodes(unit,'pin'):
                    sizes=[tuple(round(float(x),5) for x in one(one(one(one(pin,k),'effects'),'font'),'size')[1:]) for k in ('name','number')]
                    values.append((lib[1],unit[1],str(value(pin,'number')),str(value(pin,'name')),tuple(controls),tuple(sizes)))
        result[f.name]=sorted(values,key=repr)
    return result
