from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest
from zipfile import ZipFile

from jlc2kicad_tool.source.epro_net_audit import audit_nets
from jlc2kicad_tool.conversion.repair.epro_repair import apply_pad_nets, transactional_stage
from jlc2kicad_tool.kicad.kicad_document import S, nodes, read, value, write


class NetAuditTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(); self.root = Path(self.temp.name)
        self.source = self.root/'sample.epro'
        self.rows = [['COMPONENT', 'c', '', 1, 0, 0, 0],
                     ['ATTR', 'a', 0, 'c', 0, 0, 0, 'Designator', 'J1'],
                     ['ATTR', 'b', 0, 'c', 0, 0, 0, 'Footprint', 'fp']]
        self.pads = [['PAD', 'p'+str(i), 0, '', 12, '0', i*100, 0] for i in range(4)]
        self.rows += [['PAD_NET', 'c', '0', 'GND', p[1]] for p in self.pads]
        self.board = [S('kicad_pcb'), [S('footprint'), 'fp', [S('uuid'), 'f'], [S('layer'), 'F.Cu'],
                      [S('property'), 'Reference', 'J1'],
                      *[[S('pad'), '0', S('thru_hole'), S('circle'), [S('at'), i*2.54, 0],
                         [S('uuid'), 'u'+str(i)], [S('size'), 1, 1]] for i in range(4)]]]

    def tearDown(self):
        self.temp.cleanup()

    def audit(self):
        with ZipFile(self.source, 'w') as z:
            z.writestr('PCB/b.epcb', '\n'.join(json.dumps(r) for r in self.rows))
            z.writestr('FOOTPRINT/fp.efoo', '\n'.join(json.dumps(r) for r in [['CANVAS',0,0],*self.pads]))
        return audit_nets(self.source, 'b', self.board)

    def test_duplicate_numbers_remain_distinct_pad_identities(self):
        a = self.audit()
        self.assertEqual({p['source_pad_id'] for p in a['actions']}, {'p0','p1','p2','p3'})
        apply_pad_nets(self.board, a['actions'])
        self.assertFalse(self.audit()['findings'])

    def test_missing_id_and_ambiguous_number_is_unverifiable(self):
        self.rows[-1] = self.rows[-1][:4]
        a = self.audit()
        self.assertEqual(len(a['actions']), 3)
        self.assertTrue(any(f['code']=='pad_net_unverifiable' for f in a['findings']))

    def test_conflicting_source_net_is_not_repaired(self):
        self.rows.append(['PAD_NET','c','0','VCC','p0'])
        self.assertNotIn('p0', {p['source_pad_id'] for p in self.audit()['actions']})

    def test_coincident_imported_pads_are_not_repaired(self):
        fp = nodes(self.board, 'footprint')[0]
        fp.append([S('pad'),'0',S('thru_hole'),S('circle'),[S('at'),0,0],[S('uuid'),'other']])
        self.assertNotIn('p0', {p['source_pad_id'] for p in self.audit()['actions']})

    def test_missing_geometry_never_guesses(self):
        self.pads[0] = self.pads[0][:6]
        self.assertNotIn('p0', {p['source_pad_id'] for p in self.audit()['actions']})

    def test_transaction_rolls_back_on_new_violation(self):
        a = self.audit(); path = self.root/'project.kicad_pcb'; write(path,self.board); original=path.read_bytes()
        def drc(label):
            return {'violations': [] if label.endswith('before') else [{'type':'clearance','severity':'error','items':[]}]}
        r = transactional_stage(self.root,'net',a['actions'],apply_pad_nets,drc,allowed_fields=('net',))
        self.assertEqual(r['status'],'rolled_back'); self.assertEqual(path.read_bytes(),original)

    def test_transaction_accepts_net_only_and_rejects_geometry(self):
        a = self.audit(); path=self.root/'project.kicad_pcb';write(path,self.board)
        r=transactional_stage(self.root,'net',a['actions'],apply_pad_nets,lambda label:{},allowed_fields=('net',))
        self.assertEqual(r['status'],'success')
        self.assertEqual(value(nodes(nodes(read(path),'footprint')[0],'pad')[0],'net'),'GND')
        write(path,self.board)
        def bad(board, actions):
            apply_pad_nets(board,actions)
            nodes(nodes(board,'footprint')[0],'pad')[0].append([S('drill'),2])
        r=transactional_stage(self.root,'bad',a['actions'],bad,lambda label:{},allowed_fields=('net',))
        self.assertEqual(r['status'],'rolled_back')

    def test_graphic_changes_are_also_rolled_back(self):
        a=self.audit();path=self.root/'project.kicad_pcb';write(path,self.board)
        def bad(board, actions):
            apply_pad_nets(board,actions)
            board.append([S('gr_line'),[S('uuid'),'edge'],[S('start'),0,0],[S('end'),1,1]])
        r=transactional_stage(self.root,'graphic',a['actions'],bad,lambda label:{},allowed_fields=('net',))
        self.assertEqual(r['status'],'rolled_back')


if __name__ == '__main__':
    unittest.main()
