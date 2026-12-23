"""Strict JSON, pinned private files and receipt-bound units; never substitutes for canonical admission."""
import hashlib,json,re,os,stat
from pathlib import Path
HEX=re.compile(r"[0-9a-f]{64}\Z")
MAX_UNIT_BYTES=1024*1024
MAX_RECEIPT_BYTES=64*1024*1024
def canonical(value):
    return json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode("utf-8")
def sha(value):
    return hashlib.sha256(value if isinstance(value,bytes) else canonical(value)).hexdigest()
def need(ok,code):
    if not ok:raise ValueError(code)
def is_hash(v):
    return type(v)is str and HEX.fullmatch(v) is not None
def decode(raw):
    def pairs(items):
        d={}
        for k,v in items:
            need(k not in d,"duplicate_json_key");d[k]=v
        return d
    return json.loads(raw,object_pairs_hook=pairs,parse_constant=lambda v:(_ for _ in ()).throw(ValueError("nonfinite_json")))
def read_pinned(path,expected,limit=MAX_RECEIPT_BYTES):
    p=Path(os.path.abspath(path))
    need(is_hash(expected),"artifact_hash_required")
    need(not any(x.is_symlink() for x in (p,*p.parents)),"symlink_artifact")
    fd=os.open(p,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        before=os.fstat(fd)
        need(stat.S_ISREG(before.st_mode) and before.st_uid==os.geteuid() and not before.st_mode&0o077 and before.st_size<=limit,"private_artifact_bound")
        chunks=[];size=0
        while True:
            b=os.read(fd,min(65536,limit-size+1))
            if not b:break
            size+=len(b);need(size<=limit,"artifact_size_bound");chunks.append(b)
        after=os.fstat(fd)
        need((before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns,before.st_ctime_ns)==(after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns),"artifact_changed")
        raw=b"".join(chunks);need(sha(raw)==expected,"artifact_hash_mismatch");return raw
    finally:os.close(fd)
def detach(value,_active=None):
    """JSON-structural copy sharing no mutable container with the caller; canonical bytes are unchanged."""
    if not isinstance(value,(dict,list,tuple)):return value
    active=set() if _active is None else _active
    need(id(value) not in active,"circular_reference");active.add(id(value))
    try:
        if isinstance(value,dict):return {k:detach(v,active) for k,v in value.items()}
        items=[detach(v,active) for v in value]
        return items if isinstance(value,list) else tuple(items)
    finally:active.discard(id(value))
def unit(raw,subject,receipt_sha256,ordinal,attempt_kind="native"):
    need(is_hash(subject) and is_hash(receipt_sha256),"unit_source_binding")
    need(type(raw)is dict and set(raw)=={"kind","locator","text","data"},"unit_shape")
    need(type(raw["text"])is str and type(raw["locator"])is dict and type(raw["data"])is dict and type(raw["kind"])is str,"unit_payload_shape")
    need(type(ordinal)is int and ordinal>0,"unit_ordinal")
    raw=detach(raw);payload=canonical(raw);need(len(payload)<=MAX_UNIT_BYTES,"unit_size_bound")
    imp=sha(["receipt-bound-derivative-v1",subject,receipt_sha256,attempt_kind])
    art=sha(payload)
    return {"unit_id":sha([imp,ordinal,art]),"original_sha256":subject,"import_id":imp,"artifact_sha256":art,"text_sha256":sha(raw["text"].encode()),**raw,"ordinal":ordinal,"receipt_sha256":receipt_sha256,"attempt_kind":attempt_kind,"authority_basis":"receipt_bound_derivative_not_canonical"}
