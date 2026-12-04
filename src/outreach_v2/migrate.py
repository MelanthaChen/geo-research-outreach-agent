"""Compact serialization helpers for saved evidence and workflow snapshots."""
import base64, hashlib, json, zlib

def dump(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)

def sha(value):
    return hashlib.sha256(value.encode()).hexdigest()

def parse(value, default=None):
    if not value: return {} if default is None else default
    if isinstance(value, (dict, list)): return value
    try: return json.loads(value)
    except (ValueError, TypeError): return {} if default is None else default

def unpack(raw):
    return zlib.decompress(base64.b64decode(raw[5:])).decode() if raw.startswith("zlib:") else raw
