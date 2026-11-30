"""Open CASCADE assembly reader/exporter. Preserves exact BREP and face colors."""
from pathlib import Path
import re
from threading import Lock
from . import bootstrap
from .core import Unsupported
from OCP.STEPCAFControl import STEPCAFControl_Reader, STEPCAFControl_Writer
from OCP.TDocStd import TDocStd_Document
from OCP.TCollection import TCollection_ExtendedString
from OCP.XCAFDoc import XCAFDoc_DocumentTool
from OCP.TDF import TDF_LabelSequence, TDF_Label
from OCP.TDataStd import TDataStd_Name
from OCP.Message import Message, Message_PrinterOStream, Message_Warning
from OCP.Bnd import Bnd_Box
from OCP.BRepBndLib import BRepBndLib
from OCP.IFSelect import IFSelect_RetDone
from OCP.TopExp import TopExp_Explorer
from OCP.TopAbs import TopAbs_SOLID
from OCP.GProp import GProp_GProps
from OCP.BRepGProp import BRepGProp
from OCP.TDF import TDF_Tool
from OCP.TCollection import TCollection_AsciiString
from OCP.XCAFDoc import XCAFDoc_ColorGen, XCAFDoc_ColorSurf, XCAFDoc_ColorCurv


# OCCT writes transfer progress to its process-wide messenger. Restore the
# caller's thresholds after each export, including when the writer fails.
_console_lock = Lock()


def name(label):
    attr=TDataStd_Name()
    return attr.Get().ToExtString() if label.FindAttribute(TDataStd_Name.GetID_s(),attr) else ''


def bbox(shape):
    b=Bnd_Box();BRepBndLib.AddOptimal_s(shape,b,False,False)
    return list(b.Get()) if not b.IsVoid() else None


def shape_stats(shape):
    e=TopExp_Explorer(shape,TopAbs_SOLID);count=0
    while e.More():count+=1;e.Next()
    props=GProp_GProps();BRepGProp.VolumeProperties_s(shape,props)
    return {'solids':count,'volume_mm3':props.Mass(),'bbox_mm':bbox(shape)}


def check_units(text):
    # Bounded exporter profile: reject mixed/conversion-based/unknown length units.
    units=re.findall(r'#\d+\s*=\s*\((?:(?!;).)*LENGTH_UNIT\(\)(?:(?!;).)*\);',text,re.S)
    if not units or any('SI_UNIT(.MILLI.,.METRE.)' not in re.sub(r'\s+','',u) or 'CONVERSION_BASED_UNIT' in u for u in units):
        raise Unsupported('STEP length units must all be explicitly millimetres')
    if 'EXTERNAL_SOURCE' in text or 'EXTERNALLY_DEFINED' in text:
        raise Unsupported('external STEP references unsupported')


def read_document(path):
    doc=TDocStd_Document(TCollection_ExtendedString('BinXCAF'))
    reader=STEPCAFControl_Reader()
    if reader.ReadFile(str(path))!=IFSelect_RetDone or not reader.Transfer(doc):
        raise Unsupported('Open CASCADE could not read STEP')
    st=XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())
    roots=TDF_LabelSequence();st.GetFreeShapes(roots)
    return doc,st,roots


class Assembly:
    def __init__(self,path):
        text=Path(path).read_text(encoding='utf-8-sig')
        check_units(text)
        self.doc,self.st,roots=read_document(path)
        if roots.Length()!=1:raise Unsupported('expected one STEP assembly root')
        root=roots.Value(1)
        if not name(root).startswith('EasyEDA PCB Model~'):
            raise Unsupported('unverified STEP exporter profile')
        if not self.st.GetLocation_s(root).IsIdentity():
            raise Unsupported('transformed assembly root unsupported')
        self.items=[];self.layers=[];self.board=None
        seq=TDF_LabelSequence();self.st.GetComponents_s(root,seq)
        for i in range(1,seq.Length()+1):
            label=seq.Value(i);part=TDF_Label()
            if not self.st.GetReferredShape_s(label,part):
                raise Unsupported('assembly child is not a reference')
            loc=self.st.GetLocation_s(label).Transformation()
            row={'instance_name':name(label),'product_name':name(part),
                 'matrix':[[loc.Value(i,j) for j in range(1,5)] for i in range(1,4)],
                 'label':label,'part':part}
            if name(part).startswith('Board~'):
                if self.board is not None:raise Unsupported('multiple board bodies')
                self.board=row;row['bbox_mm']=bbox(self.st.GetShape_s(label))
            elif name(label).startswith('=>'):
                if shape_stats(self.st.GetShape_s(label))['solids']:
                    raise Unsupported('nonempty non-component assembly layer unsupported')
                self.layers.append({k:v for k,v in row.items() if k not in ('label','part')})
            else:
                self.items.append(row)
        if self.board is None or self.board['bbox_mm'] is None:
            raise Unsupported('missing board surface datum')
        self.board_top=self.board['bbox_mm'][5]
        self._cache={}

    def local_shape(self,item):
        return self.st.GetShape_s(item['part'])

    def world_bbox(self,item):
        return bbox(self.st.GetShape_s(item['label']))

    def signature(self,item):
        """Only share the same definition through an unstyled identity wrapper."""
        children=TDF_LabelSequence();self.st.GetComponents_s(item['part'],children)
        part=item['part']
        if children.Length()==1:
            child=children.Value(1)
            colors=XCAFDoc_DocumentTool.ColorTool_s(self.doc.Main())
            styled=any(colors.IsSet(label,kind) for label in (item['label'],item['part'],child)
                       for kind in (XCAFDoc_ColorGen,XCAFDoc_ColorSurf,XCAFDoc_ColorCurv))
            if not styled and self.st.GetLocation_s(child).IsIdentity():
                referred=TDF_Label()
                if self.st.GetReferredShape_s(child,referred):part=referred
        entry=TCollection_AsciiString();TDF_Tool.Entry_s(part,entry)
        return entry.ToCString()

    def export(self,item,path):
        writer=STEPCAFControl_Writer()
        writer.SetColorMode(True);writer.SetNameMode(True)
        with _console_lock:
            printers = [(p, p.GetTraceLevel()) for p in Message.DefaultMessenger_s().Printers()
                        if isinstance(p, Message_PrinterOStream) and p.GetTraceLevel().value < Message_Warning.value]
            try:
                for printer, _ in printers:
                    printer.SetTraceLevel(Message_Warning)
                if not writer.Transfer(item['part']) or writer.Write(str(path)) != IFSelect_RetDone:
                    raise Unsupported('STEP model export failed')
            finally:
                for printer, previous in printers:
                    printer.SetTraceLevel(previous)

    def stats(self,item):
        return shape_stats(self.local_shape(item))


def inspect_export(path):
    doc,st,roots=read_document(path)
    if roots.Length()!=1:raise Unsupported('exported model has multiple roots')
    return shape_stats(st.GetShape_s(roots.Value(1)))
