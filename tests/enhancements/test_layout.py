from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace as Obj
import json
import os
import tempfile
import unittest

from jlc2kicad_tool.conversion.schematic.enhancements.layout import *


def record(kind, id_, **data):
    return Obj(kind=kind, identifier=id_, data=data, line=1)


def fixture():
    text = record('TEXT','note',x=30,y=-50,value='text',rotation=0,align=None,
                  version='2.0',fontFamily=None,fontSize=20,fontWeight=True,italic=False)
    rect = record('RECT','outer',dotX1=0,dotY1=-100,dotX2=200,dotY2=0,strokeWidth=1)
    lib = Obj(uuid='frame',kind='SYMBOL',records=[record('META','meta',title='Frame',docType=20),
              record('CANVAS','canvas',originX=0,originY=0),rect])
    comp = record('COMPONENT','frame-instance',x=0,y=0,rotation=0,isMirror=False,attrs={'Symbol':'frame'})
    page = Obj(uuid='page',kind='SCH_PAGE',records=[record('META','meta',title='Page'),comp,text])
    import sexpdata
    doc=sexpdata.loads(f'''(kicad_sch (version 20260306) (uuid "{uid(page.uuid,'screen')}")
      (paper "User" 80 60)
      (lib_symbols (symbol "lib:Frame" (symbol "Frame_0_1"
        (rectangle (start 0 25.4) (end 50.8 0) (stroke (width 0.254) (type default)) (fill (type none))))))
      (symbol (lib_id "lib:Frame") (at 10 30 0) (uuid "{uid(page.uuid,'component',comp.identifier)}")
        (property "Reference" "#FRAME1" (at 10 30 0) (effects (font (size 1 1)) (hide yes))))
      (text "text" (at 17.62 17.3 0) (effects (font (size 3.048 3.048))) (uuid "{uid(page.uuid,text.identifier,'graphic')}"))
      (wire (pts (xy 15 10) (xy 20 10)) (stroke (width 0) (type default)) (uuid "wire")))''')
    return page,{'frame':lib},doc,text,comp,rect


