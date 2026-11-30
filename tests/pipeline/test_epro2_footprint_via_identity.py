from copy import deepcopy
from types import SimpleNamespace
import unittest

from jlc2kicad_tool.conversion.pcb.epro2_board import pcb_components
from jlc2kicad_tool.source.epro2 import Document, Record
from jlc2kicad_tool.source.epro2_design import Coverage


def fixture():
    component=Record('COMPONENT','c1',1,1,{'attrs':{'Designator':'U1','Footprint':'fp'}})
    pad=Record('PAD','p1',1,2,{'num':'1'})
    via=Record('VIA','v1',1,3,{})
    fp=Document('FOOTPRINT','fp',1,[pad,via])
    nets=[Record('PAD_NET',('PAD_NET','c1','1','p1'),1,4,{'padNet':'PAD_NET'}),
          Record('PAD_NET',('PAD_NET','c1','v1','v1'),1,5,{'padNet':'VIA_NET'})]
    pcb=Document('PCB','board',1,[component,*nets])
    snapshot=SimpleNamespace(project={'editorVersion':'3.2.149.88089769'},diagnostics=[])
    design=SimpleNamespace(pcb=pcb,snapshot=snapshot,lookup=lambda identity,kind:fp)
    return design,fp,nets,Coverage(snapshot)


class FootprintViaIdentityTest(unittest.TestCase):
    def test_explicit_via_net_is_resolved_without_inventing_schematic_pin(self):
        for net in ('VIA_NET',''):
            design,fp,rows,evidence=fixture();rows[1].data['padNet']=net
            _,bindings,signals=pcb_components(design,evidence)
            self.assertEqual(bindings['c1'],{'p1':rows[0],'v1':rows[1]})
            self.assertEqual(signals,{('U1','1'):'PAD_NET'})
            self.assertFalse(evidence.diagnostics)
            record,=evidence.objects
            self.assertEqual(record['source_net'],net)
            self.assertEqual(record['status'],'SOURCE_IDENTITY_ONLY')
            self.assertFalse(record['native_object_written'])

    def test_invalid_via_binding_does_not_change_pad_binding(self):
        for variant in ('unknown-version','wrong-number','non-string-number','missing-object','duplicate-object',
                        'pad-via-collision','unknown-object','missing-net','non-string-net','invalid-net-payload'):
            design,fp,rows,evidence=fixture()
            if variant=='unknown-version':design.snapshot.project['editorVersion']='unknown'
            if variant=='wrong-number':rows[1]=Record('PAD_NET',('PAD_NET','c1','wrong','v1'),1,5,{'padNet':'VIA_NET'});design.pcb.records[-1]=rows[1]
            if variant=='non-string-number':rows[1]=Record('PAD_NET',('PAD_NET','c1',1,'v1'),1,5,{'padNet':'VIA_NET'});design.pcb.records[-1]=rows[1]
            if variant=='missing-object':fp.records.pop()
            if variant=='duplicate-object':fp.records.append(deepcopy(fp.records[-1]))
            if variant=='pad-via-collision':fp.records.append(Record('PAD','v1',1,6,{'num':'v1'}))
            if variant=='unknown-object':fp.records[-1]=Record('UNKNOWN','v1',1,3,{})
            if variant=='missing-net':rows[1].data.clear()
            if variant=='non-string-net':rows[1].data['padNet']=None
            if variant=='invalid-net-payload':
                rows[1]=Record('PAD_NET',rows[1].identifier,1,5,[]);design.pcb.records[-1]=rows[1]
            _,bindings,signals=pcb_components(design,evidence)
            with self.subTest(variant=variant):
                self.assertEqual(bindings['c1'],{'p1':rows[0]})
                self.assertEqual(signals,{('U1','1'):'PAD_NET'})
                self.assertTrue(evidence.incomplete)
                self.assertFalse(evidence.objects)

    def test_conflicting_or_repeated_bindings_are_not_silently_overwritten(self):
        for target in ('p1','v1'):
            for same_value in (False,True):
                design,_,rows,evidence=fixture();original=rows[0 if target=='p1' else 1]
                duplicate=deepcopy(original)
                if not same_value:duplicate.data['padNet']='CONFLICT'
                design.pcb.records.append(duplicate)
                _,bindings,signals=pcb_components(design,evidence)
                with self.subTest(target=target,same_value=same_value):
                    self.assertNotIn(target,bindings['c1'])
                    self.assertEqual(signals,{} if target=='p1' else {('U1','1'):'PAD_NET'})
                    self.assertTrue(evidence.incomplete)
                    if target=='v1':self.assertFalse(evidence.objects)

    def test_unverified_via_geometry_is_not_reported_as_converted(self):
        design,fp,_,evidence=fixture()
        fp.records[-1].data.update(viaType='UNKNOWN',holeDiameter=-1)
        _,bindings,_=pcb_components(design,evidence)
        self.assertIn('v1',bindings['c1'])
        self.assertFalse(evidence.objects[0]['native_object_written'])
        self.assertEqual(evidence.objects[0]['status'],'SOURCE_IDENTITY_ONLY')
