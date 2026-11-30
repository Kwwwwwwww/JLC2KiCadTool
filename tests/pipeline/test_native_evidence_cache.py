from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json,subprocess,unittest,os
from jlc2kicad_tool.native.evidence_cache import NativeEvidenceCache,project_inputs,tree,digest,options,CacheIneligible,fingerprint
from jlc2kicad_tool.native.backend import CommandResult


def fixture(project):
    project.mkdir()
    for name,text in {'project.kicad_pcb':'(kicad_pcb)','project.kicad_pro':'{}','project.kicad_dru':'(version 1)',
            'project.kicad_sch':'(kicad_sch (sheet (property "Sheetfile" "child.kicad_sch")))',
            'child.kicad_sch':'(kicad_sch)','project-easyedapro.kicad_sym':'(kicad_symbol_lib)',
            'sym-lib-table':'(sym_lib_table (lib (name "project-easyedapro") (uri "${KIPRJMOD}/project-easyedapro.kicad_sym")))',
            'fp-lib-table':'(fp_lib_table (lib (name "project-easyedapro") (uri "${KIPRJMOD}/project-easyedapro.pretty")))'}.items():
        (project/name).write_text(text)
    (project/'project-easyedapro.pretty').mkdir();(project/'project-easyedapro.pretty/x.kicad_mod').write_text('(footprint "x")')


class EvidenceCacheTest(unittest.TestCase):
    @unittest.skipUnless(os.name=='nt','Windows isolated runtime')
    def test_relocated_projects_share_key_but_real_configuration_and_runtime_changes_do_not(self):
        with TemporaryDirectory() as d:
            from jlc2kicad_tool.native.backend import _local_environment
            root=Path(d);install=root/'install';(install/'bin').mkdir(parents=True);cli=install/'bin/kicad-cli.exe';cli.write_bytes(b'binary')
            args=['pcb','drc','--severity-all','--format','json','-o',str(root/'report.json'),'project.kicad_pcb'];specs=[]
            with patch('jlc2kicad_tool.native.font_dependencies.dependencies',return_value={'fonts':'verified-fixture'}):
                for n in ('a','b'):
                    p=root/n;fixture(p);runtime=root/(n+'-runtime');_local_environment(runtime,cli)
                    common=runtime/'kicad-config/10.0/kicad_common.json'
                    common.write_text(json.dumps({'system':{'working_dir':str(p),'language':'Default'}}))
                    specs.append(fingerprint(cli,args,p,runtime))
                self.assertEqual(specs[0],specs[1])
                common.write_text(json.dumps({'system':{'working_dir':str(p),'language':'English'}}))
                self.assertNotEqual(specs[1],fingerprint(cli,args,p,runtime))
                cli.write_bytes(b'changed binary')
                self.assertNotEqual(specs[1]['native_runtime'],fingerprint(cli,args,p,runtime)['native_runtime'])

    def test_project_closure_hashes_every_native_dependency_and_rejects_external_library(self):
        with TemporaryDirectory() as d:
            p=Path(d)/'project';fixture(p);initial=project_inputs(p)
            for name in initial:
                path=p/name;original=path.read_bytes();path.write_bytes(original+b'\n')
                self.assertNotEqual(project_inputs(p)[name],initial[name]);path.write_bytes(original)
            (p/'sym-lib-table').write_text('(sym_lib_table (lib (name "project-easyedapro") (uri "C:/outside.kicad_sym")))')
            with self.assertRaises(ValueError):project_inputs(p)
            for args in (['pcb','drc','--unknown','project.kicad_pcb'],['pcb','drc','--format','report','project.kicad_pcb']):
                with self.assertRaises(CacheIneligible):options(args)

    def test_hit_restores_saved_board_and_report_without_reusing_measurement_as_fresh(self):
        with TemporaryDirectory() as d:
            root=Path(d);p=root/'project';fixture(p);runtime=root/'runtime';runtime.mkdir();(runtime/'bin.dll').write_bytes(b'bin')
            output=root/'drc.json';cache=NativeEvidenceCache(root/'cache');calls=[]
            config={'precision':10,'threads':1};args=['pcb','drc','--severity-all','--schematic-parity','--refill-zones','--save-board','--format','json','-o',str(output),'project.kicad_pcb']
            def fingerprint(*_):return {'design':project_inputs(p),'runtime':tree(runtime),'settings':dict(config),'arguments':options(args)[0]}
            def run(*_):
                calls.append(1);output.write_text(json.dumps(dict(violations=[],unconnected_items=[],schematic_parity=[])))
                (p/'project.kicad_pcb').write_text('(kicad_pcb (saved yes))')
                return CommandResult(args,0,'complete','',{'wall_seconds':10})
            original=(p/'project.kicad_pcb').read_bytes()
            with patch('jlc2kicad_tool.native.evidence_cache.fingerprint',side_effect=fingerprint):
                first=cache.execute(root/'cli',args,p,runtime,10,run);self.assertEqual(first.evidence_cache['store'],'stored')
                (p/'project.kicad_pcb').write_bytes(original);output.unlink()
                hit=cache.execute(root/'cli',args,p,runtime,10,run)
                self.assertEqual(hit.evidence_cache['status'],'hit');self.assertEqual(len(calls),1)
                self.assertIsNone(hit.metrics);self.assertEqual(hit.evidence_cache['original_metrics']['wall_seconds'],10)
                self.assertIn('saved yes',(p/'project.kicad_pcb').read_text());self.assertTrue(output.is_file())
                for field,value in [('precision',50),('threads',2)]:
                    (p/'project.kicad_pcb').write_bytes(original);config[field]=value
                    result=cache.execute(root/'cli',args,p,runtime,10,run)
                    self.assertEqual(result.evidence_cache['status'],'miss')
                config.update(precision=10,threads=1);(p/'project.kicad_pcb').write_bytes(original)
                entry=cache.root/first.evidence_cache['key'];(entry/'drc.json').write_text('corrupt')
                result=cache.execute(root/'cli',args,p,runtime,10,run)
                self.assertEqual(result.evidence_cache['status'],'miss')
                self.assertIn('invalid',result.evidence_cache['store'])

    def test_failed_timeout_and_changed_dependencies_are_not_stored(self):
        with TemporaryDirectory() as d:
            root=Path(d);p=root/'project';fixture(p);cache=NativeEvidenceCache(root/'cache');output=root/'drc.json'
            args=['pcb','drc','--severity-all','--format','json','-o',str(output),'project.kicad_pcb']
            def fingerprint(*_):return {'design':project_inputs(p)}
            with patch('jlc2kicad_tool.native.evidence_cache.fingerprint',side_effect=fingerprint):
                result=cache.execute(root/'cli',args,p,root,10,lambda *_:CommandResult(args,3,'','failed'))
                self.assertEqual(list(cache.root.iterdir()),[])
                def timeout(*_):raise subprocess.TimeoutExpired(args,10)
                with self.assertRaises(subprocess.TimeoutExpired):cache.execute(root/'cli',args,p,root,10,timeout)
                def change(*_):
                    (p/'project.kicad_dru').write_text('(version 1)\n');output.write_text(json.dumps(dict(violations=[],unconnected_items=[],schematic_parity=[])))
                    return CommandResult(args,0,'','')
                result=cache.execute(root/'cli',args,p,root,10,change)
                self.assertIn('dependencies changed',result.evidence_cache['store']);self.assertEqual(list(cache.root.iterdir()),[])


if __name__=='__main__':unittest.main()
