import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from jlc2kicad_tool.verify.epro_acceptance import classified_regression, run_locked_stages


class AcceptanceTests(unittest.TestCase):
    def test_parity_visibility_keeps_unproven_and_linked_board_only_flags(self):
        import sexpdata
        from jlc2kicad_tool.verify.epro_source_parity import apply_parity_visibility, plan_parity_visibility
        from jlc2kicad_tool.kicad.kicad_document import one
        board=sexpdata.loads('''(kicad_pcb
            (footprint "A" (property "Reference" "A") (attr smd board_only) (uuid "a"))
            (footprint "B" (property "Reference" "B") (attr board_only) (uuid "b"))
            (footprint "C" (property "Reference" "C") (path "/sheet/abc") (attr board_only) (uuid "c")))''')
        record={'condition':'component_present_only_in_source_pcb','classification':'SOURCE_CONFIRMED',
                'source_drc_match':{'type':'source report'}}
        audit={'findings':[{'reference':'A',**record},{'reference':'C',**record}]}
        planned=plan_parity_visibility(board,audit,{'A','B','C'})
        self.assertEqual([a['uuid'] for a in planned],['a'])
        apply_parity_visibility(board,planned)
        self.assertEqual([str(x) for x in one(board[1],'attr')],['attr','smd'])
        self.assertEqual([str(x) for x in one(board[2],'attr')],['attr','board_only'])
        self.assertEqual([str(x) for x in one(board[3],'attr')],['attr','board_only'])

    def test_source_faithful_sliver_requires_roundtrip_and_manufacturing_evidence(self):
        from jlc2kicad_tool.verify.epro_acceptance import apply_source_drc_gate
        policy={'source_drc':{'status':'verified','jlc_items':[]}}
        finding={'type':'copper_sliver','severity':'warning','items':[]}
        proof={'classification':'SOURCE_RECORD_FAITHFUL',
               'policy_condition':'source_feature_and_vertex_roundtrip_verified',
               'evidence':{'source_record':['FILL','example'],'target_vertices_board_mm':[[1,2],[3,4],[5,6]],
                           'vertex_roundtrip_exact':True,'deviation':{'max_chord_sagitta_mm':.00005},
                           'gerber_expression':{'plot_command':'G01'}}}
        self.assertIsNotNone(apply_source_drc_gate(policy,finding,proof))
        self.assertIsNone(apply_source_drc_gate(policy,{**finding,'severity':'error'},proof))
        proof['evidence']['vertex_roundtrip_exact']=False
        self.assertIsNone(apply_source_drc_gate(policy,finding,proof))

    def test_successful_retry_replaces_partial_status_without_losing_prior_lock(self):
        with TemporaryDirectory() as d:
            out=Path(d);(out/'project.kicad_pcb').write_text('A')
            run_locked_stages(out,[('R0',lambda:{'status':'success'},()),('R1',lambda:{'status':'rolled_back','reason':'proof pending'},())])
            r=run_locked_stages(out,[('R1',lambda:{'status':'success'},())],resume=True)
            self.assertEqual(r['status'],'success');self.assertEqual(r['locked_stages'],['R0','R1'])
    def test_source_netlist_evidence_never_authorizes_manufacturing_claim(self):
        from hashlib import sha256
        from jlc2kicad_tool.verify.epro_acceptance import acceptance_policy, policy_proof
        with TemporaryDirectory() as d:
            out=Path(d);source=out/'s.epro';source.write_bytes(b'original')
            evidence=out/'源DRC';evidence.mkdir()
            path=evidence/'source_drc.json'
            source_item={'type':'网表错误','rule':'导入更新','obj1':'原理图网表','obj2':'PCB网表','layer':None}
            recorded={'project':'example','epro_filename':source.name,'epro_sha256':sha256(source.read_bytes()).hexdigest(),
                      'all_checks_enabled':True,'repoured_before_drc':False,'jlc_items':[source_item],'evidence':[]}
            def policy():
                path.write_text(json.dumps({'schema':'jlc2kicad-source-drc/v1','projects':[recorded]}),encoding='utf-8')
                return acceptance_policy(source,out)
            missing={'type':'missing_footprint','severity':'warning','items':[]}
            mask={'type':'solder_mask_bridge','severity':'error','items':[{'uuid':'u'}]}
            sliver={'type':'copper_sliver','severity':'warning','items':[]}
            proof={'source_records_compared':True}
            resolved=policy()
            parity=policy_proof(resolved,missing,'component_present_only_in_source_schematic',proof)
            self.assertEqual(parity['classification'],'SOURCE_CONFIRMED')
            self.assertEqual(parity['source_drc_match']['item']['rule'],'导入更新')
            bridge=policy_proof(resolved,mask,'matching_source_opening_exposes_multiple_source_nets',proof)
            self.assertEqual(bridge['classification'],'KICAD_ONLY')
            self.assertEqual(bridge['additional_classifications'],[])
            self.assertIsNone(policy_proof(resolved,sliver,'source_feature_and_vertex_roundtrip_verified',proof))
            recorded['jlc_items']=[]
            self.assertIsNone(policy_proof(policy(),missing,'component_present_only_in_source_schematic',proof))
            recorded['jlc_items']=[source_item]
            source.write_bytes(b'changed input')
            self.assertIsNone(policy_proof(policy(),missing,'component_present_only_in_source_schematic',proof))

    def test_source_record_faithful_cannot_accept_error(self):
        proof={'classification':'SOURCE_RECORD_FAITHFUL','verified':True,'evidence':{'geometry':'source'},
               'reason':'exact source shape with bounded chord error'}
        v={'type':'copper_sliver','severity':'error','items':[]}
        self.assertEqual(classified_regression({}, {'violations':[v]}, lambda *_:proof)['status'],'error')
        v['severity']='warning'
        self.assertEqual(classified_regression({}, {'violations':[v]}, lambda *_:proof)['status'],'success')
    def test_success_survives_failed_later_step_and_independent_step_runs(self):
        with TemporaryDirectory() as d:
            out=Path(d);pcb=out/'project.kicad_pcb';pcb.write_text('A')
            def first():pcb.write_text('R0');return {'status':'success'}
            def fail():pcb.write_text('bad');raise ValueError('UNEXPLAINED')
            def independent():
                self.assertEqual(pcb.read_text(),'R0')
                pcb.write_text('R0+R4');return {'status':'success'}
            result=run_locked_stages(out,[('R0',first,()),('R1',fail,()),
                ('R2',lambda:self.fail('dependent must not execute'),('R1',)),('R4',independent,())])
            self.assertEqual(pcb.read_text(),'R0+R4')
            self.assertEqual(result['locked_stages'],['R0','R4'])
            self.assertEqual(result['stages']['R2']['status'],'blocked_by_dependency')
            self.assertEqual(json.loads((out/'source-sequence-report.json').read_text())['last_locked_stage'],'R4')

    def test_returned_failure_restores_only_that_step_and_preserves_deferral(self):
        with TemporaryDirectory() as d:
            out=Path(d);pcb=out/'project.kicad_pcb';pcb.write_text('A')
            def accepted():pcb.write_text('rules');return {'status':'success','deferred_with_proof':[{'step':'C2','proof':'p.json'}]}
            def rejected():pcb.write_text('bad');return {'status':'rolled_back','reason':'unexplained'}
            r=run_locked_stages(out,[('rules',accepted,()),('C2',rejected,())])
            self.assertEqual(pcb.read_text(),'rules')
            self.assertEqual(r['stages']['rules']['deferred_with_proof'][0]['step'],'C2')

    def test_new_warning_and_incomplete_or_unknown_evidence_are_blocked(self):
        violation={'type':'track_dangling','severity':'warning','items':[{'uuid':'u'}]}
        after={'violations':[violation]}
        for proof in (None,{'classification':'UNEXPLAINED'}, {'classification':'KICAD_ONLY','evidence':[]},
                      {'classification':'anything','evidence':['p.json'],'verified':True}):
            self.assertEqual(classified_regression({},after,lambda c,v:proof)['status'],'error')
        proof={'classification':'KICAD_ONLY','evidence':['p.json'],'verified':True,
               'reason':'both endpoints covered by one fixed graphic; source mechanism verified'}
        r=classified_regression({},after,lambda c,v:proof)
        self.assertEqual(r['status'],'success');self.assertEqual(r['accepted'][0]['violation'],violation)
        self.assertEqual(len(after['violations']),1)  # Never remove/rewrite the report.

    def test_multiplicity_and_severity_changes_are_not_hidden(self):
        v={'type':'clearance','severity':'error','items':[{'uuid':'a'},{'uuid':'b'}]}
        r=classified_regression({'violations':[v]},{'violations':[v,v]},lambda c,v:None)
        self.assertEqual(len(r['unexplained']),1)

    def test_resume_rejects_changed_locked_file(self):
        with TemporaryDirectory() as d:
            out=Path(d);p=out/'project.kicad_pcb';p.write_text('one')
            run_locked_stages(out,[('R0',lambda:{'status':'success'},())])
            r=run_locked_stages(out,[('R1',lambda:{'status':'success'},('R0',))],resume=True)
            self.assertEqual(r['locked_stages'],['R0','R1'])
            p.write_text('unreviewed')
            with self.assertRaises(ValueError):run_locked_stages(out,[],resume=True)

