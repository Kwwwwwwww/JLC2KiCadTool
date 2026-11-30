import unittest
from unittest.mock import patch
from types import SimpleNamespace as Obj

from jlc2kicad_tool.conversion.schematic.board_associations import anonymous_names, pinless_mounts, placed_footprints, placed_library, symbol_link


class BoardAssociations(unittest.TestCase):
    def test_anonymous_slash_label_uses_source_spelling_with_exact_pin_membership(self):
        pins = {('X', '1'): 'signal/alternate', ('Y', '2'): 'signal/alternate'}
        self.assertEqual(anonymous_names({'group': set(pins)}, pins, set()), {'group': 'signal/alternate'})
        self.assertFalse(anonymous_names({'group': {('X', '1')}}, pins, set()))

    def test_anonymous_differential_alias_must_have_unique_target_and_full_group(self):
        a, b = ('A', '1'), ('B', '1')
        nets = {a: '$1', b: '$2'}
        aliases = {'$1': 'PAIR_N', '$2': 'PAIR_P'}
        groups = {'left': {a}, 'right': {b}}
        self.assertEqual(anonymous_names(groups, nets, {'PAIR_P'}, aliases), {'left': '$1'})
        self.assertFalse(anonymous_names({'left': {a,b}}, nets, set(), aliases))
        self.assertFalse(anonymous_names(groups, nets, set(), {'$1':'same','$2':'same'}))

    def test_pinless_mount_requires_matching_source_instance_and_unassigned_hole(self):
        row = Obj(kind='COMPONENT', identifier='s', data={})
        inst = Obj(identity='id', ref='X', symbol='symbol', footprint='footprint', row=row,
                   attrs={'Device':'device','Convert to PCB':'yes'})
        hole = Obj(identifier='hole',kind='VIA',data=dict(netName='',viaType='NORMAL',holeDiameter=10,viaDiameter=10))
        fp = Obj(records=[hole])
        binding = Obj(kind='PAD_NET',identifier=('PAD_NET','b','hole','hole'),data={'padNet':''})
        page = Obj(uuid='page',records=[row])
        design = Obj(pages=[page],pcb=Obj(records=[binding]))
        def verify():
            return pinless_mounts(design, {'b':(inst,fp)}, {'b':{'hole':binding}})
        with patch('jlc2kicad_tool.conversion.schematic.board_associations.component',return_value=inst):
            self.assertEqual(verify(),{('page','s')})
            binding.data['padNet']='GND'
            self.assertFalse(verify())
            binding.data['padNet']=''
            fp.records.append(Obj(kind='PAD',data={}))
            self.assertFalse(verify())
            fp.records.pop()
            design.pcb.records.append(binding)
            self.assertFalse(verify())
            design.pcb.records.pop()
            page.records.append(row)
            self.assertFalse(verify())

    def test_complete_partition_and_rejections(self):
        a, b = ('X', '1'), ('Y', '2')
        pins = {a: '$1N8', b: '$1N8'}
        self.assertEqual(anonymous_names({'a': {a, b}}, pins, {}), {'a': '$1N8'})
        for groups, reserved in [({'a': {a}}, set()), ({'a': {a, b}}, {'$1N8'}),
                                 ({'a': {a, b}, 'b': {a, b}}, set()),
                                 ({'a': {a, b, ('Z', '2')}}, set())]:
            self.assertFalse(anonymous_names(groups, pins, reserved))

    def test_lineage_and_unique_claim(self):
        inst = Obj(identity='id', ref='X', footprint='library', attrs={'Device': 'd'})
        record = Obj(kind='META', data={'source': 'library|revision'})
        local = Obj(uuid='local', records=[record])
        claims = placed_footprints({'a': (inst, local)})
        self.assertEqual(placed_library(inst, claims), 'local')
        record.data['source'] = 'other|revision'
        self.assertEqual(placed_library(inst, claims), 'library')
        self.assertFalse(placed_footprints({'a': (inst, local), 'b': (inst, local)}))

    def test_multi_unit_link_requires_consensus(self):
        a = dict(unit=1, symbol='s', value='v', attrs={'Device': 'd'})
        b = dict(a, unit=2)
        self.assertIs(symbol_link([b, a]), a)
        self.assertIsNone(symbol_link([a, a]))
        self.assertIsNone(symbol_link([a, dict(b, value='other')]))
