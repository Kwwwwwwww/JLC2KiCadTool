# 使用 KiCad 自定义过孔 padstack 表达固定的源内层铜环掩码。
"""Fixed source inner-land masks expressed by native custom via padstacks.

An absent annulus is a circle with the plated drill's diameter.  It preserves
barrel contact and has no annular copper after drilling.  This is different
from automatic unconnected-land removal, which can change after refilling.
Source SAFE dominance is required: extra barrel-as-copper comparisons must
be subsumed by the real drill/copper and drill/drill checks. Unknown rule
families and selectors retain the explicit unsupported-object diagnostic.
"""
from math import isfinite
from ...source.epro2 import Epro2Error
from ...source.epro2_design import expr
from .epro2_geometry import layer_name,mil
from ...kicad.kicad_document import S

EDITOR = "3.2.149.88089769"
LAND_GROUP_PREFIX = 'EPRO2 omitted via annuli '


# 在已验证的源版本和规则作用域内，判定无铜环层能否安全使用固定表示。
def fixed_land_policy(model, editor_version, via_comparison, document=None):
    result={"enabled":False,"source_editor":editor_version,
            "evidence_level":"SOURCE_SEMANTICS_VERIFIED",
            "representation":"fixed custom via padstack; absent annulus diameter equals plated drill diameter",
            "source_fields":["VIA.unusedInnerLayers","VIA.viaDiameter","VIA.holeDiameter","VIA.viaType","LAYER.use"],
            "native_rule_limit":"unresolved source scopes still retain native fallback diagnostics"}
    def fail(reason):
        return {**result,"reason":reason}
    if editor_version!=EDITOR or model.blocked:
        return fail("unknown source editor or unresolved source rule model")
    if (not via_comparison or not via_comparison.get("enabled")
            or via_comparison.get("evidence_level")!="SOURCE_SEMANTICS_VERIFIED"
            or via_comparison.get("unrepresentable_dimensions")):
        return fail("ordinary source RADIUS comparison is unverified")
    if any(set(s.ruleKeyValue)&{"RADIUS","OTHER"} for s in model.selectors):
        return fail("scoped RADIUS or OTHER selectors have unverified barrel semantics")
    order={"NET_CLASS":4,"NET":4,"DIFF_PAIR":4,"EQ_LEN_GRP":4,"POUR":2,"REGION":2}
    if any(s.ruleOrder!=order.get(s.target_type) for s in model.selectors):
        return fail("unknown source selector priority prevents fixed-land rule coupling")
    other=next((r for r in model.rules if r.kind=="OTHER" and r.default),None)
    radius=next((r for r in model.rules if r.kind=="RADIUS" and r.default),None)
    if not other or not radius:
        return fail("missing source drill/drill or via diameter rule")
    hole_min=other.context.holeClearance
    if type(hole_min) not in (int,float) or not isfinite(hole_min) or hole_min<=0:
        return fail("unverified source hole-to-hole minimum")
    if document and any(r.kind=="VIA" and r.data.get("unusedInnerLayers") and r.data.get("groupId")
                        for r in document.records):
        return fail("source via group membership conflicts with the required fixed-land rule groups")
    safe=[r for r in model.rules if r.kind=="SAFE"]
    if not safe or not any(r.default for r in safe):
        return fail("missing source SAFE rule")
    checked=[]
    for rule in safe:
        for row in rule.context.safeSpacing:
            if not row.isOpen:
                return fail("disabled SAFE table has unverified comparison semantics")
            matrix=row.content
            if len({matrix[12][j] for j in (2,4,5)})!=1:
                return fail("directional pad/via drill clearances have unverified native aliasing")
            for opposite in (0,1,2,3,4,5,6,7,8,9,10):
                copper=matrix[max(5,opposite)][min(5,opposite)]
                hole=matrix[12][opposite]
                if not 0<=copper<=hole:
                    return fail("via copper constraint is not subsumed by the corresponding source drill constraint")
            checked.append({"rule":rule.name,"source_line":rule.line,"layer":row.layerId})
    return {**result,"enabled":True,"checked_SAFE_tables":checked,"source_hole_to_hole_mil":hole_min,
            "requires_empty_layer_pair_rules":True,
            "evidence":"3.2.149 unusedInnerLayers/isUnuseLayer + checkViaVia/checkSingleMulti; native custom padstack, drilled Gerber and barrel connectivity tests"}


# 在省略铜环的内层将铜盘直径设置为镀孔直径，保留孔壁导通。
def fixed_partial_padstack(source, inner_layers, policy):
    if not policy or not policy.get("enabled"):
        raise Epro2Error("partial VIA inner-layer land removal has no verified native representation under these source rules")
    if source.get("viaType")!="NORMAL":
        raise Epro2Error("fixed partial inner lands require a normal through via")
    outer,drill=mil(source["viaDiameter"]),mil(source["holeDiameter"])
    if not 0<drill<=outer:
        raise Epro2Error("fixed partial via has invalid outer or drill diameter")
    hidden=set(source["unusedInnerLayers"])
    layers=[(1,"F.Cu"),*[(i,layer_name(i)) for i in sorted(inner_layers)],(2,"B.Cu")]
    return [expr("padstack",expr("mode",S("custom")),
                 *[expr("layer",name,expr("size",drill if i in hidden else outer)) for i,name in layers])]


