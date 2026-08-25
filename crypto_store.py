#!/usr/bin/env python3
"""SearchBook — encryption-at-rest layer (AES-256-GCM, key จาก .env).

ทุกไฟล์ "เนื้อหา" ของโปรเจค (text/*.txt, chunks/*.json, sources.json,
notes.json, chat.json, digest-*.md) ถูกเข้ารหัสก่อนลง disk:

    MAGIC(7B) | salt(16B) | nonce(12B) | tag(16B) | ciphertext

- key = 32 bytes จาก .env:  SEARCHBOOK_KEY=<hex 64 ตัว>
  (หรือ SEARCHBOOK_MASTER_KEY=<hex 64 ตัว>)
  หรือ SEARCHBOOK_PASSPHRASE=<ข้อความ> (PBKDF2-SHA256 200k)
- อ่านไฟล์: auto-detect — ไฟล์เก่าแบบ plaintext อ่านได้เหมือนเดิม (backward
  compatible); ไฟล์ที่ migr แล้วอ่านผ่าน decrypt
- migration: migrate_project()/migrate_all() แปลง plaintext → encrypted
  เรียกตอน server boot (idempotent — ไฟล์ที่เข้ารหัสอยู่แล้วข้าม)
- ถ้าไม่มี key (env ว่าง) → ทุกฟังก์ชัน degrade เป็น plaintext เดิม
  (app ยังทำงานตามปกติ, แค่ไม่มีการเข้ารหัส)

Local-only: key ไม่เคยออกจากเครื่อง, ไม่ส่งเข้า LM Studio.
"""
import os
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.primitives import hashes

MAGIC = b"SBENC1\x00"
PBKDF2_ITERS = 200_000
_SALT_LEN = 16
_NONCE_LEN = 12
_TAG_LEN = 16
_FIXED_PP_SALT = b"searchbook-passphrase-salt-v1"

# ไฟล์/โฟลเดอร์ในโปรเจคที่ต้องเข้ารหัส (เนื้อหา user)
MIGRATE_SUBDIRS = {"text", "chunks", "embeds"}
MIGRATE_FILES = ("sources.json", "notes.json", "chat.json")


def derive_key(passphrase: str, salt: bytes) -> bytes:
    """PBKDF2-HMAC-SHA256 → 32-byte key"""
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(), length=32, salt=salt, iterations=PBKDF2_ITERS
    )
    return kdf.derive(passphrase.encode("utf-8"))


def key_from_env(env: dict):
    """ดึง key จาก dict แบบ .env — คืน bytes(32) หรือ None
    รองรับ: SEARCHBOOK_KEY / SEARCHBOOK_MASTER_KEY (hex 64 ตัว)
    หรือ SEARCHBOOK_PASSPHRASE (PBKDF2 → 32 bytes)."""
    hexkey = (env.get("SEARCHBOOK_KEY") or env.get("SEARCHBOOK_MASTER_KEY") or "").strip()
    if hexkey:
        try:
            k = bytes.fromhex(hexkey)
            if len(k) == 32:
                return k
        except ValueError:
            pass
    pp = (env.get("SEARCHBOOK_PASSPHRASE") or "").strip()
    if pp:
        return derive_key(pp, _FIXED_PP_SALT)
    return None


def is_encrypted(blob: bytes) -> bool:
    return blob[: len(MAGIC)] == MAGIC and len(blob) >= len(MAGIC) + _SALT_LEN + _NONCE_LEN + _TAG_LEN


def encrypt_bytes(plaintext: bytes, key: bytes) -> bytes:
    salt = os.urandom(_SALT_LEN)  # per-file salt (ข้อมูลสาธารณะใน header)
    nonce = os.urandom(_NONCE_LEN)
    ct = AESGCM(key).encrypt(nonce, plaintext, None)  # tag ต่อท้าย ct
    return MAGIC + salt + nonce + ct


def decrypt_bytes(blob: bytes, key: bytes) -> bytes:
    if not is_encrypted(blob):
        raise ValueError("not an encrypted blob")
    off = len(MAGIC)
    _salt = blob[off : off + _SALT_LEN]  # salt = header info (nonce สุ่มใหม่ทุกไฟล์แล้ว)
    off += _SALT_LEN
    nonce = blob[off : off + _NONCE_LEN]
    off += _NONCE_LEN
    ct = blob[off:]
    return AESGCM(key).decrypt(nonce, ct, None)


def encrypt_text(plaintext: str, key: bytes) -> bytes:
    return encrypt_bytes(plaintext.encode("utf-8"), key)


def decrypt_text(blob: bytes, key: bytes) -> str:
    return decrypt_bytes(blob, key).decode("utf-8")


# ---------------- path-level helpers (auto-detect, atomic) ----------------


