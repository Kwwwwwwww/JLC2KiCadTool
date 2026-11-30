import unittest
from types import SimpleNamespace as Obj
from test_layout import fixture,record
from jlc2kicad_tool.conversion.schematic.enhancements.layout import S,uid,one,nodes,repair_text
from jlc2kicad_tool.conversion.schematic.enhancements.source_fidelity import associate,AssociationError,verdicts,exit_code

class AssociationTests(unittest.TestCase):
    def setUp(self):
        self.page,self.docs,self.doc,*_=fixture()
        self.page.records[0].data['schematic']='sch'
        self.sch=Obj(kind='SCH',uuid='sch')
        self.snapshot=Obj(documents=[self.sch,self.page])
        self.documents={'project.kicad_sch':[S('kicad_sch'),[S('uuid'),uid('sch','root')]],'sheet_01.kicad_sch':self.doc}
    def test_valid_association(self):
        sch,m=associate(self.snapshot,self.documents)
        self.assertEqual(sch.uuid,'sch');self.assertEqual(m['sheet_01.kicad_sch'].uuid,'page')
    def test_wrong_page_uuid_rejected(self):
        one(self.doc,'uuid')[1]='wrong'
        with self.assertRaises(AssociationError):associate(self.snapshot,self.documents)
    def test_empty_page_set_rejected(self):
        del self.documents['sheet_01.kicad_sch']
        with self.assertRaises(AssociationError):associate(self.snapshot,self.documents)
    def test_duplicate_target_rejected(self):
        self.documents['sheet_02.kicad_sch']=self.doc
        with self.assertRaises(AssociationError):associate(self.snapshot,self.documents)
    def test_manifest_scope_rejected(self):
        with self.assertRaises(AssociationError):associate(self.snapshot,self.documents,{'schematic_id':'other'})
    def test_other_source_design_is_not_required(self):
        self.snapshot.documents.append(Obj(kind='SCH',uuid='other'))
        self.assertEqual(len(associate(self.snapshot,self.documents)[1]),1)
    def test_native_success_cannot_prove_source_completeness(self):
        r=verdicts({'source_association_valid':True})
        self.assertFalse(r['merge_eligible']);self.assertEqual(r['source_objects_complete'],'not_verified')
    def test_exit_codes(self):
        self.assertEqual(exit_code([{'status':'partial','passed':False}]),2)
        self.assertEqual(exit_code([{'status':'failed','passed':False}]),1)
        self.assertEqual(exit_code([{'status':'passed','passed':True}]),0)

class NativeFontTests(unittest.TestCase):
    def test_false_clears_native_and_compact_booleans(self):
        p,docs,d,t,*_=fixture();target=nodes(d,'text')[0];font=one(one(target,'effects'),'font')
        font.extend([[S('bold'),S('yes')],S('bold'),[S('italic'),S('yes')]])
        t.data.update(fontWeight=False,italic=False);repair_text(target,t,[10,30])
        self.assertFalse(nodes(font,'bold'));self.assertNotIn(S('bold'),font);self.assertFalse(nodes(font,'italic'))
    def test_unspecified_style_retained(self):
        p,docs,d,t,*_=fixture();target=nodes(d,'text')[0];font=one(one(target,'effects'),'font');font.append([S('bold'),S('yes')])
        t.data['fontWeight']=None;repair_text(target,t,[10,30]);self.assertTrue(nodes(font,'bold'))

if __name__=='__main__':unittest.main()
