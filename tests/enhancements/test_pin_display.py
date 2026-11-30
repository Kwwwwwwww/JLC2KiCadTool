import unittest
from types import SimpleNamespace as O
from copy import deepcopy
from jlc2kicad_tool.conversion.schematic.enhancements.pin_display import *

class PinDisplayTests(unittest.TestCase):
    def setUp(self):
        self.pin=[S('pin'),S('passive'),S('line'),[S('name'),'DATA',[S('effects'),[S('font'),[S('size'),.0254,.0254]]]]]
        self.lib=[S('symbol'),'part',[S('symbol'),'part_1_1',self.pin]]
        self.attr=O(data={'valueVisible':False,'fontSize':10})
    def test_real_hide_and_source_font_size(self):
        r=apply_pin_group(self.lib,[(self.pin,self.attr)],'name')
        self.assertEqual(value(one(self.lib,'pin_names'),'hide'),S('yes'))
        self.assertEqual(one(one(one(self.pin,'name'),'effects'),'font')[1],[S('size'),1.524,1.524])
        self.assertFalse(r['visible'])
    def test_show_clears_existing_hide(self):
        self.lib.append([S('pin_names'),[S('hide'),S('yes')]])
        self.attr.data['valueVisible']=True;apply_pin_group(self.lib,[(self.pin,self.attr)],'name')
        self.assertFalse(nodes(one(self.lib,'pin_names'),'hide'))
    def test_mixed_visibility_is_rejected_without_mutation(self):
        before=deepcopy(self.lib)
        with self.assertRaises(FrameError):apply_pin_group(self.lib,[(self.pin,self.attr),(deepcopy(self.pin),O(data={'valueVisible':True,'fontSize':10}))],'name')
        self.assertEqual(before,self.lib)
    def test_missing_size_is_not_guessed(self):
        self.attr.data['fontSize']=None
        r=apply_pin_group(self.lib,[(self.pin,self.attr)],'name')
        self.assertFalse(r['source_font_sizes_verified'])
        self.assertEqual(r['unspecified_sizes_retained'],1)
        self.assertEqual(value(one(self.lib,'pin_names'),'hide'),S('yes'))
    def test_null_visibility_is_not_false(self):
        self.attr.data['valueVisible']=None
        with self.assertRaises(FrameError):apply_pin_group(self.lib,[(self.pin,self.attr)],'name')

if __name__=='__main__':unittest.main()
