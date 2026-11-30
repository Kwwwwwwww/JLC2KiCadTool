"""Flat V2 schematic connectivity from authored wire, pin and short records."""
from collections import defaultdict
import json
from zipfile import ZipFile

from ...source.epro_links import build_design_link_manifest
from ...verify.epro_source_parity import source_sheets, strict_rows


def source_multi_units(manifest):
    """One package with the same authored identity/device and distinct parts."""
    from ...kicad.kicad_reconcile import _physical_pair_index

    by_ref, ambiguous, _ = _physical_pair_index(manifest)
    result = {}
    for ref, pair in by_ref.items():
        units = pair.get("schematic_units", [])
        source = pair["pcb"]
        if (len(units) < 2 or ref in ambiguous or not source["unique_id"] or not source["device_id"]
                or any((u["unique_id"], u["device_id"]) != (source["unique_id"], source["device_id"])
                       for u in units)
                or len({u["component_name"] for u in units}) != len(units)):
            continue
        result[ref] = pair
    return result


def drawing_frame(kind, pins, instance, device):
    # KiCad's EasyEDA Pro parser enum defines 20 as SHEET_SYMBOL. Authored
    # drawing frames have no annotated physical identity, pins or footprint.
    return (kind == 20 and not pins and not instance.get("Designator") and not instance.get("Unique ID")
            and not instance.get("Footprint") and not device.get("Footprint"))


