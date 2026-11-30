# 管理历史分阶段修复的证据归因、回归比较和文件回滚。
"""Step-local acceptance. Classification never removes or downgrades a DRC item."""
from collections import Counter
from hashlib import sha256
import json
import os

from ..conversion.repair.pcb_mask_clearance import drc_regression
from .epro_drc_witness import witness_independent_ids
from ..source.epro_source_drc import match_source_item, source_drc_evidence

CATEGORIES={'RULE_ALIGNED','SOURCE_MFG_CONFIRMED','KICAD_ONLY',
            'PENDING_POUR_CLEARANCE','DEFERRED_WITH_PROOF',
            'SOURCE_CONFIRMED','SOURCE_RECORD_FAITHFUL'}

# 加载全局验收策略，并关联该输入工程的源 DRC 证据。
def acceptance_policy(source,output):
    """Load check-wide conditions and the source DRC evidence for this archive."""
    from ..kicad.workspace import workspace_root
    global_path = workspace_root()/'config'/'acceptance-policy.global.json'
    policy = json.loads(global_path.read_text(encoding='utf-8-sig'))
    if policy.get('schema') != 'jlc2kicad-acceptance-policy-global/v1':
        raise ValueError('unsupported_global_acceptance_policy')
    policy.update(diagnostics=[], global_policy=str(global_path),source_drc=source_drc_evidence(source))
    if (output/'acceptance-policy.json').is_file() or os.environ.get('JLC_DRC_ACCEPTANCE_POLICY'):
        policy['diagnostics'].append({'code':'legacy_supplement_inactive_source_drc_registry_required'})
    return policy


def apply_source_drc_gate(policy, violation, proof):
    """Apply the current source evidence requirements to new or replayed proof."""
    classification=proof.get('classification','')
    additional=list(proof.get('additional_classifications',[]))
    condition=proof.get('policy_condition')
    source=policy.get('source_drc',{})
    matching=match_source_item(source,violation,condition)
    # 按归因类别检查证据。源 DRC 确认类需要匹配的源违规条目。
    def allowed(category):
        if category in ('SOURCE_CONFIRMED','SOURCE_MFG_CONFIRMED'):
            return matching is not None
        if category=='SOURCE_RECORD_FAITHFUL':
            if violation.get('severity')!='warning':
                return False
            evidence=proof.get('evidence',{})
            if not isinstance(evidence,dict):
                return False
            deviation=evidence.get('deviation',{}).get('max_chord_sagitta_mm')
            # This is physical warning attribution. It is deliberately
            # separate from confirming a violation in source DRC.
            return (violation.get('type')=='copper_sliver'
                    and condition=='source_feature_and_vertex_roundtrip_verified'
                    and evidence.get('vertex_roundtrip_exact') is True
                    and bool(evidence.get('source_record'))
                    and len(evidence.get('target_vertices_board_mm',[]))>=3
                    and isinstance(deviation,(int,float)) and 0<=deviation<=.001
                    and bool(evidence.get('gerber_expression',{}).get('plot_command')))
        return True
    if not allowed(classification):
        retained=[category for category in additional if allowed(category)]
        if len(retained)!=1:
            return None
        classification,=retained
    result={**proof,'classification':classification,
            'additional_classifications':[c for c in additional if c!=classification and allowed(c)]}
    result.pop('source_drc_match',None)
    if matching is not None:
        result['source_drc_match']=matching
    return result


# 仅在策略条件和严重级别唯一匹配时生成归因证据，再执行源端证据检查。
def policy_proof(policy, violation, condition, evidence):
    """Bind a finding to a specific verified predicate, without changing DRC."""
    if not evidence:
        return None
    rules=policy['checks'].get(violation.get('type'),[])
    matches=[r for r in rules if r['condition']==condition and r.get('severity',violation['severity'])==violation['severity']]
    if len(matches)!=1:
        return None
    rule=matches[0]
    classification=rule['classification']
    if classification not in CATEGORIES or (classification=='SOURCE_RECORD_FAITHFUL' and violation['severity']!='warning'):
        return None
    proof={'classification':classification,'additional_classifications':rule.get('additional_classifications',[]),
           'reason':rule['basis'],'evidence':evidence,'policy_condition':condition,'verified':True}
    return apply_source_drc_gate(policy,violation,proof)