# 为固定铜环表示配套生成间距适配规则，以维持源端钻孔和铜的检查口径。
def apply_empty_land_pair_rules(plan,board,document,policy):
    """No source copper exists when BOTH via annuli are absent on this layer.

Keep the real OTHER hole-to-hole constraint and all end-layer/visible-land
checks. A zero copper/hole-to-copper minimum here removes a representation
artifact, rather than weakening a source clearance for an existing land.
"""
    from collections import defaultdict
    from ...kicad.kicad_document import nodes,one,value
    from ...source.epro2_design import uid
    from ..rules.epro2_map import quoted
    report={"written":[],"groups":[],"source_hole_to_hole_unchanged":True}
    if not policy.get("enabled"):
        return report
    vias={value(v,"uuid"):v for v in nodes(board,"via")}
    # The adapter is needed only if the fixed custom representation is used.
    if not any(one(v,"padstack") for v in vias.values()):
        return report
    assigned={str(m) for g in nodes(board,"group") for m in (one(g,"members") or [])[1:]}
    groups=defaultdict(list)
    for r in document.records:
        if r.kind!="VIA" or r.data.get("viaType")!="NORMAL" or not r.data.get("unusedInnerLayers"):
            continue
        key=uid(document.uuid,"VIA",r.identifier)
        if key not in vias:
            continue
        if key in assigned:
            raise Epro2Error("cannot apply fixed-land pair semantics to an already grouped via")
        layers=tuple(layer_name(i) for i in sorted(r.data["unusedInnerLayers"]))
        groups[layers].append(key)
    per_layer=defaultdict(list)
    # These are immutable layer-mask identity groups, NOT region memberships.
    # Refuse the wildcard optimization if an existing (including footprint) group
    # owns this namespace. Exact enumeration remains the safe fallback.
    existing_groups = [*nodes(board,'group'), *(g for fp in nodes(board,'footprint') for g in nodes(fp,'group'))]
    namespace_clear = not any(str(g[1]).casefold().startswith(LAND_GROUP_PREFIX.casefold()) for g in existing_groups)
    for layers,ids in sorted(groups.items()):
        name=LAND_GROUP_PREFIX+" ".join(layers)
        if any(g[1]==name for g in [*existing_groups,*nodes(board,"group")]):
            raise Epro2Error("ambiguous fixed via land group name")
        board.append(expr("group",name,expr("uuid",uid(document.uuid,"VIA_LAND_SCOPE",name)),expr("members",*sorted(ids))))
        report["groups"].append({"name":name,"layers":layers,"count":len(ids)})
        for layer in layers:per_layer[layer].append(name)
    for layer,names in sorted(per_layer.items()):
        # All names are generated from validated KiCad layer tokens. Prove the
        # pattern selects exactly the same registered mask groups, including
        # near-names such as In1.Cu and In10.Cu, before emitting it.
        import fnmatch
        pattern=LAND_GROUP_PREFIX+'*'+layer+'*'
        exact={r['name'] for r in report['groups'] if layer in r['layers']}
        matched={r['name'] for r in report['groups'] if fnmatch.fnmatchcase(r['name'],pattern)}
        wildcard=namespace_clear and exact==matched and len(names)>1
        def hidden(side):
            # Do not weaken quoted(): arbitrary source names still forbid wildcards.
            choices=(f"{side}.memberOfGroup('{pattern}')" if wildcard else
                     " || ".join(f"{side}.memberOfGroup({quoted(n)})" for n in names))
            return f"({side}.Type == 'Via' && {side}.Via_Type == 'Through' && ({choices}))"
        report.setdefault('layer_selectors',[]).append(dict(layer=layer,mode='generated-mask-pattern' if wildcard else 'exact-enumeration',
            groups=names,queries_per_object=1 if wildcard else len(names),namespace_clear=namespace_clear))
        for kind in ("clearance","hole_clearance"):
            name=f"EPRO2 absent inner annuli {layer} {kind}"
            item={"type":"VIA_LAND","name":name,"source_rule":"VIA.unusedInnerLayers","source_line":0,
                  "field":"unusedInnerLayers","source_value":None,"constraint":kind,"bounds":{"min":"0"},
                  "condition":f"{hidden('A')} && {hidden('B')}","layer":layer,"status":"MAPPED",
                  "evidence":"source checkViaVia skips copper roles on unused layers; native plated barrel representation",
                  "source_scope":"both annuli absent on this layer","via_land_pair":True}
            plan.rules.append(item);plan.coverage.append(item);report["written"].append(name)
    return report
