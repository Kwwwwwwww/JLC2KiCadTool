"""Independent source association and explicit, non-interchangeable verdicts."""
from collections import Counter
from .layout import read, nodes, value, uid, meta, by_parent, component
from types import SimpleNamespace

class AssociationError(ValueError):
    pass

def associate(snapshot, documents, entry=None):
    entry = entry or {}
    ids = [d.uuid for d in snapshot.documents]
    if len(ids) != len(set(ids)):
        raise AssociationError('Duplicate source document UUID')
    root = documents.get('project.kicad_sch')
    if root is None:
        raise AssociationError('Missing root schematic')
    schs = [d for d in snapshot.documents if d.kind == 'SCH' and uid(d.uuid, 'root') == value(root, 'uuid')]
    if len(schs) != 1:
        raise AssociationError('Root does not identify exactly one source SCH')
    sch = schs[0]
    if entry.get('schematic_id', entry.get('source_schematic_uuid', sch.uuid)) != sch.uuid:
        raise AssociationError('Manifest SCH conflicts with target root')
    pages = [d for d in snapshot.documents if d.kind == 'SCH_PAGE' and meta(d).get('schematic') == sch.uuid]
    expected = {uid(d.uuid, 'screen'):d for d in pages}
    if not expected:
        raise AssociationError('Selected SCH has no content pages')
    if 'expected_page_uuids' in entry and sorted(entry['expected_page_uuids']) != sorted(d.uuid for d in pages):
        raise AssociationError('Manifest page set conflicts with source SCH')
    actual = [value(d, 'uuid') for n,d in documents.items() if n != 'project.kicad_sch']
    if len(actual) != len(set(actual)):
        raise AssociationError('Duplicate target screen UUID')
    if set(actual) != set(expected):
        raise AssociationError('Source/target page set mismatch (missing, foreign or unassociated page)')
    return sch, {n:expected[value(d, 'uuid')] for n,d in documents.items() if n != 'project.kicad_sch'}

def verdicts(checks, *, source_complete='not_verified', geometry='not_verified', display='not_verified', electrical='not_verified'):
    native_keys = ('native_save_reopen_display_semantics','native_save_reopen_netlist',
                   'native_reopen_ink_inside_paper','native_physical_paper_size_unchanged','native_save_reopen_image_pixels',
                   'native_image_geometry_and_pixels','native_reopen_image_geometry_and_pixels','native_save_reopen_frame_geometry',
                   'native_save_reopen_pin_display')
    def state(keys):
        if any(checks.get(k) is False for k in keys): return 'failed'
        return 'passed' if all(checks.get(k) is True for k in keys) else 'not_verified'
    out = {'source_association_valid':state(('source_association_valid',)),
           'source_objects_complete':source_complete, 'source_geometry_match':geometry,
           'display_semantics_match':display, 'electrical_equivalent':electrical,
           'native_roundtrip_passed':state(native_keys)}
    out['merge_eligible'] = all(v == 'passed' for v in out.values())
    return out

def exit_code(results, production_unchanged=True):
    if not production_unchanged or any(r.get('status') == 'failed' for r in results): return 1
    return 0 if results and all(r.get('passed') for r in results) else 2

def source_ledger(pages,docs,coverage,resolved_images,frame_repairs=None):
    frame_repairs=frame_repairs or {}
    referenced={p.uuid:p for p in pages};frames=[]
    design=SimpleNamespace(lookup=lambda key,kind:docs[key])
    for page in pages:
        parents=by_parent(page)
        for row in page.records:
            if row.kind!='COMPONENT':continue
            try:
                inst=component(design,row,parents[row.identifier]);lib=docs[inst.symbol];referenced[lib.uuid]=lib
                if meta(lib).get('docType')!=20:continue
                rects=[r.data for r in lib.records if r.kind=='RECT']
                widths=[(abs(r['dotX2']-r['dotX1']),abs(r['dotY2']-r['dotY1'])) for r in rects]
                template=max(widths,key=lambda p:p[0]*p[1]) if widths else None
                desired=[inst.attrs.get('Width'),inst.attrs.get('Height')]
                try:desired=[float(x) for x in desired]
                except (ValueError,TypeError):desired=None
                frames.append({'page':page.uuid,'record':row.identifier,'template_size':template,
                    'instance_size':desired,'status':'failed' if template and desired and list(template)!=desired else 'not_verified',
                    'reason':'Parameterized frame mapping not yet implemented'})
                repair=frame_repairs.get((page.uuid,row.identifier))
                if repair:
                    frames[-1]['repair']=repair
                    if repair.get('changed'):
                        frames[-1]['status']='partial'
                        frames[-1]['reason']=repair['reason']
            except (ValueError,KeyError,TypeError):continue  # Corresponding coverage diagnostic is retained below.
    mapped={}
    for r in coverage['objects']:
        if r.get('document') not in referenced:continue
        mapped.setdefault((r.get('document'),r.get('record')),[]).append(r)
    problems={}
    for r in coverage['diagnostics']:
        if r.get('document') not in referenced:continue
        problems.setdefault((r.get('document'),r.get('record')),[]).append(r)
    items=[]
    omitted={}
    for (page_id,instance_id),repair in frame_repairs.items():
        for record in repair.get('omitted',[]):
            key=(repair.get('symbol_document'),record['record'])
            omitted.setdefault(key,[]).append({'page':page_id,'instance':instance_id,'reason':record['reason']})
    metadata={'META','CANVAS','PART','GROUP','ELE_PLACEHOLDER'}
    for doc in referenced.values():
        for row in doc.records:
            key=(doc.uuid,row.identifier)
            status='not_verified';reason='Owner-level effective attributes or semantics not fully verified'
            if row.kind in metadata:status='not_applicable';reason='Structural metadata has no standalone drawing'
            elif key in resolved_images:status='mapped';reason='Restored embedded PNG; native roundtrip checked separately'
            elif key in problems:status='unsupported';reason='Source conversion diagnostic retained'
            elif key in mapped:status='mapped';reason='Target emitted; semantic equivalence checked separately'
            if key in omitted:status='partially_omitted';reason='Resized frame instance omits unverified artwork; see per-instance diagnostics'
            items.append({'document':doc.uuid,'document_type':doc.kind,'record':row.identifier,'kind':row.kind,'line':row.line,
                          'status':status,'reason':reason,'baseline_emissions':mapped.get(key,[]),'omitted_instances':omitted.get(key,[]),
                          'diagnostics':problems.get(key,[]),'raw':row.data})
    return {'objects':items,'frames':frames,'status_counts':dict(Counter(r['status'] for r in items))}
