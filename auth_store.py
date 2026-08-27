#!/usr/bin/env python3
"""SearchBook — password authentication (local-only, stdlib only).

เก็บใน data/auth.json (chmod 600):
  {
    "v": 1,
    "algo": "pbkdf2_sha256",
    "iterations": 210000,
    "salt": "<hex 16B>",
    "hash": "<hex 32B>",           # PBKDF2-HMAC-SHA256(password, salt, iter)
    "set_at": 1234567890,
    "api_token": "<hex 32B>" | null   # token สำหรับ cron / สคริปต์ภายนอก (ส่งเป็น header)
  }

- password เก็บเฉพาะ hash (PBKDF2, ไม่ plaintext) — ไม่ได้เก็บใน .env
  - session: server issues a 256-bit key per login as an httpOnly cookie; with SessionStore(persist_path) keys also survive server restarts (chmod-600 file, same trust model as api_token in auth.json)
  (token ตัวจริงเก็บใน dict ในหน่วยความจำ — ไม่ลง disk)
- ถ้า auth.json ยังไม่มี → ระบบ "ยังไม่ตั้ง password" (open) — UI จะให้ตั้งครั้งแรก
- api_token: ถ้าตั้งไว้, request ที่ส่ง X-SearchBook-Token ถูก bypass gate
  (ใช้กับ cron digest — อ่านจาก .env ได้เลย)
"""
import hashlib
import hmac
import json
import os
import secrets
import time

ALGO = "pbkdf2_sha256"
ITERATIONS = 210_000  # ~0.1-0.2s/ครั้งบนเครื่อง local — ช้าพอให้ brute-force ยาก
SALT_LEN = 16
HASH_LEN = 32
SESSION_TTL = 14 * 24 * 3600  # session cookie อยู่ 14 วัน (local-only app)


# ---------------- password hashing ----------------

def hash_password(password: str, salt: bytes, iterations: int = ITERATIONS) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)


def new_salt() -> bytes:
    return secrets.token_bytes(SALT_LEN)


def verify_password(password: str, salt_hex: str, stored_hash_hex: str, iterations: int) -> bool:
    """Constant-time compare — return True ถ้า password ถูก."""
    try:
        digest = hash_password(password, bytes.fromhex(salt_hex), iterations)
        return hmac.compare_digest(digest, bytes.fromhex(stored_hash_hex))
    except Exception:
        return False


# ---------------- auth file ----------------

def _write(path, doc: dict):
    p = path.parent
    p.mkdir(parents=True, exist_ok=True)
    tmp = p / (path.name + ".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except Exception:
        pass
    os.replace(tmp, path)


def load_auth(path) -> dict:
    """คืน {} ถ้ายังไม่มี auth file (= ยังไม่ตั้ง password)."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def is_set(auth: dict) -> bool:
    return bool(auth.get("hash") and auth.get("salt"))


def set_password(path, password: str) -> dict:
    """ตั้ง password ครั้งแรก (auth ยังไม่ตั้ง) → สร้าง auth file."""
    if is_set(load_auth(path)):
        raise ValueError("password ตั้งไว้แล้ว — ใช้ change_password")
    salt = new_salt()
    doc = {
        "v": 1,
        "algo": ALGO,
        "iterations": ITERATIONS,
        "salt": salt.hex(),
        "hash": hash_password(password, salt).hex(),
        "set_at": int(time.time()),
        "api_token": secrets.token_hex(32),  # token สำหรับ cron — server จะเขียนลง .env
    }
    _write(path, doc)
    return doc


def change_password(path, old_password: str, new_password: str) -> dict:
    """เปลี่ยน password — ต้องผ่าน old password ก่อน. คืน doc ใหม่."""
    doc = load_auth(path)
    if not is_set(doc):
        raise ValueError("ยังไม่มี password เดิม")
    if not verify_password(old_password, doc["salt"], doc["hash"], doc["iterations"]):
        raise ValueError("password เดิมไม่ถูกต้อง")
    salt = new_salt()
    doc["salt"] = salt.hex()
    doc["hash"] = hash_password(new_password, salt).hex()
    doc["changed_at"] = int(time.time())
    doc["api_token"] = secrets.token_hex(32)  # reset token ใหม่ทุกครั้ง (session เดิมก็ตาย)
    _write(path, doc)
    return doc


def new_api_token(path) -> str:
    """(Re)issue API token สำหรับ cron/สคริปต์ — คืน token hex."""
    doc = load_auth(path)
    if not is_set(doc):
        raise ValueError("ยังไม่มี password — ตั้งก่อน")
    token = secrets.token_hex(32)
    doc["api_token"] = token
    _write(path, doc)
    return token


def api_token_ok(path, token: str) -> bool:
    """เช็ค header token (cron) — constant time."""
    if not token:
        return False
    doc = load_auth(path)
    stored = doc.get("api_token")
    if not stored:
        return False
    return hmac.compare_digest(str(token), str(stored))


# ---------------- session keys (in-memory, server side) ----------------

class SessionStore:
    """session key -> expiry (epoch).

    In-memory by default. Pass `persist_path` (a Path or a zero-arg callable
    returning a Path) to also survive restarts: the key->expiry map is kept in
    a chmod-600 JSON file and reloaded on the next start. The file stores only
    opaque 256-bit session keys + expiry — no password material. If the path
    resolves to something unwritable, persistence is best-effort and the
    in-memory behaviour still holds.
    """

    def __init__(self, persist_path=None):
        self._path = persist_path  # None | Path | callable->Path
        self._sessions = {}
        if persist_path is not None:
            self._load()

    # ---------- persistence helpers ----------

    def _resolve(self):
        if self._path is None:
            return None
        return self._path() if callable(self._path) else self._path

    def _load(self):
        p = self._resolve()
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return
        now = time.time()
        if isinstance(doc, dict):
            for k, exp in doc.items():
                if isinstance(exp, (int, float)) and exp > now:
                    self._sessions[str(k)] = exp

    def _save(self):
        p = self._resolve()
        if p is None:
            return
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.parent / (p.name + ".tmp")
            tmp.write_text(json.dumps(self._sessions), encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except Exception:
                pass
            os.replace(tmp, p)
        except Exception:
            pass  # best-effort: in-memory sessions still work

    # ---------- API (surface unchanged) ----------

    def issue(self) -> str:
        self._prune()
        key = secrets.token_hex(32)
        self._sessions[key] = time.time() + SESSION_TTL
        self._save()
        return key

    def valid(self, key) -> bool:
        if not key:
            return False
        exp = self._sessions.get(key)
        if exp is None:
            return False
        if exp < time.time():
            self._sessions.pop(key, None)
            self._save()
            return False
        return True

    def revoke(self, key):
        if self._sessions.pop(key, None) is not None:
            self._save()

    def revoke_all(self):
        if self._sessions:
            self._sessions.clear()
            self._save()

    def _prune(self):
        now = time.time()
        dead = [k for k, exp in self._sessions.items() if exp < now]
        for k in dead:
            self._sessions.pop(k, None)
        if dead:
            self._save()

    @property
    def count(self) -> int:
        return len(self._sessions)
