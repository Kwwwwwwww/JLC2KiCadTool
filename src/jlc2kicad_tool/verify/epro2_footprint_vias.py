# 检查显式准入的源封装内过孔在 KiCad 板和封装库中的承载焊盘。
"""Strict readback of explicitly admitted source footprint VIA carriers."""
from collections import defaultdict
from ..kicad.kicad_document import nodes,one,value,prop
from ..source.epro2 import Epro2Error
from ..source.epro2_design import uid


def verify_carriers(doc, proof, copper_layers, *, library=None):
    if not proof:return 0
    rows=proof['objects']
    # 库焊盘按源文档和记录去重，板上焊盘逐个核对实例身份和网络。
    if library:
        rows=list({(r['document'],r['record']):r for r in rows if r['library']==library}.values())
        footprints=[doc]
    else:footprints=nodes(doc,'footprint')
    lookup=defaultdict(list)
    for fp in footprints:
        for pad in nodes(fp,'pad'):lookup[value(pad,'uuid')].append((fp,pad))
    def require(ok, row, message):
        if not ok:raise Epro2Error(f"source footprint VIA {row['record']}: {message}")
    for row in rows:
        key=uid(row['document'],row['record'],'footprint VIA carrier') if library else row['uuid']
        matches=lookup[key];require(len(matches)==1,row,'missing or duplicate native carrier')
        fp,pad=matches[0]
        require([str(v) for v in pad[2:4]]==['thru_hole','circle'],row,'plating or shape changed')
        require(pad[1]==row['number'],row,'logical pad alias changed')
        require(value(pad,'net','')==('' if library else row['target_net']),row,'network changed')
        if not library:require(prop(fp,'Reference')==row['reference'],row,'footprint owner changed')
        require((one(pad,'drill') or [])[1:]==[row['drill_mm']],row,'drill changed')
        at=one(pad,'at');require(at is not None and len(at)>=3 and max(abs(a-b) for a,b in zip(at[1:3],row['local_at']))<=.0000011,row,'local position changed')
        require(value(pad,'zone_connect')==2,row,'source VIA direct copper connection changed')
        layers=(one(pad,'layers') or [])[1:]
        require(layers==['*.Cu'] or set(layers)==set(copper_layers),row,'copper or tenting layers changed')
        stack=one(pad,'padstack');overrides={}
        if stack:
            require(str(value(stack,'mode'))=='custom',row,'unverified native padstack mode')
            for layer in nodes(stack,'layer'):
                require(layer[1] not in overrides and layer[1] in {'F.Cu','B.Cu',*(f'In{i}.Cu' for i in range(1,31))},row,'unknown or duplicate copper layer')
                require(str(value(layer,'shape'))=='circle',row,'inner copper shape changed')
                overrides[layer[1]]=(one(layer,'size') or [])[1:]
                # Native library upgrade expands the default to all 32 layers.
                # Inactive layers may only repeat the original default diameter.
                if layer[1] not in copper_layers:
                    require(overrides[layer[1]]==[row['diameter_mm']]*2,row,'inactive native layer changed from default')
        # 把 KiCad 铜层顺序映射回源层号，逐层校验铜盘直径。
        for i,layer in enumerate(copper_layers):
            source_layer=1 if i==0 else 2 if i==len(copper_layers)-1 else 14+i
            expected=row['drill_mm'] if source_layer in row['hidden_source_inner_layers'] else row['diameter_mm']
            require(overrides.get(layer,(one(pad,'size') or [])[1:])==[expected,expected],row,f'{layer} copper size changed')
        # 沿焊盘所属分组向上检查，确认源过孔适用的规则分组层级仍在。
        parents=defaultdict(list)
        for group in nodes(fp,'group'):
            for child in one(group,'members')[1:]:parents[str(child)].append(group)
        chain=[];seen=set();child=key
        while child in parents:
            require(child not in seen and len(parents[child])==1,row,'ambiguous or cyclic rule group')
            seen.add(child);group=parents[child][0];chain.append(str(group[1]));child=value(group,'uuid')
        require(chain==row['inherited_role_groups']+[proof['scope']],row,'source VIA rule identity changed')
    return len(rows)
