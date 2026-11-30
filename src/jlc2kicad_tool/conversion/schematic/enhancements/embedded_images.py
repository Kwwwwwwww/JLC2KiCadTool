"""Verified axis-aligned PNG subset. No network fetches or guessed transforms."""
import base64
import hashlib
import struct
import zlib
from functools import lru_cache
from .layout import S, nodes, one, value, uid, number, UNIT, FrameError, read

def png_payload(data):
    if not data.startswith(b'\x89PNG\r\n\x1a\n'):raise FrameError('Not PNG')
    pos=8;chunks=[];size=None;ended=False
    while pos<len(data):
        if pos+12>len(data):raise FrameError('Truncated PNG')
        length=struct.unpack('>I',data[pos:pos+4])[0];end=pos+length+12
        if end>len(data):raise FrameError('Truncated PNG chunk')
        kind=data[pos+4:pos+8];body=data[pos+8:end-4]
        if zlib.crc32(kind+body)&0xffffffff != struct.unpack('>I',data[end-4:end])[0]:raise FrameError('PNG CRC mismatch')
        if size is None:
            if kind!=b'IHDR' or length!=13:raise FrameError('Missing PNG header')
            size=struct.unpack('>II',body[:8])
            if min(size)<=0 or size[0]*size[1]>100_000_000:raise FrameError('PNG dimensions exceed supported range')
        if kind==b'acTL':raise FrameError('Animated PNG unsupported')
        # Remove resolution metadata only; pixel encoding remains byte-identical.
        if kind not in (b'pHYs',b'eXIf'):chunks.append(data[pos:end])
        pos=end
        if kind==b'IEND':ended=True;break
    if not ended or pos!=len(data):raise FrameError('Missing end or trailing PNG data')
    return b'\x89PNG\r\n\x1a\n'+b''.join(chunks),size

def image_node(page,row,blobs,shift):
    d=row.data
    if d.get('rotation')!=0 or d.get('isMirror') is not False:raise FrameError('Image transform outside verified subset')
    ref=d.get('content','')
    if not isinstance(ref,str) or not ref.startswith('blob:'):raise FrameError('Image requires embedded BLOB reference')
    blob=blobs.get(ref[5:])
    if blob is None:raise FrameError('Missing image BLOB')
    content=blob.get('content','')
    if not content.startswith('data:image/png;base64,'):raise FrameError('Only PNG source images currently verified')
    raw=base64.b64decode(content.split(',',1)[1],validate=True);data,(px,py)=png_payload(raw)
    pixels=pixel_digest(data)  # Reject unsupported encoding before mutating the target.
    width,height=[number(d[k])*UNIT for k in ('width','height')]
    if min(width,height)<=0:raise FrameError('Nonpositive image display size')
    if abs(width*py/px-height)>.001:raise FrameError('Nonuniform image scaling requires separate target mapping')
    at=[round(number(d[k])*UNIT+shift[i]+[width,height][i]/2,6) for i,k in enumerate(('startX','startY'))]
    scale=width/(px*25.4/300)
    ident=uid(page.uuid,row.identifier,'image')
    node=[S('image'),[S('at'),*at],[S('scale'),scale],[S('uuid'),ident],[S('data'),S(base64.b64encode(data).decode('ascii'))]]
    return node,{'record':row.identifier,'uuid':ident,'source_sha256':hashlib.sha256(raw).hexdigest(),
                 'embedded_sha256':hashlib.sha256(data).hexdigest(),'pixel_sha256':pixels[2],
                 'pixels':[px,py], 'size_mm':[width,height],'at_mm':at}

