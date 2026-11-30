from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
import sexpdata
from jlc2kicad_tool.conversion.models3d.core import sha256
from jlc2kicad_tool.conversion.models3d.library_binding import choose_default, declared_config, insert_library_model, nodes, report_model, strip_models, sync_libraries, Unsupported


def fixture(project):
    lib=project/'local.pretty';lib.mkdir();(project/'models').mkdir()
    model=project/'models/part.step';model.write_text('synthetic test asset',encoding='utf-8')
    (lib/'P.kicad_mod').write_text('(footprint "P" (version 20260206) (layer "F.Cu") (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu")))',encoding='utf-8')
    (project/'fp-lib-table').write_text('(fp_lib_table (lib (name "local") (type "KiCad") (uri "${KIPRJMOD}/local.pretty")))',encoding='utf-8')
    (project/'sheet.kicad_sch').write_text('unchanged schematic',encoding='utf-8')
    source=[];bindings=[];fps=[]
    for i in range(2):
        source.append({'uid':f'source-{i}','raw':{'footprint_uuid':'source-footprint','attributes':{'3D Model':'model-uuid','3D Model Transform':'1,1,0,0,0,0,0,0,0'}}})
        b={'target_uuid':f'fp-{i}','source_id':f'source-{i}','model_sha256':sha256(model),
           'model':{'path':'${KIPRJMOD}/models/part.step','offset':[i*.0001,0,.5],'rotate':[0,0,0],'scale':[1,1,1]}}
        bindings.append(b)
        fps.append(f'(footprint "local:P" (uuid "fp-{i}") (property "Reference" "X") '+sexpdata.dumps(report_model(b))+')')
    board=project/'project.kicad_pcb';board.write_text('(kicad_pcb '+' '.join(fps)+')',encoding='utf-8')
    return {'output_board':str(board),'source_components':source,'bindings':bindings,
            'models':[{'sha256':sha256(model),'reopened':{'solids':1,'volume_mm3':1.,'bbox_mm':[-.5,-.5,0,.5,.5,1]}}]}


class LibraryBindingTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name);self.report=fixture(self.root)
    def tearDown(self):self.temp.cleanup()
    def run_sync(self):return sync_libraries(self.root,self.report)
    def test_write_default_keep_board_schematic_geometry(self):
        board=Path(self.report['output_board']);old=board.read_bytes();lib=self.root/'local.pretty/P.kicad_mod';geometry=sexpdata.loads(lib.read_text())
        r=self.run_sync();self.assertEqual(r['summary']['libraries_with_models'],1);self.assertEqual(r['summary']['covered_board_instances'],2)
        self.assertEqual(board.read_bytes(),old);self.assertTrue(r['schematics_unchanged'])
        self.assertEqual(strip_models(sexpdata.loads(lib.read_text())),geometry)
        self.assertEqual(len(nodes(sexpdata.loads(lib.read_text()),'model')),1)
        self.assertTrue((self.root/'validation/library-before-3d/local.pretty/P.kicad_mod').is_file())
    def test_idempotent(self):
        self.run_sync();self.assertEqual(self.run_sync()['summary']['updated_files'],0)
    def test_conflicting_source_models_rejected(self):
        self.report['source_components'][1]['raw']['attributes']['3D Model']='different'
        self.assertEqual(self.run_sync()['summary']['rejected_groups'],1)
        self.assertEqual(nodes(sexpdata.loads((self.root/'local.pretty/P.kicad_mod').read_text()),'model'),[])
    def test_unknown_transform_rejected(self):
        self.report['source_components'][0]['raw']['attributes']['3D Model Transform']='unknown'
        self.assertEqual(self.run_sync()['summary']['rejected_groups'],1)
    def test_missing_model_file(self):
        (self.root/'models/part.step').unlink()
        self.assertEqual(self.run_sync()['summary']['rejected_groups'],1)
    def test_changed_asset_rejected(self):
        (self.root/'models/part.step').write_text('changed')
        self.assertEqual(self.run_sync()['summary']['rejected_groups'],1)
    def test_missing_library_file(self):
        (self.root/'local.pretty/P.kicad_mod').unlink()
        self.assertEqual(self.run_sync()['summary']['rejected_groups'],1)
    def test_existing_conflicting_library_model(self):
        p=self.root/'local.pretty/P.kicad_mod';m=report_model(self.report['bindings'][0]);m[1]='${KIPRJMOD}/models/another.step'
        p.write_text(insert_library_model(p.read_text(),m)[0]);before=p.read_bytes()
        self.assertEqual(self.run_sync()['summary']['rejected_groups'],1);self.assertEqual(p.read_bytes(),before)
    def test_unsafe_library_uri(self):
        (self.root/'fp-lib-table').write_text('(fp_lib_table (lib (name "local") (type "KiCad") (uri "${KIPRJMOD}/../external.pretty")))')
        with self.assertRaises(Unsupported):self.run_sync()
    def test_mixed_model_presence_rejected(self):
        self.report['bindings'].pop()
        self.assertEqual(self.run_sync()['summary']['rejected_groups'],1)
    def test_missing_models_normal(self):
        self.report['bindings']=[]
        r=self.run_sync();self.assertEqual(r['summary']['libraries_without_models'],1);self.assertEqual(r['summary']['rejected_groups'],0)
    def test_large_offset_conflict(self):
        c={'source':self.report['source_components'][0],'model':report_model(self.report['bindings'][0]),'binding':self.report['bindings'][0],'stats':self.report['models'][0]['reopened']}
        d=deepcopy(c);d['model'][2][1][1]=.1
        with self.assertRaises(Unsupported):choose_default([c,d])
    def test_geometry_conflict(self):
        c={'source':self.report['source_components'][0],'model':report_model(self.report['bindings'][0]),'binding':self.report['bindings'][0],'stats':self.report['models'][0]['reopened']}
        d=deepcopy(c);d['stats']['volume_mm3']=2
        with self.assertRaises(Unsupported):choose_default([c,d])
    def test_nonfinite_geometry_evidence_rejected(self):
        self.report['models'][0]['reopened']['volume_mm3']=float('nan')
        self.assertEqual(self.run_sync()['summary']['rejected_groups'],1)
    def test_hidden_existing_library_model_is_a_conflict(self):
        p=self.root/'local.pretty/P.kicad_mod';m=report_model(self.report['bindings'][0]);m.append([sexpdata.Symbol('hide')])
        original=p.read_text();p.write_text(original[:-1]+' '+sexpdata.dumps(m)+')');before=p.read_bytes()
        self.assertEqual(self.run_sync()['summary']['rejected_groups'],1);self.assertEqual(p.read_bytes(),before)


if __name__=='__main__':unittest.main(verbosity=2)
