from copy import deepcopy
from pathlib import Path
import unittest
from unittest.mock import patch
import sexpdata
from jlc2kicad_tool.native.backend import run_analysis_kicad
from jlc2kicad_tool.native.check_determinism import board_snapshot, compare_snapshots


class AcceptancePolicyTests(unittest.TestCase):
    def test_all_track_errors_added_once_without_mutating_caller(self):
        for args in (['pcb','drc','--format','json'], ['pcb','drc','--all-track-errors']):
            original=list(args)
            with patch('jlc2kicad_tool.native.backend.run_kicad') as run:
                run_analysis_kicad(Path('cli'),args,Path('.'),Path('runtime'))
                self.assertEqual(run.call_args.args[1].count('--all-track-errors'),1)
            self.assertEqual(args,original)

    def test_non_drc_commands_unchanged(self):
        for args in (['sch','erc'],['pcb','export','gerbers']):
            with patch('jlc2kicad_tool.native.backend.run_kicad') as run:
                run_analysis_kicad(Path('cli'),args,Path('.'),Path('runtime'))
                self.assertEqual(run.call_args.args[1],args)

    def board(self,layer):
        return sexpdata.loads(f'''(kicad_pcb (zone (uuid "z") (layer "{layer}") (net "")
          (polygon (pts (xy 1 1) (xy 3 1) (xy 3 3)))
          (filled_polygon (layer "{layer}") (pts (xy 1 1) (xy 2 1) (xy 2 2)))))''')

    def test_only_mask_fill_cache_is_deferred_and_recorded(self):
        for layer in ('F.Mask','B.Mask','F.Cu','User.1'):
            a=self.board(layer);b=deepcopy(a);b[1][-1][-1][-1][-1]+=0.000001
            x=compare_snapshots(board_snapshot(a),board_snapshot(b))
            self.assertEqual(x['equal'],layer in ('F.Mask','B.Mask'))
            self.assertTrue(x['geometry_multiset'])
            if layer in ('F.Mask','B.Mask'):
                self.assertTrue(x['deferred_mask_zone_cache'])
                self.assertFalse(compare_snapshots(board_snapshot(a),board_snapshot(b),defer_mask_zone_cache=False)['equal'])

    def test_mask_outline_network_and_drc_remain_blocking(self):
        a=self.board('F.Mask')
        for old,new in [('(xy 3 3)','(xy 3 3.001)'),('(net "")','(net "GND")')]:
            b=sexpdata.loads(sexpdata.dumps(a).replace(old,new))
            self.assertFalse(compare_snapshots(board_snapshot(a),board_snapshot(b))['equal'])
        sa=board_snapshot(a);sb=deepcopy(sa);sa['drc_multiset']=[]
        sb['drc_multiset']=['["clearance","error",[]]']
        self.assertFalse(compare_snapshots(sa,sb)['equal'])