@lru_cache(maxsize=16)
def pixel_digest(data):
    data,(width,height)=png_payload(data)
    pos=8;compressed=[]
    while pos<len(data):
        size=struct.unpack('>I',data[pos:pos+4])[0];kind=data[pos+4:pos+8];body=data[pos+8:pos+8+size];pos+=size+12
        if kind==b'IHDR':
            if body[8]!=8 or body[9] not in (2,6) or body[12]!=0:raise FrameError('Pixel verification requires noninterlaced 8-bit RGB/RGBA PNG')
            channels=3 if body[9]==2 else 4
        if kind==b'IDAT':compressed.append(body)
    length=(width*channels+1)*height
    if length>100_000_000:raise FrameError('Decoded image exceeds verification limit')
    decoder=zlib.decompressobj()
    try:raw=decoder.decompress(b''.join(compressed),length+1)
    except zlib.error as exc:raise FrameError('Invalid PNG compressed pixels') from exc
    if len(raw)!=length or not decoder.eof:raise FrameError('Invalid PNG pixel payload')
    previous=bytearray(width*channels);digest=hashlib.sha256();stride=len(previous);pos=0
    for y in range(height):
        filt=raw[pos];row=bytearray(raw[pos+1:pos+1+stride]);pos+=stride+1
        if filt not in range(5):raise FrameError('Unknown PNG row filter')
        for i in range(stride):
            a=row[i-channels] if i>=channels else 0;b=previous[i];c=previous[i-channels] if i>=channels else 0
            if filt==1:v=a
            elif filt==2:v=b
            elif filt==3:v=(a+b)//2
            elif filt==4:
                p=a+b-c;pa,pb,pc=abs(p-a),abs(p-b),abs(p-c);v=a if pa<=pb and pa<=pc else b if pb<=pc else c
            else:v=0
            row[i]=(row[i]+v)&255
        if channels==4:digest.update(row)
        else:
            rgba=bytearray(width*4)
            for x in range(width):rgba[x*4:x*4+4]=row[x*3:x*3+3]+b'\xff'
            digest.update(rgba)
        previous=row
    return width,height,digest.hexdigest()

def image_signature(folder):
    result={}
    for file in folder.glob('*.kicad_sch'):
        records=[]
        for node in nodes(read(file),'image'):
            encoded=''.join(str(x) for x in one(node,'data')[1:])
            data=base64.b64decode(encoded,validate=True)
            records.append((value(node,'uuid'),tuple(one(node,'at')[1:]),round(float(value(node,'scale')),8),pixel_digest(data)))
        result[file.name]=sorted(records)
    return result

def verify_rendered_images(document,measurement):
    expected=[]
    for n in nodes(document,'image'):
        data=base64.b64decode(''.join(str(x) for x in one(n,'data')[1:]),validate=True)
        px,py,digest=pixel_digest(data);scale=float(value(n,'scale'));x,y=one(n,'at')[1:3]
        w,h=px*25.4/300*scale,py*25.4/300*scale
        expected.append({'bbox_mm':[x-w/2,y-h/2,x+w/2,y+h/2],'pixels':[px,py],'pixel_sha256':digest})
    actual=list(measurement.get('images',[]))
    for item in expected:
        matches=[r for r in actual if r['pixels']==item['pixels'] and r['pixel_sha256']==item['pixel_sha256']
                 and all(abs(a-b)<=.0002 for a,b in zip(r['bbox_mm'],item['bbox_mm']))]
        if not matches:return False
        actual.remove(matches[0])
    return not actual

def restore_images(document,page,docs,shift):
    blobs={}
    for doc in docs.values():
        if doc.kind=='BLOB':
            for row in doc.records:
                if row.identifier in blobs:raise FrameError('Duplicate BLOB identifier')
                blobs[row.identifier]=row.data
    restored=[];diagnostics=[]
    for row in page.records:
        if row.kind!='OBJ':continue
        try:
            node,detail=image_node(page,row,blobs,shift)
            matches=[n for n in nodes(document,'image') if value(n,'uuid')==detail['uuid']]
            if len(matches)>1:raise FrameError('Duplicate target image')
            if matches:matches[0][:]=node
            else:document.append(node)
            restored.append(detail)
        except (ValueError,KeyError,TypeError) as exc:
            diagnostics.append({'record':row.identifier,'kind':'OBJ','reason':str(exc),'raw':row.data})
    return {'restored':restored,'diagnostics':diagnostics}
