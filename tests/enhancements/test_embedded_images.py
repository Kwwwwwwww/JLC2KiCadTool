import base64,struct,zlib,unittest
import hashlib,tempfile
from pathlib import Path
from types import SimpleNamespace as Obj
from jlc2kicad_tool.conversion.schematic.enhancements.embedded_images import *

def png():
    def chunk(k,b):return struct.pack('>I',len(b))+k+b+struct.pack('>I',zlib.crc32(k+b)&0xffffffff)
    return b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',2,1,8,6,0,0,0))+chunk(b'IDAT',zlib.compress(b'\0'+b'\xff\0\0\xff'*2))+chunk(b'IEND',b'')

class ImageTests(unittest.TestCase):
    def setUp(self):
        self.row=Obj(identifier='image',data=dict(rotation=0,isMirror=False,content='blob:blob',startX=10,startY=-20,width=20,height=10))
        self.blobs={'blob':{'content':'data:image/png;base64,'+base64.b64encode(png()).decode()}}
    def test_center_size_and_payload(self):
        n,r=image_node(Obj(uuid='page'),self.row,self.blobs,[5,7])
        self.assertEqual(r['pixels'],[2,1]);self.assertEqual(r['at_mm'],[10.08,3.19]);self.assertEqual(r['source_sha256'],r['embedded_sha256'])
    def test_missing_blob(self):
        with self.assertRaises(FrameError):image_node(Obj(uuid='p'),self.row,{},[0,0])
    def test_crc_failure(self):
        data=bytearray(png());data[-5]^=1
        with self.assertRaises(FrameError):png_payload(bytes(data))
    def test_no_guessed_rotation(self):
        self.row.data['rotation']=90
        with self.assertRaises(FrameError):image_node(Obj(uuid='p'),self.row,self.blobs,[0,0])
    def test_nonuniform_scale_rejected(self):
        self.row.data['height']=20
        with self.assertRaises(FrameError):image_node(Obj(uuid='p'),self.row,self.blobs,[0,0])
    def test_pixel_digest(self):
        self.assertEqual(pixel_digest(png()),(2,1,hashlib.sha256(b'\xff\0\0\xff'*2).hexdigest()))
    def test_corrupt_compressed_pixels_are_object_diagnostic(self):
        data=png();start=data.index(b'IDAT');length=struct.unpack('>I',data[start-4:start])[0]
        body=b'not-zlib';chunk=struct.pack('>I',len(body))+b'IDAT'+body+struct.pack('>I',zlib.crc32(b'IDAT'+body)&0xffffffff)
        damaged=data[:start-4]+chunk+data[start+length+8:]
        self.row.kind='OBJ'
        blob=Obj(kind='BLOB',records=[Obj(identifier='blob',data={'content':'data:image/png;base64,'+base64.b64encode(damaged).decode()})])
        page=Obj(uuid='page',records=[self.row]);doc=[S('kicad_sch')]
        result=restore_images(doc,page,{'blob':blob},[0,0])
        self.assertFalse(result['restored']);self.assertEqual(len(result['diagnostics']),1)
        self.assertEqual(doc,[S('kicad_sch')])
    def test_image_omission_and_displacement_are_detected(self):
        n,r=image_node(Obj(uuid='page'),self.row,self.blobs,[5,7]);doc=[S('kicad_sch'),n]
        x,y=r['at_mm'];w,h=r['size_mm']
        image={'bbox_mm':[x-w/2,y-h/2,x+w/2,y+h/2],'pixels':r['pixels'],'pixel_sha256':r['pixel_sha256']}
        self.assertTrue(verify_rendered_images(doc,{'images':[image]}))
        self.assertFalse(verify_rendered_images(doc,{'images':[]}))
        image['bbox_mm'][0]+=1
        self.assertFalse(verify_rendered_images(doc,{'images':[image]}))
    def test_native_svg_embedded_image_extent(self):
        from jlc2kicad_tool.conversion.schematic.enhancements.native_svg_bounds import painted_bounds
        data=base64.b64encode(png()).decode().rstrip('=')
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'image.svg'
            p.write_text('<svg viewBox="0 0 100 80"><image x="10" y="20" width="30" height="15" href="data:image/png;base64,'+data[:20]+' '+data[20:]+'"/></svg>')
            r=painted_bounds(p);self.assertEqual(r['paint_bbox_mm'],[10,20,40,35]);self.assertEqual(r['painted_shapes'],{'image':1})
    def test_external_image_is_rejected(self):
        from jlc2kicad_tool.conversion.schematic.enhancements.native_svg_bounds import painted_bounds,BoundsError
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'image.svg';p.write_text('<svg viewBox="0 0 100 80"><image width="10" height="10" href="https://example.com/a.png"/></svg>')
            with self.assertRaises(BoundsError):painted_bounds(p)

if __name__=='__main__':unittest.main()
