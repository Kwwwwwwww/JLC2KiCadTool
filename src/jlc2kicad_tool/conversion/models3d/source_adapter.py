"""Read 3D component evidence from the selected design and written PCB."""
from .core import Component, Unsupported, finite, unique_map


def source_components(d):
    from ...source.epro2_design import component, by_parent, meta
    snapshot = d.snapshot
    attrs = by_parent(d.pcb)
    result = []
    for row in d.pcb.records:
        if row.kind!='COMPONENT':continue
        inst=component(d,row,attrs[row.identifier]);data=row.data
        side={1:'F.Cu',2:'B.Cu'}.get(data.get('layerId'))
        if side is None:raise Unsupported('unknown source component layer')
        footprint=d.lookup(inst.footprint,'FOOTPRINT')
        result.append(Component(inst.ref,finite(data.get('x'))*.0254,finite(data.get('y'))*.0254,
                                finite(data.get('angle')),side,meta(footprint).get('title',''),
                                {'record_id':row.identifier,'line':row.line,'data':data,'attributes':inst.attrs,
                                 'footprint_uuid':inst.footprint},str(row.identifier)))
    unique_map(result)
    return result,{'pcb_uuid':d.pcb.uuid,'source_sha256':snapshot.sha256,'editor_version':snapshot.project.get('editorVersion'),
                   'source_units':'mil; 0.0254 mm, existing V3 coordinate mapping',
                   'parser_diagnostics':snapshot.diagnostics}


def read_target(text):
    import sexpdata
    from jlc2kicad_tool.kicad.kicad_document import nodes,prop,value
    board=sexpdata.loads(text)
    result=[];existing=[]
    for fp in nodes(board,'footprint'):
        at=nodes(fp,'at')
        if len(at)!=1 or len(at[0]) not in (3,4):raise Unsupported('missing or invalid footprint placement')
        at=at[0]
        ref=prop(fp,'Reference')
        uuid=str(value(fp,'uuid',''))
        if not uuid:raise Unsupported('missing target footprint UUID')
        result.append(Component(ref,finite(at[1]),finite(at[2]),finite(at[3]) if len(at)==4 else 0.,str(value(fp,'layer')),str(fp[1]),uid=uuid))
        if nodes(fp,'model'):existing.append(ref)
    unique_map(result)
    general=nodes(board,'general')
    thickness=finite(value(general[0],'thickness',None)) if len(general)==1 else None
    if thickness is None or thickness<=0:raise Unsupported('unknown board thickness')
    return result,{'existing_models':existing,'thickness_mm':thickness}