def violation_key(category,v,report=None):
    return category,v.get('type'),v.get('severity'),witness_independent_ids(v,report or {})


def classified_regression(before,after,prove):
    """The evidence-producing step must independently prove every new multiset item."""
    # 按出现次数抵消已有违规，同一标识的额外出现也需要独立证据。
    old=Counter(violation_key(c,v,before) for c in ('violations','unconnected_items','schematic_parity') for v in before.get(c,[]))
    accepted=[];unexplained=[]
    for c in ('violations','unconnected_items','schematic_parity'):
        for v in after.get(c,[]):
            k=violation_key(c,v,after)
            if old[k]:old[k]-=1;continue
            proof=prove(c,v) or {}
            item={'category':c,'violation':v,**proof}
            classification=proof.get('classification')
            if (classification in CATEGORIES and proof.get('verified') is True and proof.get('evidence') and proof.get('reason')
                    and (classification!='SOURCE_RECORD_FAITHFUL' or v.get('severity')=='warning')):
                accepted.append(item)
            else:unexplained.append({**item,'classification':'UNEXPLAINED'})
    return {**drc_regression(before,after,set(),finding_key=violation_key),'status':'error' if unexplained else 'success',
            'accepted':accepted,'unexplained':unexplained}


def run_locked_stages(output,steps,*,resume=False):
    """Each callback is a transaction. A guard also restores its files on exceptions.

    Dependencies are explicit, never implied by ordinal position. The ledger keeps
    deferred evidence even if its future consumer fails. Earlier checkpoints are
    never restored over a later accepted one.
    """
    from ..conversion.repair.epro_repair import save
    report={'schema':'jlc2kicad-step-locks/v1','policy':'step_local_rollback',
            'stages':{},'locked_stages':[],'last_locked_stage':None,'status':'success'}
    def paths():
        return set(output.glob('project.kicad_*'))|set(output.glob('*.kicad_sch'))|set(output.glob('*.pretty/*.kicad_mod'))
    # 恢复执行前校验上一锁定阶段的文件指纹，确保从已验收的状态继续。
    if resume:
        report=json.loads((output/'source-sequence-report.json').read_text(encoding='utf8'))
        last=report['last_locked_stage']
        if last:
            current={str(p.relative_to(output)):sha256(p.read_bytes()).hexdigest() for p in sorted(paths())}
            if current!=report['stages'][last]['locked_files']:raise ValueError('locked_files_changed_before_resume')
    for name,run,depends in steps:
        if name in report['locked_stages']:raise ValueError('stage_already_locked')
        blocked=[d for d in depends if d not in report['locked_stages']]
        if blocked:
            report['stages'][name]={'status':'blocked_by_dependency','dependencies':blocked}
            report['status']='partial';continue
        # 保存本阶段开始前的文件内容，失败时恢复这些文件并移除本阶段新建的工程文件。
        before={p:p.read_bytes() for p in paths()}
        try:result=run()
        except Exception as exc:result={'status':'rolled_back','reason':str(exc)}
        if result.get('status') in ('success','no_change'):
            report['locked_stages'].append(name);report['last_locked_stage']=name
            result={**result,'locked_files':{str(p.relative_to(output)):sha256(p.read_bytes()).hexdigest() for p in sorted(paths())}}
        else:
            for p,data in before.items():p.write_bytes(data)
            for p in paths()-before.keys():p.unlink()
            report['status']='partial'
        report['stages'][name]=result
        report['status']='success' if all(s.get('status') in ('success','no_change') for s in report['stages'].values()) else 'partial'
        save(output/'source-sequence-report.json',report)
    save(output/'source-sequence-report.json',report)
    return report