def rotate(x, y, degrees):
    if degrees % 90:
        raise ValueError('non_cardinal_symbol_rotation')
    return ((x,y),(-y,x),(-x,-y),(y,-x))[(int(degrees)//90)%4]


def pin_position(component, pin):
    x,y=rotate(pin[4],pin[5],component[5])
    if component[6] not in (0,1):
        raise ValueError('unknown_source_symbol_mirror')
    if component[6]:
        x=-x
    return round(x+component[3],7),round(y+component[4],7)


def unique_net(pcb, explicit):
    names={name for name in [*pcb,*explicit] if name}
    return next(iter(names)) if len(names)==1 else None


def source_symbol(symbol_rows, unit):
    head=[r[1] for r in symbol_rows if r[0]=='HEAD']
    if len(head)!=1 or any(head[0].get(k,0)!=0 for k in ('originX','originY')):
        raise ValueError('unsupported_symbol_origin')
    parts=[i for i,r in enumerate(symbol_rows) if r[0]=='PART']
    selected=[i for i in parts if symbol_rows[i][1]==unit]
    if len(selected)!=1:
        raise ValueError('source_symbol_unit_not_unique')
    start,=selected
    stop=next((i for i in parts if i>start),len(symbol_rows))
    unit_rows=symbol_rows[start:stop]
    pin_numbers=defaultdict(list)
    for row in unit_rows:
        if row[0]=='ATTR' and row[3] in ('NUMBER','Pin Number'):
            pin_numbers[row[2]].append(str(row[4]))
    pins=[]
    for row in unit_rows:
        if row[0]=='PIN':
            numbers=pin_numbers[row[1]]
            if len(numbers)!=1:
                raise ValueError('source_pin_number_not_unique')
            pins.append((numbers[0],row))
    return head[0]['symbolType'],pins


def wire_segments(wire):
    paths=wire[2]
    if paths and not isinstance(paths[0],list):
        paths=[paths]
    for path in paths:
        if len(path)<4 or len(path)%2 or any(type(coord) not in (int,float) for coord in path):
            raise ValueError('unsupported_schematic_wire_path')
        points=list(zip(path[::2],path[1::2]))
        # V2 uses an equal-endpoint WIRE to attach a named net directly to a pin.
        yield from zip(points,points[1:])


def on_segment(point, start, end):
    x,y=point
    a,b=start
    c,d=end
    return (min(a,c)<=x<=max(a,c) and min(b,d)<=y<=max(b,d)
            and abs((x-a)*(d-b)-(y-b)*(c-a))<=1e-7)


class Connections:
    def __init__(self):
        self.parents={}

    def root(self, item):
        if item not in self.parents:
            self.parents[item]=item
        while self.parents[item]!=item:
            self.parents[item]=self.parents[self.parents[item]]
            item=self.parents[item]
        return item

    def join(self, a, b):
        self.parents[self.root(b)]=self.root(a)


def inspect_scope(source, pcb_id):
    """Only expand a schematic with explicit flat source pages and resolved devices."""
    with ZipFile(source) as archive:
        schematic_id,sheets=source_sheets(archive,pcb_id)
        project=json.loads(archive.read('project.json'))
        manifest=build_design_link_manifest(source,schematic_id,pcb_id)
        pcb_rows=strict_rows(archive,f'PCB/{pcb_id}.epcb')
        pcb_attrs=defaultdict(dict)
        assignments=defaultdict(set)
        for row in pcb_rows:
            if row[0]=='COMPONENT' and len(row)>7 and isinstance(row[7],dict):
                pcb_attrs[row[1]].update(row[7])
            if row[0]=='ATTR' and len(row)>8:
                pcb_attrs[row[3]][row[7]]=row[8]
            if row[0]=='PAD_NET' and len(row)>=4 and row[2]!='':
                assignments[(row[1],str(row[2]))].add(str(row[3] or ''))
        pairs={(p['schematic']['source_file'],p['schematic']['object_id']):p for p in manifest['pairs']}
        multi=source_multi_units(manifest)
        for pair in multi.values():
            for unit in pair['schematic_units']:
                pairs[(unit['source_file'],unit['object_id'])]=pair
        graph=Connections()
        pin_info={}
        markers=[]
        wire_info={}
        components={}
        units={}
        frames=[]
        libraries={}
        library_pin_attrs={}
        diagnostics=[]
        for member, rows in sheets.items():
            attrs=defaultdict(dict)
            for row in rows:
                if row[0]=='ATTR':
                    attrs[row[2]][row[3]]=row
            positions=defaultdict(list)
            segments=[]
            for row in rows:
                identity=(member,row[1]) if len(row)>1 else None
                if row[0]=='WIRE':
                    key=(*identity,'wire')
                    graph.root(key)
                    label=attrs[row[1]].get('NET')
                    wire_info[key]={'record':row,'net_attribute':label}
                    for a,b in wire_segments(row):
                        segments.append((a,b,key))
                        positions[a].append(key)
                        positions[b].append(key)
                if row[0]!='COMPONENT':
                    continue
                instance={k:r[4] for k,r in attrs[row[1]].items()}
                device_id=instance.get('Device')
                if not device_id:
                    continue
                device=project['devices'][device_id]['attributes']
                symbol_id=instance.get('Symbol') or device.get('Symbol')
                if symbol_id not in libraries:
                    libraries[symbol_id]=strict_rows(archive,f'SYMBOL/{symbol_id}.esym')
                    pin_attrs=defaultdict(dict)
                    for item in libraries[symbol_id]:
                        if item[0]=='ATTR' and len(item)>4:
                            pin_attrs[item[2]][item[3]]=item[4]
                    library_pin_attrs[symbol_id]=pin_attrs
                try:
                    kind,pins=source_symbol(libraries[symbol_id],row[2])
                    if kind in (17,19):
                        raise RuntimeError('source_hierarchical_symbols_require_scoped_port_mapping')
                    endpoints=[(number,pin_position(row,pin),pin) for number,pin in pins]
                except (ValueError,IndexError,TypeError) as exc:
                    diagnostics.append({'member':member,'component':row,'reason':str(exc)})
                    continue
                pair=pairs.get(identity)
                net_marker=instance.get('Global Net Name') or device.get('Global Net Name')
                if kind==18 and (not net_marker or len(endpoints)!=1):
                    # Some type-18 records omit the explicit attribute. Require
                    # their authored name and a coincident WIRE NET to agree.
                    name=instance.get('Name')
                    touching={attrs[w[1]]['NET'][4] for w in rows if w[0]=='WIRE' and 'NET' in attrs[w[1]]
                              and len(endpoints)==1 and any(on_segment(endpoints[0][1],a,b) for a,b in wire_segments(w))}
                    if not name or touching!={name}:
                        diagnostics.append({'member':member,'component':row,'reason':'global_network_symbol_unverified'})
                        continue
                    net_marker=name
                if kind==22 and len(endpoints)!=2:
                    diagnostics.append({'member':member,'component':row,'reason':'short_symbol_not_two_pins'})
                    continue
                ref=instance.get('Designator')
                if drawing_frame(kind,pins,instance,device):
                    frames.append({'member':member,'component':row,'symbol_id':symbol_id,
                                   'symbol_name':instance.get('Name') or device.get('Name'),
                                   'type':kind})
                part_names=[r[1] for r in libraries[symbol_id] if r[0]=='PART']
                part_number=part_names.index(row[2])+1
                if pair:
                    pcb_component=pair['pcb']['object_id']
                    proof={'source_component':row,'schematic_fields':{**device,**instance},
                           'pcb_fields':pcb_attrs[pcb_component], 'source_pair':pair, 'unit':part_number}
                    if ref in multi:
                        units[(member,ref,part_number)]=proof
                    else:
                        components[(member,ref)]=proof
                keys=[]
                for number,pos,pin in endpoints:
                    key=(*identity,pin[1])
                    graph.root(key)
                    positions[pos].append(key)
                    keys.append(key)
                    if kind==18:
                        markers.append((key,{'kind':'global','name':net_marker,'component':row,'pin':pin}))
                    if kind!=2 or not ref:
                        continue
                    pcb_nets=sorted(assignments[(pair['pcb']['object_id'],number)]) if pair else []
                    attributes=library_pin_attrs[symbol_id][pin[1]]
                    pin_info[key]={'source_member':member,'reference':ref,'pin':number,'position':pos,'unit':part_number,
                                   'source_pin_record':pin,'pcb_nets':pcb_nets,'matched_pcb':bool(pair),
                                   'source_pin_type':attributes.get('Pin Type'),
                                   'source_explicit_no_connect':'NO_CONNECT' in attributes}
                if kind==22:
                    graph.join(*keys)
                    markers.append((keys[0],{'kind':'short','component':row,'pins':pins,'positions':[e[1] for e in endpoints]}))
            # Connect common endpoints and T junctions. Crossing mid-segments are not junctions.
            for pos,objects in positions.items():
                anchor=objects[0]
                for other in objects[1:]:
                    graph.join(anchor,other)
                for a,b,wire in segments:
                    if on_segment(pos,a,b):
                        graph.join(anchor,wire)
        names={}
        for key,marker in markers:
            if marker['kind']=='global':
                n=('document_global',marker['name'])
                graph.join(key,names.setdefault(n,key))
        for key,info in wire_info.items():
            attr=info['net_attribute']
            if not attr or not attr[4]:
                continue
            # Join wire names within the page. Cross-page scope is established
            # below by exact authored PCB pad memberships and global symbols.
            n=(key[0],attr[4])
            graph.join(key,names.setdefault(n,key))
            if ('document_global',attr[4]) in names:
                graph.join(key,names['document_global',attr[4]])
        groups=defaultdict(lambda:{'pins':[],'wires':[],'markers':[]})
        for key,info in pin_info.items():
            groups[graph.root(key)]['pins'].append(info)
        for key,info in wire_info.items():
            groups[graph.root(key)]['wires'].append({'member':key[0],**info})
        for key,info in markers:
            groups[graph.root(key)]['markers'].append({'member':key[0],**info})
        for group in groups.values():
            pcb=[net for pin in group['pins'] for net in pin['pcb_nets']]
            explicit=[m['name'] for m in group['markers'] if m['kind']=='global']
            group['canonical_net']=unique_net(pcb,explicit)
            group['pcb_net_candidates']=sorted(set(pcb))
            group['explicit_global_names']=sorted(set(explicit))
        return {'schematic_id':schematic_id,'components':components,'units':units,
                'multi_unit_references':{ref:len(pair['schematic_units']) for ref,pair in multi.items()},
                'drawing_frames':frames,'groups':list(groups.values()),
                'schematic_only':manifest['schematic_only'],'diagnostics':diagnostics,
                'basis':'V2.2 WIRE/ATTR NET, PIN, NetFlag 18 and Short Symbol 22; PAD_NET identities'}
