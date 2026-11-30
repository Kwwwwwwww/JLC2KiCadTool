# 汇总历史修复流程中的源端、制造与 KiCad DRC 证据。
"""Cumulative evidence report; raw KiCad findings remain unfiltered."""
from collections import Counter,defaultdict
import json,csv
from hashlib import sha256
from pathlib import Path
from ..kicad.kicad_document import read
from .epro_acceptance import acceptance_policy, apply_source_drc_gate, violation_key
from ..source.epro_net_audit import source_records
from .epro_physical_audit import flying_probe_audit,classify_source_errors
from .epro_copper_audit import audit_connectivity

GOAL_ACCEPTED={'KICAD_ONLY','SOURCE_MFG_CONFIRMED','SOURCE_CONFIRMED'}


# 按验收目标统计已归因和待处理错误，原始违规及其严重级别照常保留。
def goal_counts(rows):
    errors=[r for r in rows if r['violation']['severity']=='error']
    accepted=[r for r in errors if ({r['classification']}|set(r.get('additional_classifications',[])))&GOAL_ACCEPTED]
    return dict(raw_errors=len(errors),excluded_by_user_goal_policy=len(accepted),remaining_errors=len(errors)-len(accepted),
                policy='Report accounting only; no exclusion, rule relaxation, or severity change')

def emit_final_report(source,pcb_id,output):
    from ..conversion.repair.epro_repair import save
    from .epro_source_parity import audit_source_parity, parity_proof
    source_rows=source_records(source,pcb_id);board=read(output/'project.kicad_pcb')
    ledger=json.loads((output/'source-sequence-report.json').read_text(encoding='utf8'))
    drc_path=None
    # 从最近的锁定阶段向前查找可用的 DRC 报告。
    for name in reversed(ledger['locked_stages']):
        report=ledger['stages'][name].get('report','')
        path=output/report.replace('-report.json','-after.json')
        if report.endswith('-report.json') and path.is_file():drc_path=path;break
    if drc_path is None:raise ValueError('no_locked_stage_DRC_available')
    drc=json.loads(drc_path.read_text(encoding='utf-8-sig'))
    renames={}
    rename_path=output/'net-rename-map.json'
    if rename_path.exists():renames={r['old']:r['new'] for r in json.loads(rename_path.read_text(encoding='utf8'))['entries']}
    policy=acceptance_policy(source,output)
    parity=audit_source_parity(source,pcb_id,output,board,policy)
    save(output/'source-parity-audit.json',parity)
    try:
        # 由制造文件清单定位飞针证据，并要求至少一个已验证的焊盘匹配。
        manifest=source.parent/'制造文件对应.json'
        archive=(manifest.parent/json.loads(manifest.read_text(encoding='utf-8-sig'))[source.name]).resolve()
        flying=flying_probe_audit(archive,source_rows,board,renames)
        if not any(x.get('target_uuid') for x in flying['pins']):
            raise ValueError('source_flying_probe_has_no_verified_pad_matches')
        flying['status']='measured'
        flying['connectivity']=audit_connectivity(board,flying)
    except (OSError,KeyError,ValueError,TypeError,IndexError) as exc:
        flying={'status':'skipped','reason':str(exc),'pins':[]}
    save(output/'flying-probe-audit.json',flying)
    classified=classify_source_errors(source_rows,board,drc,flying,renames,policy=policy)
    proofs=defaultdict(list)
    for name in ledger['locked_stages']:
        rp=output/ledger['stages'][name].get('report','__none__')
        if not rp.is_file():continue
        r=json.loads(rp.read_text(encoding='utf8'));reg=r.get('drc_regression',{})
        for field in ('source_rule_violations','classified_new_findings','accepted'):
            for item in reg.get(field,[]):
                if 'violation' in item:proofs[violation_key(item.get('category','violations'),item['violation'])].append(item)
    # 补充仍未归因的发现，重用历史证明前重新核对源 DRC 条件。
    for item in classified:
        if item['classification']!='UNRESOLVED':continue
        pro=parity_proof(policy,item['violation'],parity,board) if item['category']=='schematic_parity' else None
        if pro:
            item.update(pro)
            continue
        key=violation_key(item['category'],item['violation']);hits=proofs.get(key,[])
        if hits:
            v=item['violation']
            proof=apply_source_drc_gate(policy,v,hits.pop(0))
            if proof:
                item.update(proof)
                item['violation']=v
            else:
                item['reason']='Historical source attribution has no corresponding source DRC item'
        else:item['reason']='Retained existing finding; no completed source/manufacturing classification for this item'
    counts=goal_counts(classified)
    remaining=[r for r in classified if r['violation']['severity']=='error' and not ({r['classification']}|set(r.get('additional_classifications',[])))&GOAL_ACCEPTED]
    payload={'schema':'jlc2kicad-final-acceptance/v1','drc':str(drc_path),'counts':counts,'remaining_errors':remaining,
        'classification_counts':dict(Counter(r['classification'] for r in classified)),
        'source_drc_status':policy['source_drc'],
        'acceptance_policy':{'global':policy['global_policy'],'diagnostics':policy['diagnostics']},
        'source_parity_report':'source-parity-audit.json',
        'all_findings':classified,'fly_probe_report':'flying-probe-audit.json'}
    save(output/'final-acceptance-report.json',payload)
    (output/'remaining-findings.jsonl').write_text(''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in classified),encoding='utf8')
    modifications=[]
    for name in ['source-courtyard-audit.json','source-hole-audit.json','source-fill-audit.json','source-fill-angle-plan.json',
                 'rule-conversion-proposal.json','native-identities-report.json','net-rename-map.json',
                 'source-editability-report.json','redundant-footprint-outline-report.json']:
        path=output/name
        if path.exists():modifications.append({'evidence_file':name,'details':json.loads(path.read_text(encoding='utf8'))})
    for p in output.rglob('*.epro.preprocess.json'):modifications.append({'evidence_file':str(p.relative_to(output)),'details':json.loads(p.read_text(encoding='utf8'))})
    actual_hash=sha256(source.read_bytes()).hexdigest()
    archive_evidence=[item['details'] for item in modifications
                      if item['evidence_file'].endswith('.epro.preprocess.json') and item['details'].get('source')==str(source.resolve())]
    expected=archive_evidence[0].get('source_sha256') if len(archive_evidence)==1 else None
    save(output/'data-modifications.json',{'source_sha256':actual_hash,'source_original_unchanged':actual_hash==expected if expected else None,
        'hash_baseline':'preprocess audit' if expected else 'not available','entries':modifications})
    with (output/'step-counts.csv').open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.writer(f);w.writerow(['step','status','phase','severity','type','count'])
        for name,stage in ledger['stages'].items():
            report=stage.get('report','')
            if not report.endswith('-report.json'):continue
            for phase in ['before','after']:
                p=output/report.replace('-report.json','-'+phase+'.json')
                if not p.is_file():continue
                d=json.loads(p.read_text(encoding='utf-8-sig'))
                c=Counter((v['severity'],v['type']) for cat in ('violations','unconnected_items','schematic_parity') for v in d.get(cat,[]))
                for (severity,typ),count in sorted(c.items()):w.writerow([name,stage['status'],phase,severity,typ,count])
    rules=output/'drc-conversion-report.json'
    if rules.is_file():
        r=json.loads(rules.read_text(encoding='utf8'));r['final_acceptance']={'report':'final-acceptance-report.json',**counts};r['data_modifications_report']='data-modifications.json';save(rules,r)
    return {'status':'success','report':'final-acceptance-report.json','counts':counts,'audit_only':True}