def _atomic_write_bytes(path: Path, data: bytes):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def read_text_auto(path, key=None):
    """อ่านไฟล์ → str | None (ไม่พบ = None). key=None → plain read เสมอ."""
    p = Path(path)
    if not p.exists():
        return None
    blob = p.read_bytes()
    if key is not None and is_encrypted(blob):
        try:
            return decrypt_text(blob, key)
        except Exception:
            return None
    try:
        return blob.decode("utf-8")
    except UnicodeDecodeError:
        return None


def write_text_secure(path, text, key=None):
    """เขียน str ลงไฟล์ — เข้ารหัสถ้ามี key, atomic."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    if key is not None:
        _atomic_write_bytes(p, encrypt_text(text, key))
    else:
        _atomic_write_bytes(p, text.encode("utf-8"))


def read_json_auto(path, key=None):
    """อ่าน JSON (plain หรือ encrypted) → object | None"""
    raw = read_text_auto(path, key)
    if raw is None:
        return None
    import json

    try:
        return json.loads(raw)
    except Exception:
        return None


def write_json_secure(path, obj, key=None, indent=2):
    import json

    write_text_secure(
        path, json.dumps(obj, ensure_ascii=False, indent=indent) if indent else json.dumps(obj, ensure_ascii=False), key
    )


# ---------------- compat API (server.py ใช้ชื่อชุดนี้) ----------------
# module-level key — server.py ตั้งค่าผ่าน set_key() ตอน boot;
# ถ้าไม่มี key ทุกตัว degrade เป็น plaintext เดิม
_default_key = None


def set_key(key):
    global _default_key
    _default_key = key


def get_key():
    return _default_key


def read_text_file(path):
    """อ่านไฟล์ → str (auto-detect plain/encrypted) — raise ถ้าไม่พบ (เหมือน read_text เดิม)"""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(path)
    raw = read_text_auto(p, _default_key)
    if raw is None:
        raise ValueError(f"undecryptable or non-utf8 content: {path}")
    return raw


def write_text_file(path, text):
    """เขียน str (encrypt ถ้ามี key, atomic)"""
    write_text_secure(Path(path), text, _default_key)


def encrypt_content(plaintext: bytes) -> bytes:
    """encrypt bytes — ถ้าไม่มี key คืน plaintext เดิม (degrade)"""
    if _default_key is None:
        return plaintext
    return encrypt_bytes(plaintext, _default_key)


def decrypt_content(blob: bytes) -> bytes:
    """decrypt bytes — ถ้า plaintext (ไม่มี magic) คืนค่าเดิม"""
    if _default_key is None:
        return blob
    if not is_encrypted(blob):
        return blob
    return decrypt_bytes(blob, _default_key)


# ---------------- migration (plaintext → encrypted) ----------------


def _iter_migrate_files(root: Path):
    root = Path(root)
    for name in MIGRATE_FILES:
        f = root / name
        if f.exists():
            yield f
    for sub in MIGRATE_SUBDIRS:
        d = root / sub
        if d.is_dir():
            for f in sorted(d.iterdir()):
                if f.is_file() and not f.name.endswith(".tmp"):
                    yield f
    # digest-*.md (สรุป user content จาก chat)
    for f in sorted(root.glob("digest-*.md")):
        if f.is_file():
            yield f


def migrate_project(root, key) -> int:
    """แปลงไฟล์ plaintext ของโปรเจคหนึ่ง → encrypted. คืนจำนวนไฟล์ที่แปลง."""
    root = Path(root)
    n = 0
    for f in _iter_migrate_files(root):
        try:
            blob = f.read_bytes()
        except Exception:
            continue
        if key is not None and not is_encrypted(blob):
            try:
                _atomic_write_bytes(f, encrypt_bytes(blob, key))
                n += 1
            except Exception:
                pass
    return n


def migrate_all(projects_dir, key) -> int:
    """migrate ทุกโปรเจค (idempotent). คืนจำนวนไฟล์รวม."""
    pd = Path(projects_dir)
    total = 0
    if not pd.is_dir():
        return 0
    for sub in sorted(pd.iterdir()):
        if sub.is_dir() and not sub.name.startswith("."):
            total += migrate_project(sub, key)
    return total


def encryption_status(env: dict) -> dict:
    """สำหรับ /api/encryption — สถานะ key (ไม่เปิดเผยค่า key)."""
    key = key_from_env(env)
    direct = bool((env.get("SEARCHBOOK_KEY") or env.get("SEARCHBOOK_MASTER_KEY") or "").strip())
    out = {
        "enabled": key is not None,
        "ciphersuite": "AES-256-GCM",
        "kdf": "direct-key" if direct else ("PBKDF2-HMAC-SHA256" if key else "none"),
        "iterations": PBKDF2_ITERS,
    }
    return out