class LayoutTests(unittest.TestCase):
    def setUp(self):
        self.page,self.docs,self.doc,self.text,self.frame,self.rect=fixture()
        self.target=nodes(self.doc,'text')[0]

    def test_text_default_left_bottom_and_bold(self):
        before=deepcopy(self.target)
        self.assertIsNone(repair_text(self.target,self.text,[10,30]))
        self.assertEqual(list(map(str,one(one(self.target,'effects'),'justify')[1:])),['left','bottom'])
        self.assertIn(S('bold'),one(one(self.target,'effects'),'font'))
        self.assertEqual(one(self.target,'at'),one(before,'at'))

    def test_multiline_keeps_vertical_and_repairs_horizontal(self):
        self.text.data['value']='first\nsecond';self.target[1]='first\nsecond'
        note=repair_text(self.target,self.text,[10,30])
        self.assertIn('preserved',note)
        self.assertEqual(list(map(str,one(one(self.target,'effects'),'justify')[1:])),['left'])

    def test_all_explicit_single_line_alignments(self):
        for align,want in ALIGNMENTS.items():
            with self.subTest(align=align):
                target=deepcopy(self.target);self.text.data['align']=align
                repair_text(target,self.text,[10,30])
                self.assertEqual(tuple(map(str,(one(one(target,'effects'),'justify') or [])[1:])),want)

    def test_unknown_alignment_rejected(self):
        self.text.data['align']='LEFT_GUESSED'
        with self.assertRaises(FrameError):repair_text(self.target,self.text,[10,30])

    def test_missing_version_with_default_rejected(self):
        del self.text.data['version']
        with self.assertRaises(FrameError):repair_text(self.target,self.text,[10,30])

    def test_rotated_text_rejected(self):
        self.text.data['rotation']=90
        with self.assertRaises(FrameError):repair_text(self.target,self.text,[10,30])

    def test_custom_font_rejected(self):
        self.text.data['fontFamily']='Unknown Font'
        with self.assertRaises(FrameError):repair_text(self.target,self.text,[10,30])

    def test_invalid_style_rejected_without_edit(self):
        before=deepcopy(self.target);self.text.data['fontWeight']='heavy'
        with self.assertRaises(FrameError):repair_text(self.target,self.text,[10,30])
        self.assertEqual(self.target,before)

    def test_target_coordinate_drift_rejected(self):
        one(self.target,'at')[1]+=1
        with self.assertRaises(FrameError):repair_text(self.target,self.text,[10,30])

    def test_content_mismatch_rejected(self):
        self.target[1]='edited by user'
        with self.assertRaises(FrameError):repair_text(self.target,self.text,[10,30])

    def test_changed_font_size_rejected(self):
        one(one(one(self.target,'effects'),'font'),'size')[1]=9
        with self.assertRaises(FrameError):repair_text(self.target,self.text,[10,30])

    def test_unspecified_source_font_size_rejected(self):
        self.text.data['fontSize']=None
        with self.assertRaises(FrameError):repair_text(self.target,self.text,[10,30])

    def test_frame_preserves_input_viewport_and_geometry(self):
        lib=deepcopy(one(self.doc,'lib_symbols'))
        wire=deepcopy(nodes(self.doc,'wire')[0])
        report=repair_page(self.doc,self.page,self.docs)
        self.assertEqual(report['paper_mm'],[80,60])
        self.assertEqual(report['translation_mm'],[0,0])
        self.assertTrue(report['original_viewport_preserved'])
        self.assertEqual(one(self.doc,'lib_symbols'),lib)
        points=one(nodes(self.doc,'wire')[0],'pts')
        self.assertEqual(round(points[2][1]-points[1][1],6),5)
        self.assertEqual(value(nodes(self.doc,'wire')[0],'uuid'),value(wire,'uuid'))
        self.assertTrue(report['electrical_and_relative_geometry_invariant'])

    def test_wire_outside_frame_remains_visible_and_unmoved(self):
        points=one(nodes(self.doc,'wire')[0],'pts')
        points[2][1:]=[75,55]
        original=deepcopy(points)
        report=repair_page(self.doc,self.page,self.docs)
        self.assertEqual(report['paper_mm'],[80,60])
        self.assertEqual(one(nodes(self.doc,'wire')[0],'pts'),original)

    def test_frame_extends_page_without_discarding_original_right_bottom(self):
        plan=preserving_page_plan(self.doc,[-5,-10,90,70])
        self.assertEqual(plan['translation_mm'],[5,10])
        self.assertEqual(plan['paper_mm'],[95,80])

    def test_small_input_page_expands_to_complete_frame_stroke(self):
        one(self.doc,'paper')[2:]=[20,20]
        report=repair_page(self.doc,self.page,self.docs)
        self.assertAlmostEqual(report['paper_mm'][0],60.927,places=5)
        self.assertAlmostEqual(report['paper_mm'][1],30.127,places=5)
        self.assertEqual(report['translation_mm'],[0,0])

    def test_outward_rounding_keeps_both_rectangles(self):
        bbox=[-0.0000004,-0.0000004,80.0000004,60.0000004]
        plan=preserving_page_plan(self.doc,bbox)
        dx,dy=plan['translation_mm'];w,h=plan['paper_mm']
        self.assertGreaterEqual(bbox[0]+dx,0)
        self.assertGreaterEqual(bbox[1]+dy,0)
        self.assertGreaterEqual(w,bbox[2]+dx)
        self.assertGreaterEqual(h,bbox[3]+dy)

    def test_float_roundoff_does_not_expand_page_on_each_run(self):
        one(self.doc,'paper')[2:]=[384.81,264.16]
        plan=preserving_page_plan(self.doc,[0,-1e-14,297.434,209.804])
        self.assertEqual(plan['paper_mm'],[384.81,264.16])
        self.assertEqual(plan['translation_mm'],[0,0])

    def test_unknown_named_paper_rejected_without_modification(self):
        one(self.doc,'paper')[:]=[S('paper'),'A4']
        before=deepcopy(self.doc)
        with self.assertRaisesRegex(FrameError,'explicit User'):
            repair_page(self.doc,self.page,self.docs)
        self.assertEqual(self.doc,before)

    def test_invalid_original_page_sizes_rejected(self):
        for invalid in (0,-1,float('nan'),float('inf'),True):
            with self.subTest(value=invalid):
                one(self.doc,'paper')[2]=invalid
                with self.assertRaises(FrameError):
                    preserving_page_plan(self.doc,[0,0,50,40])

    def test_invalid_frame_bounds_rejected(self):
        for bbox in ([0,0,0,10],[0,0,float('nan'),10],[0,0,10]):
            with self.subTest(bbox=bbox):
                with self.assertRaises(FrameError):preserving_page_plan(self.doc,bbox)

    def test_oversized_combined_viewport_rejected_without_scaling(self):
        with self.assertRaisesRegex(FrameError,'no scaling or cropping'):
            preserving_page_plan(self.doc,[-1200,0,50,40])

    def test_repeated_page_repair_is_idempotent(self):
        repair_page(self.doc,self.page,self.docs)
        before=deepcopy(self.doc)
        report=repair_page(self.doc,self.page,self.docs)
        self.assertEqual(self.doc,before)
        self.assertEqual(report['translation_mm'],[0,0])

    def test_unsupported_text_retained_with_diagnostic(self):
        self.text.data['align']='unknown'
        effects=deepcopy(one(self.target,'effects'))
        report=repair_page(self.doc,self.page,self.docs)
        self.assertEqual(one(self.target,'effects'),effects)
        self.assertEqual(report['diagnostics'][0]['status'],'retained')

    def test_missing_frame_rejected(self):
        self.page.records.remove(self.frame)
        with self.assertRaises(FrameError):repair_page(self.doc,self.page,self.docs)

    def test_multiple_frames_rejected(self):
        duplicate=deepcopy(self.frame);duplicate.identifier='second'
        self.page.records.append(duplicate)
        with self.assertRaises(FrameError):repair_page(self.doc,self.page,self.docs)

    def test_mirrored_frame_rejected(self):
        self.frame.data['isMirror']=True
        with self.assertRaises(FrameError):repair_page(self.doc,self.page,self.docs)

    def test_rotated_frame_rejected(self):
        self.frame.data['rotation']=90
        with self.assertRaises(FrameError):repair_page(self.doc,self.page,self.docs)

    def test_ambiguous_outer_frame_rejected(self):
        self.docs['frame'].records.append(deepcopy(self.rect))
        with self.assertRaises(FrameError):repair_page(self.doc,self.page,self.docs)

    def test_scale_mismatch_rejected(self):
        self.rect.data['dotX2']=201
        with self.assertRaises(FrameError):repair_page(self.doc,self.page,self.docs)

    def test_missing_text_target_rejected(self):
        self.doc.remove(self.target)
        with self.assertRaises(FrameError):repair_page(self.doc,self.page,self.docs)

    def test_ambiguous_text_target_rejected(self):
        self.doc.append(deepcopy(self.target))
        with self.assertRaises(FrameError):repair_page(self.doc,self.page,self.docs)

    def test_unknown_geometric_object_rejected(self):
        self.doc.append([S('unknown_shape'),[S('at'),1,2]])
        with self.assertRaises(FrameError):repair_page(self.doc,self.page,self.docs)

    def test_profile_is_local_and_disables_only_page_limits(self):
        env=os.environ.copy()
        with tempfile.TemporaryDirectory() as folder:
            output=Path(folder)
            view_profile(output,'project.kicad_sch',Path('runtime/bin'))
            cfg=json.loads((output/'.nl2pcb-view/config/10.0/eeschema.json').read_text())
            self.assertIs(cfg['appearance']['show_page_limits'],False)
            self.assertEqual(cfg['appearance']['default_font'],'KiCad Font')
            launcher=(output/'open-schematic-no-page-boundary.cmd').read_text()
            self.assertIn('setlocal',launcher)
            self.assertIn('KICAD_CONFIG_HOME=%~dp0.nl2pcb-view',launcher)
            self.assertIn('project.kicad_sch',launcher)
        self.assertEqual(os.environ,env)


if __name__=='__main__':
    unittest.main(verbosity=2)
