#!/usr/bin/env python3
"""SearchBook — local NotebookLM-like app.

รวมแหล่งข้อมูล (ไฟล์ / ข้อความ / URL) + ค้นหาข้ามแหล่ง + AI chat
ที่ตอบอ้างอิงจากแหล่งข้อมูล ผ่าน LM Studio (OpenAI-compatible API).

Run:  .venv/bin/python server.py   →  http://localhost:8000
"""
import base64
import io
import json
import math
import os
import re
import secrets
import shutil
import threading
import time
import zipfile
import uuid
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import auth_store
import crypto_store
import requests
from bs4 import BeautifulSoup
from flask import (
    Flask,
    Response,
    jsonify,
    request,
    send_file,
    stream_with_context,
)

try:
    from pythainlp import word_tokenize as _wtk
except Exception:  # pragma: no cover
    _wtk = None

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
PROJECTS_DIR = DATA / "projects"
PROJECTS_JSON = DATA / "projects.json"
ACTIVE_JSON = DATA / "active.json"
AUTH_JSON = DATA / "auth.json"  # password hash + api_token (chmod 600)
AUDIT_JSON = DATA / "audit.json"  # audit log เหตุการณ์ login (chmod 600)
SETTINGS_JSON = DATA / "settings.json"  # user settings (refresh interval)
VERSION_FILE = BASE / "VERSION"  # app version counter (แสดง 1.xxx)
for _p in (DATA, PROJECTS_DIR):
    _p.mkdir(parents=True, exist_ok=True)

# ---------------- app version (SearchBook ver 1.xxx) ----------------
# ไฟล์ VERSION = counter; display = 1.%03d — +1 ทุกครั้งที่ server (re)start (= code ถูกแก้ไข)
def _read_sb_version():
    """อ่าน version ปัจจุบัน (รูปแบบ 1.001)."""
    try:
        n = int(VERSION_FILE.read_text().strip() or 0)
    except Exception:
        n = 0
    return "1.%03d" % max(n, 1)


def _bump_sb_version():
    """เพิ่ม version counter +1 — คืนค่า version ใหม่."""
    try:
        n = int(VERSION_FILE.read_text().strip() or 0)
        VERSION_FILE.write_text(str(n + 1) + "\n")
        return "1.%03d" % (n + 1)
    except Exception:
        return _read_sb_version()


# ---------------- projects ----------------


def _proj_dirs():
    return (
        PROJECTS_DIR / _active_pid()
        / "text",
        PROJECTS_DIR / _active_pid() / "chunks",
        PROJECTS_DIR / _active_pid() / "images",
        PROJECTS_DIR / _active_pid() / "audio",
        PROJECTS_DIR / _active_pid() / "video",
        PROJECTS_DIR / _active_pid() / "jobs",
        PROJECTS_DIR / _active_pid() / "other",
    )


def _active_pid():
    try:
        v = json.loads(ACTIVE_JSON.read_text(encoding="utf-8"))["pid"]
        if (PROJECTS_DIR / v).is_dir():
            return v
    except Exception:
        pass
    # active.json ชี้ไปที่โปรเจคที่หายไปแล้ว (ลบ/purge) → ใช้โปรเจค live แรก
    try:
        for p in _load_projects():
            if not _is_trashed(p) and (PROJECTS_DIR / p["id"]).is_dir():
                return p["id"]
    except Exception:
        pass
    return "default"


def _proj_root(pid):
    return PROJECTS_DIR / pid


def _new_project_dirs(pid):
    root = _proj_root(pid)
    for sub in ("text", "chunks", "images", "audio", "video", "jobs", "other"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    return root


def _load_projects():
    if PROJECTS_JSON.exists():
        try:
            return json.loads(PROJECTS_JSON.read_text(encoding="utf-8"))
        except Exception:
            pass
    return []


def _save_projects(lst):
    PROJECTS_JSON.write_text(
        json.dumps(lst, ensure_ascii=False, indent=2), encoding="utf-8"
    )


# ---------------- trash (soft-delete 30 วัน) ----------------
TRASH_DAYS = 30
TRASH_DIR = DATA / "trash"          # โฟลเดอร์โปรเจคที่ถูกลบ (ยังกู้ได้)
PURGED_DIR = DATA / "trash_purged"  # โฟลเดอร์ที่ผ่าน 30 วัน (รอผู้ใช้ลบเอง)


def _is_trashed(p):
    return bool(p.get("deleted_at"))


def _trash_meta(p):
    """คำนวณ expires_at / days_left ของโปรเจคใน trash."""
    deleted_at = p.get("deleted_at") or 0
    expires_at = deleted_at + TRASH_DAYS * 86400
    days_left = max(0, int((expires_at - time.time()) // 86400) + 1)
    return deleted_at, expires_at, days_left


def _purge_expired_trash():
    """ย้าย trash ที่ครบ 30 วัน → data/trash_purged/ (ไม่ลบข้อมูลจริง —
    เก็บไว้ให้ผู้ใช้ตัดสินใจเอง) + ลบ entry ออกจาก projects.json.
    เรียกตอน server start — คืน list ของชื่อโปรเจคที่ถูก purge (สำหรับ log)"""
    moved = []
    try:
        lst = _load_projects()
        now = time.time()
        live, purged = [], []
        for p in lst:
            if _is_trashed(p) and (now - (p.get("deleted_at") or 0)) > TRASH_DAYS * 86400:
                purged.append(p)
            else:
                live.append(p)
        if not purged:
            return moved
        TRASH_DIR.mkdir(parents=True, exist_ok=True)
        PURGED_DIR.mkdir(parents=True, exist_ok=True)
        for p in purged:
            src = TRASH_DIR / p["id"]
            dst = PURGED_DIR / p["id"]
            if src.is_dir() and not dst.exists():
                try:
                    src.rename(dst)
                except OSError:
                    pass  # cross-device / conflict — ทิ้งไว้ วน purge รอบหน้า
            name = p.get("deleted_name") or p.get("name") or p["id"]
            moved.append(name)
        # อัปเดต projects.json: entry ที่โฟลเดอร์ตาย้ายสำเร็จ (src หาย) = ลบ;
        # โฟลเดอร์ตายังค้างใน trash/ (rename fail) = เก็บ entry ไว้ purge ซ้ำรอบหน้า
        kept = [p for p in purged if (TRASH_DIR / p["id"]).is_dir()]
        _save_projects(live + kept)
        for name in moved:
            print(f"[trash] purge (ครบ {TRASH_DAYS} วัน): {name} → {PURGED_DIR.name}/", flush=True)
    except Exception as e:
        print(f"[trash] purge error: {e}", flush=True)
    return moved


def _migrate_legacy_data():
    """ย้ายข้อมูลเดิม (ก่อนมีระบบโปรเจค) เข้าโปรเจค default — idempotent

    ⚠️ ห้ามเขียนทับ projects.json ทั้งไฟล์: ต้อง merge เพิ่ม default เท่านั้น
    (เคยเกิด bug: rewrite ทั้งไฟล์ → โปรเจค user ที่ลงทะเบียนแล้วหายไปจาก registry)
    """
    legacy_present = (DATA / "sources.json").exists() or (DATA / "text").exists()
    first_boot = not PROJECTS_JSON.exists()
    # ⚠️ ห้ามสร้าง default อัตโนมัติเมื่อ: (a) มี legacy data อยู่ หรือ (b) first-boot ที่ยังไม่มี registry
    # ถ้า user ลบ default เองแล้ว (แต่ยังมีโปรเจคอื่นอยู่) ห้ามให้มันโผล่กลับมาเอง
    should_seed = legacy_present or first_boot
    projects = _load_projects()
    if not projects and not legacy_present:
        # registry ว่างสนิท (first boot หรือลบหมด) → สร้าง default ให้มีอะไรใช้
        should_seed = True
    if should_seed:
        if not (PROJECTS_DIR / "default").exists():
            _new_project_dirs("default")
        if not any(p.get("id") == "default" for p in projects):
            projects.append(
                {
                    "id": "default",
                    "name": "โปรเจคหลัก",
                    "created_at": time.time(),
                }
            )
        _save_projects(projects)
        if not ACTIVE_JSON.exists():
            ACTIVE_JSON.write_text(json.dumps({"pid": "default"}))
        root = _new_project_dirs("default")
        # ย้ายไฟล์ legacy เข้า default
        for name in ("sources.json", "notes.json"):
            f = DATA / name
            if f.exists() and not (root / name).exists():
                shutil.move(str(f), str(root / name))
        for name in ("text", "chunks", "images", "audio", "video", "jobs", "other"):
            f = DATA / name
            if f.is_dir():
                for item in list(f.iterdir()):
                    target = root / name / item.name
                    if not target.exists():
                        shutil.move(str(item), str(target))
                if not any(f.iterdir()):
                    f.rmdir()
    else:
        # registry มีโปรเจคอยู่ (default อาจถูก user ลบไปแล้ว) → สร้างเฉพาะ active ถ้ายังไม่มี
        if not ACTIVE_JSON.exists():
            ACTIVE_JSON.write_text(json.dumps({"pid": projects[0]["id"]}))


_migrate_legacy_data()


def _sources_json():
    return _proj_root(_active_pid()) / "sources.json"


def _notes_json():
    return _proj_root(_active_pid()) / "notes.json"


def _texts_dir():
    return _proj_root(_active_pid()) / "text"


def _chunks_dir():
    return _proj_root(_active_pid()) / "chunks"


def _images_dir():
    return _proj_root(_active_pid()) / "images"


def _audio_dir():
    return _proj_root(_active_pid()) / "audio"


def _embeds_dir():
    return _proj_root(_active_pid()) / "embeds"


def _jobs_dir(pid=None):
    return _proj_root(pid or _active_pid()) / "jobs"

CHUNK_SIZE = 1200
CHUNK_OVERLAP = 150
MAX_CTX_CHARS = 14000
TOP_K = 6
SUMMARY_MAX_CHARS = 24000

# ---------------- config (จาก .env ถ้ามี) ----------------


def _load_env():
    env = {}
    env_path = BASE / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


ENV = _load_env()
LM_STUDIO_URL = (ENV.get("LM_STUDIO_URL") or "http://127.0.0.1:1235/v1").rstrip("/")
LM_STUDIO_API_KEY = ENV.get("LM_STUDIO_API_KEY") or "lm-studio"
LM_STUDIO_MODEL = ENV.get("LM_STUDIO_MODEL") or "qwen/qwen3.8-27b"
EMBED_MODEL = ENV.get("LM_STUDIO_EMBED_MODEL") or "text-embedding-nomic-embed-text-v1.5"

# ---------------- encryption-at-rest (AES-256-GCM, key จาก .env) ----------------
# ถ้าไม่มี key (SEARCHBOOK_KEY/SEARCHBOOK_MASTER_KEY/SEARCHBOOK_PASSPHRASE)
# ทุก read/write degrade เป็น plaintext เดิม (app ยังทำงาน, แค่ไม่ encrypt)
_ENC_KEY = crypto_store.key_from_env(ENV)
if _ENC_KEY:
    crypto_store.set_key(_ENC_KEY)
    # แปลงข้อมูล plaintext เดิม → encrypted (idempotent — ไฟล์ที่ encrypt แล้วข้าม)
    crypto_store.migrate_all(PROJECTS_DIR, _ENC_KEY)

app = Flask(__name__, static_folder=str(BASE / "static"), static_url_path="")
app.config["MAX_CONTENT_LENGTH"] = 512 * 1024 * 1024
_lock = threading.Lock()

# ---------------- password authentication ----------------
# Gate: ถ้าตั้ง password แล้ว → /api/* ทุกตัวต้อง login (session cookie)
# หรือส่ง X-SearchBook-Token (cron/สคริปต์ — token จาก data/auth.json, ใส่ใน .env ได้)
# ยังไม่ตั้ง password → open (UI จะให้ตั้งครั้งแรก)
# persist_path เป็น lambda (อ่าน DATA ตอนเรียก) เพื่อให้ test monkeypatch server.DATA ได้ตาม
_SESSIONS = auth_store.SessionStore(persist_path=lambda: DATA / "sessions.json")
SESSION_COOKIE = "sb_session"
PUBLIC_PATHS = {  # เปิดให้เรียกก่อน login (UI ต้องถามรหัสก่อน)
    "/api/auth/status",
    "/api/auth/setup",
    "/api/auth/login",
    "/api/auth/biometric-login",
    "/api/auth/biometric-status",
    "/api/health",
    "/api/version",
}


def _auth_doc():
    return auth_store.load_auth(AUTH_JSON)


def _auth_enabled():
    return auth_store.is_set(_auth_doc())


def _session_key_from_request():
    raw = request.headers.get("Cookie") or ""
    if not raw:
        return None
    try:
        c = SimpleCookie(raw)
        m = c.get(SESSION_COOKIE)
        return m.value if m else None
    except Exception:
        return None


def _request_authed():
    if not _auth_enabled():
        return True  # ยังไม่ตั้ง password → open
    if auth_store.api_token_ok(AUTH_JSON, request.headers.get("X-SearchBook-Token") or ""):
        return True  # cron / สคริปต์
    return _SESSIONS.valid(_session_key_from_request())


@app.before_request
def _auth_gate():
    p = request.path
    if p in PUBLIC_PATHS:
        return None
    if not (p.startswith("/api/") or p == "/"):
        return None  # static assets + index.html → เปิด (UI login overlay กันเอง)
    if _request_authed():
        return None
    if p == "/":
        return None  # index.html เปิดได้ — UI จะโชว์ login/setup overlay เอง
    resp = jsonify({"error": "unauthorized", "auth_required": True})
    resp.headers["X-Auth-Required"] = "true"
    return resp, 401


def _set_session_cookie(resp, key):
    resp.set_cookie(
        SESSION_COOKIE, key,
        max_age=auth_store.SESSION_TTL,
        httponly=True, samesite="Lax", path="/",
    )
    return resp


def _clear_session_cookie(resp):
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


def _auth_json_body():
    return request.get_json(silent=True) or {}


# ---------------- audit log + lockout ----------------
AUDIT_MAX = 500
LOCKOUT_LIMIT = 5      # พลาด 5 ครั้ง → ล็อก
LOCKOUT_SECS = 15 * 60  # 15 นาที
_LOCK = {"fails": 0, "until": 0.0}  # in-memory — restart = reset (local-only app)


def _client_ip():
    xff = request.headers.get("X-Forwarded-For") or ""
    return xff.split(",")[0].strip() or (request.remote_addr or "")


def _audit_events(path=None):
    p = path or AUDIT_JSON
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return data
    except Exception:
        pass
    return []


def _audit_log(event: str, ok: bool, ip: str = ""):
    """บันทึกรายการ login (atomic, ใหม่สุดอยู่ท้าย, cap 500) — ไม่เก็บ password/secret ใด ๆ."""
    p = AUDIT_JSON
    p.parent.mkdir(parents=True, exist_ok=True)
    events = _audit_events(p)
    events.append({"ts": int(time.time()), "event": event, "ok": bool(ok), "ip": (ip or "")[:64]})
    events = events[-AUDIT_MAX:]
    tmp = p.parent / (p.name + ".tmp")
    tmp.write_text(json.dumps(events, ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except Exception:
        pass
    os.replace(tmp, p)


def _lock_check():
    """คืนวินาทีที่เหลือของ lockout (0 = ไม่ถูกล็อก) — หมดอายุแล้วรีเซ็ต counter."""
    until = _LOCK.get("until", 0.0)
    if until and time.time() < until:
        return int(until - time.time()) + 1
    if until:
        _LOCK["until"] = 0.0
        _LOCK["fails"] = 0
    return 0


def _lock_fail():
    _LOCK["fails"] = int(_LOCK.get("fails", 0)) + 1
    if _LOCK["fails"] >= LOCKOUT_LIMIT:
        _LOCK["until"] = time.time() + LOCKOUT_SECS


def _lock_reset():
    _LOCK["fails"] = 0
    _LOCK["until"] = 0.0


ENV_PATH = BASE / ".env"  # path ไฟล์ .env (tests ชี้ไป sandbox ได้)


def _upsert_env(key: str, value: str):
    """เขียน/อัปเดต KEY=VALUE ใน .env (atomic) — ใช้ sync API token ให้ cron
    อ่านได้เอง (token เปลี่ยนตอน change password → cron ต้องได้ token ใหม่เสมอ)."""
    env_path = ENV_PATH
    lines = []
    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines()
    found = False
    for i, line in enumerate(lines):
        if line.strip().startswith(key + "="):
            lines[i] = f"{key}={value}"
            found = True
    if not found:
        lines.append(f"{key}={value}")
    tmp = env_path.parent / (env_path.name + ".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except Exception:
        pass
    os.replace(tmp, env_path)


@app.get("/api/auth/status")
def api_auth_status():
    """สถานะ auth (ไม่เปิดเผย hash/token)."""
    return jsonify({
        "enabled": _auth_enabled(),
        "authenticated": _request_authed() if _auth_enabled() else None,
        "lock_remaining": _lock_check(),
    })


@app.post("/api/auth/setup")
def api_auth_setup():
    """ตั้ง password ครั้งแรก (ใช้ได้เฉพาะตอนยังไม่ตั้ง)."""
    if _auth_enabled():
        return jsonify({"error": "password ตั้งไว้แล้ว — ใช้เปลี่ยนรหัสในเมนู 🔑"}), 409
    body = _auth_json_body()
    pw = (body.get("password") or "").strip()
    if len(pw) < 4:
        return jsonify({"error": "รหัสผ่านสั้นเกินไป (อย่างน้อย 4 ตัวอักษร)"}), 400
    pw2 = body.get("password2") or pw
    if pw != pw2:
        return jsonify({"error": "รหัสยืนยันไม่ตรงกับรหัสตั้งใหม่"}), 400
    doc = auth_store.set_password(AUTH_JSON, pw)
    _upsert_env("SEARCHBOOK_API_TOKEN", doc.get("api_token") or "")  # cron อ่าน .env ได้เลย
    _audit_log("setup", True, _client_ip())
    key = _SESSIONS.issue()
    return _set_session_cookie(jsonify({
        "ok": True,
        "message": "ตั้งรหัสผ่านแล้ว — เริ่มใช้งานได้",
        "api_token": doc.get("api_token"),
    }), key)


@app.post("/api/auth/login")
def api_auth_login():
    ip = _client_ip()
    rem = _lock_check()
    if rem:
        _audit_log("login", False, ip)
        return jsonify({
            "error": f"ลองผิดหลายครั้ง — กรุณาลองใหม่อีกใน {rem // 60} นาที {rem % 60} วินาที",
            "locked": True, "remaining": rem,
        }), 429
    doc = _auth_doc()
    body = _auth_json_body()
    pw = body.get("password") or ""
    if not _auth_enabled():
        return jsonify({"error": "ยังไม่ได้ตั้งรหัสผ่าน"}), 400
    if not auth_store.verify_password(pw, doc["salt"], doc["hash"], doc["iterations"]):
        _lock_fail()
        _audit_log("login", False, ip)
        left = LOCKOUT_LIMIT - _LOCK["fails"]
        if left <= 0:
            return jsonify({
                "error": "รหัสผ่านไม่ถูกต้อง — ล็อกชั่วคราว 15 นาทีเนื่องจากลองผิดหลายครั้ง",
                "locked": True,
            }), 429
        return jsonify({"error": f"รหัสผ่านไม่ถูกต้อง (เหลืออีก {left} ครั้ง)"}), 401
    _lock_reset()
    _audit_log("login", True, ip)
    key = _SESSIONS.issue()
    return _set_session_cookie(jsonify({"ok": True}), key)


@app.post("/api/auth/change")
def api_auth_change():
    """เปลี่ยนรหัสผ่าน (ต้อง login อยู่) — session เดิมหมดอายุ → login ใหม่."""
    if not _auth_enabled():
        return jsonify({"error": "ยังไม่ได้ตั้งรหัสผ่าน"}), 400
    body = _auth_json_body()
    old = body.get("old_password") or ""
    new = (body.get("new_password") or "").strip()
    if len(new) < 4:
        return jsonify({"error": "รหัสใหม่สั้นเกินไป (อย่างน้อย 4 ตัวอักษร)"}), 400
    try:
        doc = auth_store.change_password(AUTH_JSON, old, new)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    _upsert_env("SEARCHBOOK_API_TOKEN", doc.get("api_token") or "")  # cron ได้ token ใหม่
    _SESSIONS.revoke_all()  # ทุก session (รวมตัวนี้) หมดอายุ → UI จะ login ใหม่
    _audit_log("change", True, _client_ip())
    return _clear_session_cookie(jsonify({
        "ok": True,
        "message": "เปลี่ยนรหัสผ่านแล้ว — กรุณาเข้าระบบอีกครั้ง",
        "relogin": True,
    }))


@app.post("/api/auth/logout")
def api_auth_logout():
    _audit_log("logout", True, _client_ip())
    _SESSIONS.revoke(_session_key_from_request())
    return _clear_session_cookie(jsonify({"ok": True}))


@app.post("/api/auth/api-token")
def api_auth_api_token():
    """(Re)issue API token สำหรับ cron/สคริปต์ (ต้อง login อยู่)."""
    if not _auth_enabled():
        return jsonify({"error": "ยังไม่ได้ตั้งรหัสผ่าน"}), 400
    token = auth_store.new_api_token(AUTH_JSON)
    _upsert_env("SEARCHBOOK_API_TOKEN", token)  # cron ได้ token ใหม่
    _audit_log("token", True, _client_ip())
    return jsonify({"ok": True, "api_token": token})


@app.get("/api/auth/audit")
def api_auth_audit():
    """ประวัติเหตุการณ์ login (100 รายการล่าสุด, ใหม่สุดก่อน) — ต้อง login อยู่."""
    events = _audit_events()[-100:][::-1]
    return jsonify({"events": events})


# ---------------- Touch ID (biometric login — local-only) ----------------
# Design (security model):
# - enroll: สร้าง EC P-256 key pair (Python) — private key → data/biometric.key (chmod 600,
#   ไม่ออกจาก server), public key (SPKI-DER hex) → auth.json
# - login: server สร้าง challenge (hex 16B, ใช้ครั้งเดียว) → รัน native helper
#   (tools/touchid_helper) ซึ่งใช้ LocalAuthentication (Touch ID) + private key
#   เซ็น challenge → server verify ด้วย public key → ผ่าน = session cookie
# - private key อยู่กับ Touch ID: ทุกครั้งที่เซ็น ต้องผ่านสแกนนิ้วเสมอ (LAContext gate ก่อน sign)
# - browser ไม่รัน helper เอง (web page รัน binary ไม่ได้) — endpoint biometric-login
#   รัน helper ให้, response ค้างถึงสแกนเสร็จ (≤120s)
BIOM_KEY = DATA / "biometric.key"


def _biom_helper_path():
    return os.environ.get("SEARCHBOOK_TID_HELPER") or str(BASE / "bin" / "touchid_helper")


_BIOM_CAPABLE_CACHE = [None, 0.0]  # [capable|None, checked_at] — cache 60s


def _biom_capable() -> bool:
    """เครื่องมี Touch ID + evaluate ได้ไหม (เรียก helper probe — cache 60s)."""
    now = time.time()
    if _BIOM_CAPABLE_CACHE[0] is not None and now - _BIOM_CAPABLE_CACHE[1] < 60:
        return _BIOM_CAPABLE_CACHE[0]
    try:
        import subprocess
        r = subprocess.run([_biom_helper_path(), "probe"], capture_output=True,
                           text=True, timeout=5)
        cap = r.stdout.strip().startswith("CAPABLE")
    except Exception:
        cap = False
    _BIOM_CAPABLE_CACHE[0], _BIOM_CAPABLE_CACHE[1] = cap, now
    return cap


def _biom_verify_signature(pub_hex: str, challenge_hex: str, sig_hex: str) -> bool:
    """verify ECDSA P-256 signature.
    pub_hex:  SPKI-DER public key (จาก enroll)
    challenge_hex: challenge (verify กับ bytes.fromhex — ตรงกับ Swift ที่ sign raw bytes)
    sig_hex:  64 bytes raw r||s (Swift CryptoKit rawRepresentation) → แปลงเป็น DER ก่อน verify"""
    try:
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
        from cryptography.hazmat.primitives import serialization, hashes
        pub = serialization.load_der_public_key(bytes.fromhex(pub_hex))
        if not isinstance(pub, ec.EllipticCurvePublicKey):
            return False
        sig = bytes.fromhex(sig_hex)
        if len(sig) != 64:
            return False
        r = int.from_bytes(sig[:32], "big")
        s = int.from_bytes(sig[32:], "big")
        der_sig = encode_dss_signature(r, s)
        pub.verify(der_sig, bytes.fromhex(challenge_hex), ec.ECDSA(hashes.SHA256()))
        return True
    except Exception:
        return False


@app.get("/api/auth/biometric-status")
def api_biometric_status():
    """สถานะ Touch ID (ไม่เปิดเผย key)."""
    doc = _auth_doc()
    enrolled = bool(doc.get("biom_pub"))
    return jsonify({
        "enabled": _auth_enabled(),
        "enrolled": enrolled,
        "capable": _biom_capable(),
    })


@app.post("/api/auth/biometric-enroll")
def api_biometric_enroll():
    """ตั้ง Touch ID (ต้อง login อยู่) — สร้าง keypair + เก็บ public ใน auth.json."""
    if not _auth_enabled():
        return jsonify({"error": "ยังไม่ได้ตั้งรหัสผ่าน"}), 400
    try:
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives import serialization
        priv = ec.generate_private_key(ec.SECP256R1())
        pub_bytes = priv.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        priv_bytes = priv.private_bytes(
            serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption())
    except Exception as e:
        return jsonify({"error": f"สร้าง key ไม่ได้: {e}"}), 500
    # private key → ไฟล์ chmod 600 (atomic)
    BIOM_KEY.parent.mkdir(parents=True, exist_ok=True)
    tmp = BIOM_KEY.parent / (BIOM_KEY.name + ".tmp")
    tmp.write_bytes(priv_bytes)
    try:
        os.chmod(tmp, 0o600)
    except Exception:
        pass
    os.replace(tmp, BIOM_KEY)
    # public key → auth.json (ผ่าน auth_store)
    doc = _auth_doc()
    doc["biom_pub"] = pub_bytes.hex()
    doc["biom_enrolled_at"] = int(time.time())
    auth_store._write(AUTH_JSON, doc)
    _audit_log("biometric-enroll", True, _client_ip())
    return jsonify({"ok": True, "message": "เปิดใช้ Touch ID แล้ว"})


@app.post("/api/auth/biometric-disenroll")
def api_biometric_disenroll():
    """ปิด Touch ID (ต้อง login อยู่) — ลบ private key + public จาก auth.json."""
    doc = _auth_doc()
    doc.pop("biom_pub", None)
    doc.pop("biom_enrolled_at", None)
    auth_store._write(AUTH_JSON, doc)
    try:
        if BIOM_KEY.exists():
            BIOM_KEY.unlink()
    except Exception:
        pass
    _audit_log("biometric-disenroll", True, _client_ip())
    return jsonify({"ok": True, "message": "ปิด Touch ID แล้ว"})


@app.post("/api/auth/biometric-login")
def api_biometric_login():
    """Touch ID login — server รัน native helper เอง (browser ไม่รัน binary ได้).
    helper แสดงป๊อป Touch ID บนเครื่อง → รอสแกน → เซ็น challenge ด้วย private key
    → คืน signature กลับให้ server verify (key + signature ไม่ผ่าน browser)."""
    if not _auth_enabled():
        return jsonify({"error": "ยังไม่ได้ตั้งรหัสผ่าน"}), 400
    ip = _client_ip()
    doc = _auth_doc()
    if not doc.get("biom_pub"):
        return jsonify({"error": "ยังไม่ได้ตั้ง Touch ID"}), 400
    if not BIOM_KEY.exists():
        return jsonify({"error": "ไม่พบ Touch ID key — ตั้งใหม่"}), 400
    import secrets as _sec
    import subprocess
    chal = _sec.token_hex(16)
    helper = _biom_helper_path()
    if not os.path.exists(helper):
        return jsonify({"error": "ไม่พบ touchid_helper (bin/touchid_helper)"}), 500
    try:
        r = subprocess.run([helper, "verify", chal, str(BIOM_KEY)],
                           capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        _audit_log("biometric", False, ip)
        return jsonify({"error": "รอ Touch ID นานเกินไป — ลองใหม่"}), 408
    out = (r.stdout or "").strip()
    if r.returncode != 0 or not out.startswith("OK "):
        _audit_log("biometric", False, ip)
        msg = {5: "ปฏิเสธการสแกนนิ้ว", 4: "เครื่องนี้ใช้ Touch ID ไม่ได้",
               6: "Touch ID key เสีย — ตั้งใหม่", 3: "challenge error",
               7: "สร้าง signature ไม่ได้"}.get(r.returncode, "สแกนล้มเหลว")
        return jsonify({"error": msg, "code": r.returncode}), 401
    sig = out[3:].strip()
    if not _biom_verify_signature(doc["biom_pub"], chal, sig):
        _audit_log("biometric", False, ip)
        return jsonify({"error": "การยืนยัน signature ไม่ผ่าน"}), 401
    _audit_log("biometric", True, ip)
    key = _SESSIONS.issue()
    return _set_session_cookie(
        jsonify({"ok": True, "message": "เข้าระบบด้วย Touch ID แล้ว"}), key)


@app.get("/api/health")
def api_health():
    """ตรวจสุขภาพระบบ (public — ไม่มี secret) — สำหรับ monitor / cron / สคริปต์."""
    lm_up = _lm_server_up()
    models = _lm_loaded_models() if lm_up else []
    doc = _auth_doc()
    try:
        disk = shutil.disk_usage(BASE)
        disk_free_gb = round(disk.free / 1e9, 1)
    except Exception:
        disk_free_gb = None
    return jsonify({
        "ok": True,
        "auth": {
            "enabled": _auth_enabled(),
            "biometric_enrolled": bool(doc.get("biom_pub")),
            "lock_remaining": _lock_check(),
        },
        "lm_studio": {
            "up": lm_up,
            "url": LM_STUDIO_URL,
            "default_model": LM_STUDIO_MODEL,
            "loaded": [m[0] for m in models if m[0] == LM_STUDIO_MODEL],
            "any_loaded": bool(models),
        },
        "disk_free_gb": disk_free_gb,
    })


@app.get("/api/version")
def api_version():
    """App version (public) — SearchBook ver 1.xxx."""
    return jsonify({"version": _read_sb_version()})


@app.get("/api/encryption")
def api_encryption():
    """สถานะ encryption (ไม่เปิดเผยค่า key)."""
    return jsonify(crypto_store.encryption_status(ENV))

# ---------------- LM Studio process helpers (lms CLI) ----------------
# LM Studio 0.4.x มี CLI ที่ ~/.lmstudio/bin/lms — start/stop/ps ทำงาน headless ได้
# (ทดสอบแล้ว: quit app แล้ว `lms server start -p 1235` ยัง serve models + chat ได้)


def _lms_bin():
    """เส้นทาง lms CLI (env LMSTUDIO_BIN override ได้ — ใช้ใน tests)"""
    return os.environ.get("LMSTUDIO_BIN") or str(Path.home() / ".lmstudio" / "bin" / "lms")


def _lm_server_up():
    """HTTP health check ต่อ LM Studio (ไว + ไม่ต้องเรียก process)"""
    try:
        requests.get(LM_STUDIO_URL + "/models", timeout=3)
        return True
    except Exception:
        return False


def _lm_loaded_models():
    """model ที่ load อยู่ตอนนี้ จาก `lms ps --json` → [(modelKey, status), ...]"""
    import subprocess

    try:
        r = subprocess.run(
            [_lms_bin(), "ps", "--json"], capture_output=True, text=True, timeout=15
        )
        if r.returncode != 0:
            return []
        data = json.loads(r.stdout or "[]")
        out = []
        for m in data:
            if isinstance(m, dict) and m.get("modelKey"):
                out.append(
                    (m["modelKey"], m.get("status") or "unknown", bool(m.get("vision")))
                )
        return out
    except Exception:
        return []


def _lm_start_server(port=None):
    """เรียก `lms server start` — idempotent (server รันอยู่แล้ว → return ทันที)"""
    import subprocess

    p = int(port or 1235)
    try:
        r = subprocess.run(
            [_lms_bin(), "server", "start", "-p", str(p)],
            capture_output=True,
            text=True,
            timeout=90,
        )
        return {
            "ok": r.returncode == 0,
            "stdout": (r.stdout or "").strip()[:300],
            "stderr": (r.stderr or "").strip()[:300],
        }
    except Exception as e:
        return {"ok": False, "stdout": "", "stderr": str(e)[:300]}


# ---------------- sources ----------------


def _load_sources():
    """โหลด sources.json — encrypt at-rest (เปิดอ่านผ่าน crypto_store เสมอ)."""
    p = _sources_json()
    if not p.exists():
        return []
    try:
        return json.loads(crypto_store.read_text_file(p))
    except Exception:
        return []


def _save_sources(srcs):
    p = _sources_json()
    p.parent.mkdir(parents=True, exist_ok=True)
    crypto_store.write_text_file(
        p, json.dumps(srcs, ensure_ascii=False, indent=2))


def _load_sources_for(pid):
    """Sources of a SPECIFIC project (read-only) — for cross-project search."""
    p = _proj_root(pid) / "sources.json"
    if p.exists():
        try:
            return json.loads(crypto_store.read_text_file(p))
        except Exception:
            return []
    return []


def _chunks_for(pid, sid):
    """Chunks of a source in a SPECIFIC project (read-only).
    Builds from text in memory if the on-disk cache is missing, but does NOT
    write back — cross-project search must never mutate another project."""
    root = _proj_root(pid)
    p = root / "chunks" / f"{sid}.json"
    if p.exists():
        try:
            return json.loads(crypto_store.read_text_file(p))
        except Exception:
            pass
    text_p = root / "text" / f"{sid}.txt"
    if not text_p.exists():
        return []
    try:
        text = crypto_store.read_text_file(text_p)
    except Exception:
        return []
    chunks = []
    n = len(text)
    i = 0
    while i < n:
        end = min(i + CHUNK_SIZE, n)
        chunks.append({"start": i, "end": end, "text": text[i:end]})
        if end >= n:
            break
        i = max(end - CHUNK_OVERLAP, i + 1)
    return chunks


def _embeds_for(pid, sid):
    """Embedding index of a source in a SPECIFIC project (read-only).
    Only returns already-cached vectors — never builds, so a cross-project
    search stays fast and non-mutating (semantic just falls back to keyword
    for projects whose sources haven't been embedded yet)."""
    p = _proj_root(pid) / "embeds" / f"{sid}.json"
    if p.exists():
        try:
            return json.loads(crypto_store.read_text_file(p))
        except Exception:
            return []
    return []


def _source_text_path(sid):
    return _texts_dir() / f"{sid}.txt"


def _chunk_path(sid):
    return _chunks_dir() / f"{sid}.json"


def _read_source_text(sid):
    p = _source_text_path(sid)
    if not p.exists():
        return None
    try:
        return crypto_store.read_text_file(p)
    except Exception:
        return None


# ---------------- semantic embeddings (LM Studio local, no external API) ----------------

def _embed_path(sid):
    return _embeds_dir() / f"{sid}.json"


def _embed_batch(texts):
    """ส่งข้อความเป็นกลุ่ม (batch) → vector 768-dim (nomic-embed-text ผ่าน LM Studio)"""
    out = []
    for i in range(0, len(texts), 16):
        batch = texts[i : i + 16]
        r = requests.post(
            LM_STUDIO_URL + "/embeddings",
            headers={
                "Authorization": f"Bearer {LM_STUDIO_API_KEY}",
                "Content-Type": "application/json",
            },
            json={"model": EMBED_MODEL, "input": batch},
            timeout=120,
        )
        r.raise_for_status()
        data = r.json().get("data", [])
        data.sort(key=lambda d: d.get("index", 0))
        out.extend([d["embedding"] for d in data])
    return out


def _cosine(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if not na or not nb:
        return 0.0
    return dot / (na * nb)


def ensure_embeddings(sid):
    """สร้าง vector index สำหรับ source นี้ (1 chunk = 1 vector) — แคชบน disk
    ถ้า LM Studio/embed model ไม่พร้อม → คืน [] (ค้นหาจะ fallback เป็น keyword)"""
    p = _embed_path(sid)
    if p.exists():
        try:
            return json.loads(crypto_store.read_text_file(p))
        except Exception:
            pass
    chunks = get_chunks(sid)
    if not chunks:
        return []
    try:
        vecs = _embed_batch([c["text"][:1500] for c in chunks])
    except Exception:
        return []
    if len(vecs) != len(chunks):
        return []
    idx = [
        {"start": c["start"], "end": c["end"], "vec": v}
        for c, v in zip(chunks, vecs)
    ]
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        crypto_store.write_text_file(p, json.dumps(idx))
    except Exception:
        pass
    return idx


def invalidate_embeddings(sid):
    """ลบ vector index (เรียกเมื่อเนื้อหา source เปลี่ยน)"""
    _embed_path(sid).unlink(missing_ok=True)


def get_chunks(sid):
    """ตัดเนื้อหาเป็นชิ้น ~1200 ตัวอักษร (ซ้อนกัน 150) พร้อม offset, แคชไว้บน disk (encrypt)"""
    p = _chunk_path(sid)
    if p.exists():
        try:
            return json.loads(crypto_store.read_text_file(p))
        except Exception:
            pass
    text = _read_source_text(sid)
    if text is None:
        return []
    chunks = []
    n = len(text)
    i = 0
    while i < n:
        end = min(i + CHUNK_SIZE, n)
        chunks.append({"start": i, "end": end, "text": text[i:end]})
        if end >= n:
            break
        i = max(end - CHUNK_OVERLAP, i + 1)
    crypto_store.write_text_file(p, json.dumps(chunks, ensure_ascii=False))
    return chunks


# ---------------- search scoring ----------------

_TERM_ASCII = re.compile(r"^[a-z0-9_.\-]+$")


def _count_term(hay, term):
    tl = term.lower()
    if _TERM_ASCII.match(tl):
        pat = r"(?<![a-z0-9])" + re.escape(tl) + r"(?![a-z0-9])"
        return len(re.findall(pat, hay))
    return hay.count(tl)


def build_terms(q):
    """สร้าง search terms (แต่ละตัวคือ (text, weight)):
    - วลี/ประโยคเต็ม (น้ำหนัก 3 — สำคัญมากสำหรับภาษาไทย)
    - แต่ละคำที่แยกด้วยช่องว่าง (น้ำหนัก 2)
    - คำไทยที่แยกคำด้วย PyThaiNLP (น้ำหนัก 2 — จับคำถามที่เขียนต่างคำกับเนื้อหา)
    - คำ ASCII แต่ละคำ (น้ำหนัก 1)"""
    q = q.strip()
    if not q:
        return []
    terms = [(q, 3)]
    seen = {q.lower()}
    for tok in re.split(r"\s+", q):
        if len(tok) >= 2 and tok.lower() not in seen:
            seen.add(tok.lower())
            terms.append((tok, 2))
    # แยกคำไทย (มีประโยชน์กับ query ที่ไม่มีคำใดตรงกับเนื้อหาเป๊ะ)
    if _wtk is not None and re.search(r"[\u0E00-\u0E7F]", q):
        try:
            for w in _wtk(q):
                w = w.strip()
                if len(w) >= 3 and re.search(r"[\u0E00-\u0E7F]", w) and w.lower() not in seen:
                    seen.add(w.lower())
                    terms.append((w, 2))
        except Exception:
            pass
    for t in re.findall(r"[A-Za-z0-9_.\-]{2,}", q):
        terms.append((t, 1))
    return terms


def score_chunk(term_weights, chunk_text):
    hay = chunk_text.lower()
    score = 0
    for t, w in term_weights:
        if len(t) < 2:
            continue
        c = _count_term(hay, t)
        if c:
            score += c * w * (2 if len(t) >= 5 else 1)
    return score


def _snippet(text, term_weights):
    low = text.lower()
    pos = -1
    for t, _w in term_weights:
        i = low.find(t.lower())
        if i >= 0 and (pos == -1 or i < pos):
            pos = i
    if pos < 0:
        return text[:240]
    s = max(0, pos - 160)
    e = min(len(text), pos + 240)
    pre = "…" if s > 0 else ""
    post = "…" if e < len(text) else ""
    return f"{pre}{text[s:e]}{post}"


# ---------------- extraction helpers ----------------

ALLOWED_FILE_TYPES = {
    ".pdf": "pdf",
    ".docx": "docx",
    ".pptx": "pptx",
    ".xlsx": "xlsx",
    ".xls": "xlsx",
    ".key": "key",
    ".numbers": "numbers",
    ".pages": "pages",
    ".txt": "txt",
    ".md": "md",
    ".markdown": "md",
    ".csv": "csv",
    ".json": "json",
    ".html": "html",
    ".htm": "html",
}


def _html_to_text(html):
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "aside", "form", "noscript", "header"]):
        tag.decompose()
    return re.sub(r"\n{3,}", "\n\n", soup.get_text("\n"))


def _is_iwa_content(s):
    """กรอง string ที่ดึงจากไฟล์ .iwa — คงไว้แต่ข้อความจริง (ตัด format-code/UUID/สัญลักษณ์ขยะ)"""
    if len(s) < 3:
        return False
    # UUID → drop
    if re.fullmatch(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}", s):
        return False
    printable = sum(
        1
        for ch in s
        if (32 <= ord(ch) < 127) or (0x0E00 <= ord(ch) <= 0x0E7F) or ch in "\t"
    )
    if printable / len(s) < 0.7:
        return False
    # format-code garbage: #,0,.,E,%,G,y,M,d,a,h,m,s,AM,PM,/, ,",*,-
    if re.fullmatch(r"[\d#0.,E%GyMdahms/ *\":\-]*", s):
        return False
    # ตัวเลขสะอาด (ค่า cell จริง เช่น 2024 / 1,234.56) → keep
    if re.fullmatch(r"-?\d[\d,.\- ]*", s) and any(ch.isdigit() for ch in s):
        return True
    # ต้องมีคำจริงต่อเนื่อง (อักษรไทย/อังกฤษ ≥2 ตัวติดกัน) ไม่งั้นเป็น symbol junk
    if not re.search(r"[A-Za-z\u0E00-\u0E7F]{2}", s):
        return False
    # currency codes แบบ THB / AUD (all-caps 2-4 ตัวอักษร) → drop
    if re.fullmatch(r"[A-Z]{2,4}", s):
        return False
    return True


def _extract_iwork_iwa(raw, name, kind="key"):
    """Apple iWork (.key / .numbers / .pages) = zip ของไฟล์ .iwa → ดึง UTF-8 strings
    (parse ในเครื่องล้วน ไม่เรียก external)"""
    import zipfile

    # ไฟล์ .iwa ที่เก็บเนื้อเรื่องจริง แยกตามประเภท (ตัด Stylesheet/Template ขยะออก)
    preferred = {
        "key": r"/Slide[^/]*\.iwa$",
        "numbers": r"/Sheet[^/]*\.iwa$",
        "pages": r"/(Document|Body)[^/]*\.iwa$",
    }[kind]
    texts = []
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        raise ValueError("ไฟล์ iWork เสียหรือไม่ใช่ zip")
    with zf:
        names = zf.namelist()
        iwa_files = [n for n in names if n.endswith(".iwa")]
        slides = [
            n for n in iwa_files
            if re.search(preferred, n) and "Template" not in n and "Stylesheet" not in n
        ]
        # ถ้าไม่มี Slide/Sheet/Document เฉพาะ → ดึงทุก .iwa ที่ไม่ใช่ stylesheet (fallback)
        target = (
            sorted(slides)
            if slides
            else sorted(n for n in iwa_files if "Stylesheet" not in n and "Template" not in n)
        )
        for n in target:
            data = zf.read(n)
            for m in re.finditer(
                rb"(?:[\x09\x0a\x20-\x7e]|[\xc2-\xdf][\x80-\xbf]|[\xe0-\xef][\x80-\xbf]{2}){3,}",
                data,
            ):
                s = m.group().decode("utf-8", "ignore").strip()
                if s and _is_iwa_content(s):
                    texts.append(s)
    seen, dedup = set(), []
    for t in texts:
        k = t[:60]
        if k not in seen:
            seen.add(k)
            dedup.append(t)
    if not dedup:
        raise ValueError("ไม่พบข้อความในไฟล์ iWork (อาจเป็นไฟล์ภาพล้วน)")
    return "\n".join(dedup)


def _extract_pages(raw, name):
    """Apple Pages (.pages) = zip ของ .iwa (เหมือน key/numbers) → ดึง UTF-8 strings
    (textutil ไม่รองรับ .pages — ยืนยันแล้ว; ใช้ IWA scan แทน รันในเครื่องล้วน)"""
    return _extract_iwork_iwa(raw, name, "pages")


def _extract_from_file(f):
    name = f.filename or ""
    ext = Path(name).suffix.lower()
    kind = ALLOWED_FILE_TYPES.get(ext)
    if kind is None:
        raise ValueError(
            f"ไฟล์ประเภท {ext or name} ยังไม่รองรับ — รองรับ pdf, docx, pptx, xlsx, key, numbers, pages, txt, md, csv, json, html"
        )
    raw = f.read()
    if kind == "pdf":
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(raw))
        parts = [(pg.extract_text() or "") for pg in reader.pages]
        return "\n".join(parts)
    if kind == "docx":
        import docx

        d = docx.Document(io.BytesIO(raw))
        parts = [p.text for p in d.paragraphs]
        for tb in d.tables:
            for row in tb.rows:
                parts.append(" | ".join(c.text for c in row.cells))
        return "\n".join(parts)
    if kind == "pptx":
        from pptx import Presentation

        prs = Presentation(io.BytesIO(raw))
        parts = []
        for i, slide in enumerate(prs.slides, 1):
            parts.append(f"--- Slide {i} ---")
            for shape in slide.shapes:
                if shape.has_text_frame:
                    for p in shape.text_frame.paragraphs:
                        t = "".join(r.text for r in p.runs).strip()
                        if t:
                            parts.append(t)
                if shape.has_table:
                    for row in shape.table.rows:
                        parts.append(" | ".join(c.text.strip() for c in row.cells))
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
                nt = slide.notes_slide.notes_text_frame.text.strip()
                if nt:
                    parts.append(f"[Notes] {nt}")
        return "\n".join(parts)
    if kind == "xlsx":
        import openpyxl

        wb = openpyxl.load_workbook(io.BytesIO(raw), data_only=True, read_only=True)
        parts = []
        for ws in wb.worksheets:
            parts.append(f"### Sheet: {ws.title}")
            for row in ws.iter_rows(values_only=True):
                cells = [("" if c is None else str(c)) for c in row]
                if any(x.strip() for x in cells):
                    parts.append(" | ".join(cells))
        return "\n".join(parts)
    if kind in ("key", "numbers"):
        # Apple iWork (Keynote/Numbers) = zip ของไฟล์ .iwa → ดึง UTF-8 strings
        return _extract_iwork_iwa(raw, name)
    if kind == "pages":
        return _extract_pages(raw, name)
    for enc in ("utf-8", "utf-8-sig", "tis-620", "cp874", "latin-1"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def _pdf_extract_text(raw: bytes) -> str:
    """ดึงข้อความจาก PDF ด้วย pypdf (คืน "" ถ้าเป็นภาพล้วน/สแกน)"""
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(raw))
    return "\n".join((pg.extract_text() or "") for pg in reader.pages)


def _has_meaningful_text(t: str) -> bool:
    """มีตัวอักษรจริง (ไทย/อังกฤษ/เลข) อย่างน้อย 30 ตัว ไม่งั้นถือว่าภาพล้วน"""
    return len(re.sub(r"[\s\W_]", "", (t or ""), flags=re.U)) >= 30


def _ocr_image_local(png_bytes: bytes) -> str:
    """OCR ในเครื่องด้วย tesseract (eng+tha) → ข้อความ  (ไม่ต้องใช้ LM Studio/external)"""
    import shutil as _sh
    import subprocess
    import tempfile

    tesseract = _sh.which("tesseract")
    if not tesseract:
        raise ValueError("tesseract ยังไม่ได้ติดตั้ง — ติดตั้งด้วย: brew install tesseract tesseract-lang")
    with tempfile.TemporaryDirectory() as td:
        img_p = os.path.join(td, "img.png")
        out_p = os.path.join(td, "out")
        with open(img_p, "wb") as fh:
            fh.write(png_bytes)
        r = subprocess.run(
            [tesseract, img_p, out_p, "-l", "eng+tha", "--psm", "6"],
            capture_output=True, timeout=120,
        )
        if r.returncode != 0:
            err = (r.stderr or b"").decode("utf-8", "replace").strip()
            raise ValueError(f"OCR ล้มเหลว: {err[:200]}")
        try:
            with open(out_p + ".txt", encoding="utf-8") as fh:
                t = fh.read().strip()
        except FileNotFoundError:
            return ""
        # tesseract ใส่ space ระหว่างพยางค์ไทย ("ใบ อ น ุ ญา ต") → ตัดออก
        # (rule: ตัด space เดี่ยวที่ติดกับอักษรไทยทั้งสองฝั่ง — ปลอดภัยสำหรับภาษาอังกฤษ)
        t = re.sub(r"([\u0E00-\u0E7F]) ([\u0E00-\u0E7F])", r"\1\2", t)
        t = re.sub(r"([\u0E00-\u0E7F]) ([\u0E00-\u0E7F])", r"\1\2", t)  # 2 รอบ (พยางค์ยาว)
        return t


def _pdf_page_ocr(png_bytes: bytes, model: str) -> str:
    """ถอดตัวอักษรจาก 1 หน้า PDF (render เป็น PNG) — tesseract local ก่อน (เร็ว ไม่ต้อง vision model),
    ถ้าผลไม่พอค่อย fallback vision model (LM Studio local)"""
    from PIL import Image

    im = Image.open(io.BytesIO(png_bytes))
    if max(im.size) > 1400:
        im.thumbnail((1400, 1400))
    if im.mode not in ("RGB", "L"):
        im = im.convert("RGB")
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    png = buf.getvalue()

    # 1) tesseract local — เร็ว ไม่ต้องใช้ vision model
    try:
        t = _ocr_image_local(png)
        if _has_meaningful_text(t):
            return t.strip()
    except ValueError:
        pass  # tesseract ไม่พร้อม → ลอง vision ต่อ

    # 2) fallback: vision model (LM Studio local)
    data_url = "data:image/png;base64," + base64.b64encode(png).decode()
    prompt = (
        "ถอดตัวอักษรทุกตัวในภาพนี้ออกมาให้ครบ (เอกสาร/ใบอนุญาต/สัญญา) "
        "พร้อมสรุปเนื้อหาสั้นๆ เป็นข้อความปกติ ไม่ต้องเป็น JSON ไม่ต้องใส่ markdown fence"
    )
    try:
        c = _llm_once(
            [{"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": data_url}},
            ]}],
            model,
        )
    except requests.exceptions.ConnectionError:
        raise ValueError("เชื่อมต่อ LM Studio ไม่ได้ — เปิด LM Studio ก่อน")
    except Exception as e:
        raise ValueError(f"ถอดภาพ PDF ไม่ได้: {type(e).__name__}")
    return (c or "").strip()


def _pdf_vision_text(raw: bytes, name: str, model: str, max_pages: int = 20) -> str:
    """PDF ภาพล้วน/สแกน → render แต่ละหน้าเป็นภาพ → vision model (local) → ข้อความ"""
    import fitz  # PyMuPDF

    doc = fitz.open(stream=raw, filetype="pdf")
    n = min(len(doc), max_pages)
    parts = []
    first_err = None
    for i in range(n):
        page = doc[i]
        pix = page.get_pixmap(dpi=110)
        try:
            t = _pdf_page_ocr(pix.tobytes("png"), model)
        except ValueError as e:
            if i == 0:
                raise  # หน้าแรกไม่ผ่าน = โหมด vision ใช้ไม่ได้ → พุ่ง error ออก
            first_err = first_err or e
            continue
        if t:
            parts.append(f"--- หน้า {i + 1} ---\n{t}")
    if not parts:
        if first_err:
            raise first_err
        raise ValueError("โมเดลอ่าน PDF ภาพล้วนไม่ได้ (ลองสลับเป็น vision model ใน LM Studio)")
    header = f"# {name} (PDF ภาพล้วน — ถอดจาก vision model)"
    return (header + "\n\n" + "\n\n".join(parts)).strip()


ALLOWED_AUDIO_TYPES = {
    ".mp3",
    ".m4a",
    ".wav",
    ".flac",
    ".ogg",
    ".opus",
    ".aac",
    ".wma",
    ".mp4",
    ".mov",
    ".webm",
}

_whisper_model = None
_whisper_lock = threading.Lock()


def _get_whisper_model():
    """Lazily load the faster-whisper model (runs fully local on this machine)."""
    global _whisper_model
    with _whisper_lock:
        if _whisper_model is None:
            from faster_whisper import WhisperModel

            # "small" ≈ good Thai+English accuracy, fast on Apple Silicon CPU.
            _whisper_model = WhisperModel(
                "small", device="cpu", compute_type="int8"
            )
        return _whisper_model


def _transcribe_audio(raw: bytes, name: str):
    """Transcribe an audio/video file with faster-whisper (local) → text with [mm:ss] stamps.

    Returns (text, duration_sec).
    """
    import tempfile

    tmp_path = None
    try:
        ext = Path(name).suffix.lower() or ".mp3"
        with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tf:
            tf.write(raw)
            tmp_path = tf.name
        model = _get_whisper_model()
        segments, info = model.transcribe(
            tmp_path,
            language=None,  # auto-detect (Thai + English)
            # Thai context prompt: ช่วยไม่ให้ model ตีความคำผสมไทย/อังกฤษผิด (เช่น Q2, ไตรมาส)
            initial_prompt="สวัสดีครับ ผลประกอบการ ไตรมาสที่หนึ่ง ไตรมาสที่สอง Q1 Q2 Q3 รายได้ ล้านบาท",
            vad_filter=True,
            beam_size=5,
        )
        parts = []
        for seg in segments:
            parts.append(f"[{_fmt_ts(seg.start)}] {seg.text.strip()}")
        text = "\n".join(p for p in parts if p)
        if not text.strip():
            raise ValueError("ถอดเสียงไม่ได้ (ไฟล์อาจว่าง หรือไม่มีเสียงพูด)")
        return text, int(info.duration or 0)
    finally:
        if tmp_path:
            Path(tmp_path).unlink(missing_ok=True)


ALLOWED_IMAGE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}


def _llm_once(messages, model, temperature=0.3, max_tokens=4000):
    """เรียก LLM 1 ครั้ง (non-stream) คืน content เต็ม"""
    url = LM_STUDIO_URL + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {LM_STUDIO_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "messages": messages,
        "stream": False,
        "temperature": temperature,
        "max_tokens": max_tokens,
        # thinking models (qwen3.x) — ปิด thinking ให้ตอบตรงๆ ไม่เปลือง token
        "chat_template_kwargs": {"enable_thinking": False},
        # NOTE: these LM Studio builds IGNORE enable_thinking=false (verified
        # 2026-08-27) - thinking then eats the whole max_tokens budget and the
        # answer comes back empty (finish_reason=length). reasoning_effort=none
        # is the only switch they actually honor.
        "reasoning_effort": "none",
    }
    r = requests.post(url, headers=headers, json=payload, timeout=(10, 900))
    r.raise_for_status()
    return r.json()["choices"][0]["message"].get("content") or ""


_TH_STOP = {
    "ที่", "ใน", "และ", "ของ", "เป็น", "ด้วย", "นี้", "นั้น", "ซึ่ง", "แต่", "หรือ",
    "ก็", "จะ", "ไม่", "มี", "มา", "ไป", "จาก", "โดย", "ต่อ", "เพื่อ", "ให้",
    "เขา", "เรา", "เธอ", "มัน", "เอง", "อย่าง", "อะไร", "อย่างไร", "เมื่อ",
    "เพราะ", "ว่า", "แล้ว", "ยัง", "ทั้ง", "ทุก", "บาง", "กว่า", "ต้อง",
}


def _extract_thai_keywords(text: str, limit: int = 10):
    """คีย์เวิร์ดจากข้อความ (แยกคำไทยด้วย PyThaiNLP ถ้ามี + คำ ASCII) — ตัดคำสั้น/คำทั่วไปออก"""
    words = []
    if _wtk is not None and re.search(r"[\u0E00-\u0E7F]", text):
        try:
            words.extend(_wtk(text))
        except Exception:
            pass
    if not words:
        words = re.findall(r"[\u0E00-\u0E7F]{3,}|[A-Za-z][A-Za-z0-9_\-]{2,}", text)
    seen, out = set(), []
    for w in words:
        w = w.strip()
        if len(w) < 3:
            continue
        if not (re.search(r"[\u0E00-\u0E7F]", w) or re.search(r"[A-Za-z]", w)):
            continue
        if w in _TH_STOP or w.lower() in _TH_STOP:
            continue
        k = w.lower()
        if k in seen:
            continue
        seen.add(k)
        out.append(w)
        if len(out) >= limit:
            break
    return out


def _analyze_image(raw: bytes, name: str, model: str):
    """วิเคราะห์รูปด้วย vision model (LM Studio local) → (text, keywords, title_suggest)

    ย่อรูปด้วย PIL ให้ไม่เกิน 1024px → ส่งเป็น data URL → prompt ให้ถอดตัวอักษร
    + อธิบายเนื้อหา + คีย์เวิร์ด (JSON) → จัดเป็นข้อความที่ index/ค้นหา/ถาม AI ได้
    raise ValueError ถ้าโมเดลไม่รองรับ vision หรือตอบไม่ได้
    """
    from PIL import Image

    im = Image.open(io.BytesIO(raw))
    im.draft("RGB", (1024, 1024))  # ย่อเร็วสำหรับ JPEG
    if max(im.size) > 1024:
        im.thumbnail((1024, 1024))
    if im.mode not in ("RGB", "L"):
        im = im.convert("RGB")
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode()
    data_url = f"data:image/png;base64,{b64}"

    # 1) OCR ในเครื่องก่อน (tesseract eng+tha) — เร็ว ไม่ต้อง vision model
    #    ถ้ารูปมีข้อความชัดเจน (สแกน/รูปถ่ายเอกสาร/หน้าจอ) → เก็บข้อความ OCR ทันที
    try:
        ocr_text = _ocr_image_local(raw)
    except Exception:
        ocr_text = ""
    if _has_meaningful_text(ocr_text):
        ocr_clean = ocr_text.strip()
        kw = _extract_thai_keywords(ocr_clean)
        header = f"# {name} (รูปภาพ — OCR)"
        header += f"\nไฟล์: {name}"
        if kw:
            header += f"\nคีย์เวิร์ด: {', '.join(kw)}"
        body = f"\n\n## ข้อความในรูป (OCR ในเครื่อง)\n{ocr_clean}"
        if kw:
            body += "\n\n" + " ".join(kw)
        return (header + body).strip(), kw

    prompt = (
        "วิเคราะห์รูปภาพนี้ให้ละเอียด เพื่อใช้เป็นแหล่งข้อมูลในการค้นคว้า ตอบเป็น JSON เท่านั้น (ไม่ใส่ markdown fence) "
        "มี 3 fields:\n"
        f'"title": ชื่อ/หัวข้อของรูป (ภาษาไทย สั้นๆ ไม่เกิน 60 ตัวอักษร อ้างอิง {name} ถ้าช่วยได้),\n'
        '"text": คำอธิบายเนื้อหาในรูป + ตัวอักษร/ข้อความทุกตัวที่ปรากฏในรูป (ถอดให้ครบ ภาษาไทย 150-500 ตัวอักษร)\n'
        '"keywords": [คีย์เวิร์ด 5-10 คำ สำหรับค้นหา ทั้งไทยและอังกฤษ]\n'
        "ถ้าไม่มีตัวอักษรในรูป ก็อธิบายวัตถุ สี องค์ประกอบ และบริบทที่สังเกตได้"
    )
    try:
        content = _llm_once(
            [{"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": data_url}},
            ]}],
            model,
        )
    except requests.exceptions.ConnectionError:
        raise ValueError("เชื่อมต่อ LM Studio ไม่ได้ — เปิด LM Studio ก่อน")
    except Exception as e:
        raise ValueError(f"วิเคราะห์รูปไม่ได้: {type(e).__name__}")

    content = (content or "").strip()
    # ขัด fence ออกถ้าโมเดลใส่มา
    content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.M).strip()
    data = None
    try:
        data = json.loads(content)
    except Exception:
        m = re.search(r"\{.*\}", content, re.S)
        if m:
            try:
                data = json.loads(m.group(0))
            except Exception:
                data = None
    if not isinstance(data, dict) or not (data.get("text") or "").strip():
        # fallback: ใช้ raw response เป็น text ตรงๆ
        if not content:
            raise ValueError(
                "โมเดลไม่ตอบกลับมา (โมเดลนี้อาจไม่รองรับการดูรูป — ลองสลับเป็น vision model ใน LM Studio)"
            )
        data = {"title": "", "text": content, "keywords": []}

    text = (data.get("text") or "").strip()
    if not text:
        raise ValueError("โมเดลวิเคราะห์รูปไม่ได้ (ไม่พบเนื้อหาในรูป)")
    kw = data.get("keywords") or []
    if isinstance(kw, str):
        kw = [k.strip() for k in re.split(r"[,،]", kw) if k.strip()]
    kw = [k for k in (str(x).strip() for x in kw) if k][:12]

    header = f"# {data.get('title') or name} (รูปภาพ)"
    header += f"\nไฟล์: {name}"
    if kw:
        header += f"\nคีย์เวิร์ด: {', '.join(kw)}"
    body = f"\n\n## เนื้อหาในรูป\n{text}"
    # ใส่ keyword list ท้ายสุดเพื่อช่วย search (คำค้นที่ตรงง่าย)
    if kw:
        body += "\n\n" + " ".join(kw)
    return (header + body).strip(), kw


def _google_kind(url):
    """Google Docs/Sheets/Slides URL → ('doc'|'sheet'|'slides', id) หรือ None"""
    m = re.search(
        r"(?:docs|sheets|slides)\.google\.com/(document|spreadsheets|presentations)/d/([a-zA-Z0-9_-]+)",
        url or "",
    )
    if not m:
        return None
    kind = {"document": "doc", "spreadsheets": "sheet", "presentations": "slides"}[m.group(1)]
    return kind, m.group(2)


def _google_export_text(gkind, gid):
    """Download Google file via public export endpoint (docx/xlsx/pptx) → text
    (parse ด้วย library ในเครื่อง — ไม่เรียก external LLM)"""
    paths = {"doc": "document", "sheet": "spreadsheets", "slides": "presentations"}
    fmts = {"doc": "docx", "sheet": "xlsx", "slides": "pptx"}
    export = f"https://docs.google.com/{paths[gkind]}/d/{gid}/export?format={fmts[gkind]}"
    r = requests.get(export, timeout=60, headers={"User-Agent": "Mozilla/5.0 (SearchBook)"})
    if r.status_code != 200 or not r.content:
        raise ValueError(
            "ดึงไฟล์จาก Google ไม่ได้ — แชร์ไฟล์เป็น 'Anyone with the link' ก่อนแล้วลองใหม่"
        )
    raw = r.content
    if gkind == "doc":
        import docx as _docx

        d = _docx.Document(io.BytesIO(raw))
        parts = [p.text for p in d.paragraphs]
        for tb in d.tables:
            for row in tb.rows:
                parts.append(" | ".join(c.text.strip() for c in row.cells))
        text = "\n".join(x for x in parts if x.strip())
    elif gkind == "sheet":
        import openpyxl

        wb = openpyxl.load_workbook(io.BytesIO(raw), data_only=True)
        parts = []
        for ws in wb.worksheets:
            parts.append(f"# {ws.title}")
            for row in ws.iter_rows(values_only=True):
                if any(c is not None for c in row):
                    parts.append(" | ".join("" if c is None else str(c) for c in row))
        text = "\n".join(parts)
    else:
        from pptx import Presentation as _Prs

        prs = _Prs(io.BytesIO(raw))
        parts = []
        for i, sl in enumerate(prs.slides, 1):
            parts.append(f"--- Slide {i} ---")
            for sh in sl.shapes:
                if sh.has_text_frame:
                    for p in sh.text_frame.paragraphs:
                        t = "".join(run.text for run in p.runs).strip()
                        if t:
                            parts.append(t)
                elif sh.has_table:
                    for row in sh.table.rows:
                        parts.append(" | ".join(c.text.strip() for c in row.cells))
        text = "\n".join(parts)
    if not _has_meaningful_text(text):
        raise ValueError("ไฟล์ Google ไม่มีเนื้อหาที่อ่านได้")
    return text


def _yt_video_id(url):
    """ดึง video id จาก URL YouTube ทุกรูปแบบ (หรือ id เปล่า ๆ)"""
    url = (url or "").strip()
    m = re.fullmatch(r"[A-Za-z0-9_-]{11}", url)
    if m:
        return url
    q = urlparse(url).query
    vid = parse_qs(q).get("v", [""])[0]
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
        return vid
    m = re.search(
        r"(?:youtube\.com|youtu\.be|youtube-nocookie\.com)/(?:shorts/|embed/|live/|v/)?([A-Za-z0-9_-]{11})",
        url,
    )
    if m:
        return m.group(1)
    return None


def _fmt_ts(sec):
    sec = int(sec or 0)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _fetch_youtube(url, name=None):
    """ดึง transcript + metadata ของ vdo YouTube → (text, meta)  หรือ raise ValueError"""
    from youtube_transcript_api import (
        NoTranscriptFound,
        TranscriptsDisabled,
        VideoUnavailable,
        YouTubeTranscriptApi,
    )

    vid = _yt_video_id(url)
    if not vid:
        raise ValueError("ลิงก์ YouTube ไม่ถูกต้อง")
    watch = f"https://www.youtube.com/watch?v={vid}"

    try:
        api = YouTubeTranscriptApi()
        listing = api.list(vid)
    except VideoUnavailable:
        raise ValueError("ไม่พบวิดีโอ (อาจถูกลบหรือเป็นแบบ private)")
    except TranscriptsDisabled:
        raise ValueError("วิดีโอนี้ปิดคำบรรยาย (captions) ไว้")
    except Exception as e:
        raise ValueError(f"ดึงรายการคำบรรยายไม่ได้: {type(e).__name__}")

    transcripts = list(listing)
    if not transcripts:
        raise ValueError("วิดีโอนี้ไม่มีคำบรรยาย (captions) ให้ดึง")

    # ลำดับความสำคัญ: th (manual) → th (ทุกอัน) → en (manual) → en (auto) → manual แรก → auto แรก
    def score(t):
        base = t.language_code.split("-")[0]
        manual = 0 if not getattr(t, "is_generated", False) else 1
        if base == "th":
            return (0 if manual == 0 else 1, 0)
        if base == "en":
            return (1, 0 if manual == 0 else 1)
        return (2 if manual == 0 else 3, 0)

    transcripts.sort(key=score)
    first_err = None
    for t in transcripts:
        try:
            fetched = api.fetch(vid, languages=[t.language_code])
            break
        except Exception as e:
            first_err = e
            continue
    else:
        raise ValueError(
            "ดึงคำบรรยายไม่ได้ (อาจโดน YouTube บล็อกชั่วคราว ลองใหม่ภายหลัง) "
            f"— {type(first_err).__name__}"
        )

    # metadata จาก oembed (ไม่ต้องใช้ API key)
    title, channel = None, None
    try:
        r = requests.get(
            "https://www.youtube.com/oembed",
            params={"url": watch, "format": "json"},
            timeout=15,
        )
        r.raise_for_status()
        meta = r.json()
        title = meta.get("title")
        channel = meta.get("author_name")
    except Exception:
        pass

    lines = []
    for sn in fetched:
        txt = (sn.text or "").strip()
        if not txt:
            continue
        lines.append(f"[{_fmt_ts(sn.start)}] {txt}")
    if not lines:
        raise ValueError("คำบรรยายว่างเปล่า")
    header = f"# {title or vid}"
    if channel:
        header += f"\nช่อง: {channel}"
    header += f"\nURL: {watch}"
    lang = fetched.language_code or ""
    kind = "auto-generated" if getattr(fetched, "is_generated", False) else "manual"
    header += f"\nคำบรรยาย: {lang} ({kind})\n"
    text = header + "\n".join(lines)
    meta_out = {
        "name": (name or title or f"YouTube {vid}"),
        "url": watch,
        "video_id": vid,
        "channel": channel,
        "lang": lang,
        "generated": bool(getattr(fetched, "is_generated", False)),
    }
    return text, meta_out


# ---------------- API: sources ----------------


@app.get("/api/sources")
def api_list_sources():
    """List sources + flag unreadable (url/pdf/image ที่ extract ไม่ได้ตัวอักษรจริงพอ)"""
    srcs = _load_sources()
    out = []
    for s in srcs:
        s2 = dict(s)
        if s.get("type") in ("url", "pdf", "image"):
            txt = _read_source_text(s["id"])
            s2["unreadable"] = (txt is None) or (not _has_meaningful_text(txt))
        else:
            s2["unreadable"] = False
        out.append(s2)
    return jsonify({"sources": out})


@app.post("/api/sources")
def api_add_source():
    name = None
    text = None
    stype = None
    url = None
    auto_flag = False  # r1: auto-refresh รายชั่วโมง (เฉพาะ url)
    _pending_image = None  # (raw_bytes, ext) สำหรับรูป — บันทึกลง disk หลังได้ sid
    _pending_audio = None  # (raw_bytes, ext, duration) สำหรับเสียง — บันทึกลง disk หลังได้ sid

    if request.content_type and request.content_type.startswith("multipart/form-data"):
        f = request.files.get("file")
        if not f:
            return jsonify({"error": "ไม่พบไฟล์"}), 400
        name = (request.form.get("name") or "").strip() or f.filename
        ext = Path(f.filename).suffix.lower()
        if ext in ALLOWED_IMAGE_TYPES:
            # รูปภาพ → วิเคราะห์ด้วย vision model (local) → เก็บเป็นข้อความ
            raw = f.read()
            model = (request.form.get("model") or "").strip() or LM_STUDIO_MODEL
            try:
                text, _kw = _analyze_image(raw, f.filename or "image", model)
            except ValueError as e:
                return jsonify({"error": str(e)}), 400
            except Exception as e:
                return jsonify({"error": f"ประมวลผลรูปไม่ได้: {type(e).__name__}"}), 500
            stype = "image"
            # สร้าง sid ก่อน เพื่อบันทึกรูป (sid ยังสร้างด้านล่าง — เก็บ raw ไว้ก่อน)
            _pending_image = raw, ext
        elif ext in ALLOWED_AUDIO_TYPES:
            # ไฟล์เสียง/วิดีโอ → ถอดเสียงด้วย faster-whisper (local) → เก็บเป็นข้อความ [mm:ss]
            raw = f.read()
            try:
                text, dur = _transcribe_audio(raw, f.filename or "audio")
            except ValueError as e:
                return jsonify({"error": str(e)}), 400
            except Exception as e:
                err = str(e).strip()
                return jsonify({"error": f"ถอดเสียงไม่ได้: {err or type(e).__name__}"}), 500
            stype = "audio"
            _pending_audio = raw, ext, dur
        else:
            ext_f = Path(f.filename or "").suffix.lower()
            if ext_f == ".pdf":
                # PDF: ดึง text layer ก่อน — ถ้าภาพล้วน/สแกน → vision fallback (local)
                raw_file = f.read()
                try:
                    text = _pdf_extract_text(raw_file)
                except Exception as e:
                    return jsonify({"error": f"อ่าน PDF ไม่ได้: {type(e).__name__}"}), 400
                if not _has_meaningful_text(text):
                    try:
                        text = _pdf_vision_text(raw_file, f.filename or "document.pdf", LM_STUDIO_MODEL)
                    except ValueError as e:
                        return jsonify({"error": str(e)}), 400
                stype = "pdf"
            else:
                try:
                    text = _extract_from_file(f)
                    stype = ext_f.lstrip(".") or "txt"
                except ValueError as e:
                    return jsonify({"error": str(e)}), 400
            if stype == "html":
                text = _html_to_text(text)
            _pending_image = None
    else:
        body = request.get_json(silent=True) or {}
        if body.get("kind") == "url":
            url = (body.get("url") or "").strip()
            if not url:
                return jsonify({"error": "กรุณาใส่ URL"}), 400
            auto_flag = bool(body.get("auto"))  # r1: auto-refresh รายชั่วโมง
            if not url.startswith("http"):
                url = "https://" + url
            name = (body.get("name") or "").strip() or None
            if re.search(r"drive\.google\.com/", url):
                return jsonify({
                    "error": "ลิงก์นี้คือ Google Drive — กรุณาวางลิงก์ไฟล์ Google Docs/Sheets/Slides ตัวเดียว (เปิดไฟล์แล้ว Copy link) ไม่ใช่ลิงก์โฟลเดอร์"
                }), 400
            gk = _google_kind(url)
            if gk:
                try:
                    text = _google_export_text(gk[0], gk[1])
                except ValueError as e:
                    return jsonify({"error": str(e)}), 400
                except Exception as e:
                    return jsonify({"error": f"อ่านไฟล์ Google ไม่ได้: {type(e).__name__}"}), 400
                name = name or ({"doc": "Google Doc", "sheet": "Google Sheet", "slides": "Google Slides"}[gk[0]] + " " + gk[1][:8])
                stype = "url"
            else:
                try:
                    r = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0 (SearchBook)"})
                    r.raise_for_status()
                except Exception as e:
                    return jsonify({"error": f"ดึง URL ไม่ได้: {e}"}), 502
                ctype = (r.headers.get("Content-Type") or "").lower()
                if "pdf" in ctype:
                    try:
                        text = _pdf_extract_text(r.content)
                    except Exception as e:
                        return jsonify({"error": f"อ่าน PDF ไม่ได้: {type(e).__name__}"}), 400
                    name = name or (url.split("/")[-1].split("?")[0] or urlparse(url).netloc)
                    if not _has_meaningful_text(text):
                        try:
                            text = _pdf_vision_text(r.content, name, LM_STUDIO_MODEL)
                        except ValueError as e:
                            return jsonify({"error": str(e)}), 400
                elif "html" in ctype or r.text[:200].lstrip().lower().startswith(("<!doctype", "<html")):
                    soup = BeautifulSoup(r.text, "html.parser")
                    for tag in soup(["script", "style", "nav", "footer", "aside", "form", "noscript", "header"]):
                        tag.decompose()
                    title = soup.title.get_text(strip=True) if soup.title else ""
                    text = re.sub(r"\n{3,}", "\n\n", soup.get_text("\n"))
                    name = name or title or urlparse(url).netloc
                else:
                    text = r.text
                    name = name or urlparse(url).path.split("/")[-1] or urlparse(url).netloc
                stype = "url"
        elif body.get("kind") == "youtube":
            url = (body.get("url") or "").strip()
            if not url:
                return jsonify({"error": "กรุณาใส่ลิงก์ YouTube"}), 400
            if not url.startswith("http"):
                url = "https://" + url
            name = (body.get("name") or "").strip() or None
            try:
                text, ymeta = _fetch_youtube(url, name)
            except ValueError as e:
                return jsonify({"error": str(e)}), 400
            stype = "youtube"
            name = ymeta["name"]
        elif body.get("kind") == "text":
            text = body.get("text") or ""
            name = (body.get("name") or "").strip() or "ข้อความ"
            if not text.strip():
                return jsonify({"error": "ข้อความว่างเปล่า"}), 400
            stype = "text"
        else:
            return jsonify({"error": "รูปแบบไม่ถูกต้อง"}), 400

    text = re.sub(r"\n{3,}", "\n\n", text or "").strip()
    if not text:
        return jsonify({"error": "อ่านเนื้อหาไม่ได้ (ไฟล์อาจว่างเปล่า หรือ PDF เป็นภาพล้วน)"}), 400

    sid = uuid.uuid4().hex[:10]
    src = {
        "id": sid,
        "name": name,
        "type": stype,
        "url": url,
        "chars": len(text),
        "added_at": time.strftime("%Y-%m-%d %H:%M"),
    }
    # tags (FEAT 3) — รับจาก form หรือ JSON, ตัดเป็นรายการ string สั้น
    _tags_raw = request.form.get("tags") if request.files else (request.get_json(silent=True) or {}).get("tags")
    if not _tags_raw and request.files:
        _tags_raw = request.form.get("tags")
    _tag_list = []
    if isinstance(_tags_raw, str):
        _tag_list = [t.strip() for t in _tags_raw.split(",") if t.strip()][:8]
    elif isinstance(_tags_raw, list):
        _tag_list = [str(t).strip()[:24] for t in _tags_raw if str(t).strip()][:8]
    if _tag_list:
        src["tags"] = _tag_list
    if stype == "url" and auto_flag:
        src["auto"] = True  # r1: background thread จะดึงเนื้อหาใหม่ทุก 1 ชม.
    if stype == "image" and _pending_image:
        raw, ext = _pending_image
        (_images_dir() / f"{sid}{ext}").write_bytes(raw)
        src["image"] = f"/image/{sid}{ext}"
    if stype == "audio" and _pending_audio:
        raw, ext, dur = _pending_audio
        (_audio_dir() / f"{sid}{ext}").write_bytes(raw)
        src["audio"] = f"/audio/{sid}{ext}"
        src["duration"] = dur
    _source_text_path(sid).write_bytes(crypto_store.encrypt_content(text.encode("utf-8")))
    _chunk_path(sid).unlink(missing_ok=True)
    with _lock:
        srcs = _load_sources()
        srcs.append(src)
        _save_sources(srcs)
    # FEAT: auto-summary - background thread summarizes the new source (does not block upload)
    # toggle: settings.auto_summary (default True); short sources (<800 chars) are skipped
    if _load_settings().get("auto_summary", True) and len(text) >= AUTO_SUMMARY_MIN_CHARS:
        threading.Thread(
            target=_auto_summary_worker,
            args=(_active_pid(), sid, name, text),
            daemon=True,
        ).start()
    return jsonify({"source": src})


@app.delete("/api/sources/<sid>")
def api_delete_source(sid):
    with _lock:
        srcs = _load_sources()
        if not any(s["id"] == sid for s in srcs):
            return jsonify({"error": "ไม่พบแหล่งข้อมูล"}), 404
        _save_sources([s for s in srcs if s["id"] != sid])
    _source_text_path(sid).unlink(missing_ok=True)
    _chunk_path(sid).unlink(missing_ok=True)
    invalidate_embeddings(sid)
    for ext in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"):
        (_images_dir() / f"{sid}{ext}").unlink(missing_ok=True)
    for ext in (".mp3", ".m4a", ".wav", ".flac", ".ogg", ".opus", ".aac", ".wma", ".mp4", ".mov", ".webm"):
        (_audio_dir() / f"{sid}{ext}").unlink(missing_ok=True)
    return jsonify({"ok": True})


@app.patch("/api/sources/<sid>")
def api_update_source(sid):
    """แก้ไขแหล่งข้อมูล: name / tags / url (url เปลี่ยน → re-fetch + re-index อัตโนมัติ) /
    text (เฉพาะ type=text → เขียนใหม่ + re-index) — แล้วใช้งานต่อได้ทันที"""
    body = request.get_json(silent=True) or {}
    if not body:
        return jsonify({"error": "ไม่มีข้อมูลจะแก้ไข"}), 400
    with _lock:
        srcs = _load_sources()
        src = next((s for s in srcs if s["id"] == sid), None)
        if not src:
            return jsonify({"error": "ไม่พบแหล่งข้อมูล"}), 404
        refetched = False
        # 1) ชื่อ
        if "name" in body:
            nm = (body.get("name") or "").strip()
            if not nm:
                return jsonify({"error": "ชื่อไม่อาจว่าง"}), 400
            src["name"] = nm[:200]
        # 2) auto refresh (type=url) — toggle auto-refresh รายชั่วโมง
        if "auto" in body and src.get("type") == "url":
            if body.get("auto"):
                src["auto"] = True
            else:
                src.pop("auto", None)
        # 3) tags
        if "tags" in body:
            raw = body.get("tags")
            if isinstance(raw, str):
                tags = [t.strip() for t in raw.split(",") if t.strip()][:8]
            elif isinstance(raw, list):
                tags = [str(t).strip()[:24] for t in raw if str(t).strip()][:8]
            else:
                tags = []
            if tags:
                src["tags"] = tags
            else:
                src.pop("tags", None)
        # 4) URL (type=url) — เปลี่ยน URL → ดึงเนื้อหาใหม่ทั้งหมด (re-fetch + re-index)
        if "url" in body and src.get("type") == "url":
            url = (body.get("url") or "").strip()
            if not url:
                return jsonify({"error": "URL ไม่อาจว่าง"}), 400
            if not url.startswith("http"):
                url = "https://" + url
            old_url = src.get("url") or ""
            if url != old_url:
                src["url"] = url
                text, err = _refetch_url_source(src)
                if err is not None:
                    return jsonify({"error": "แก้ URL แล้วดึงเนื้อหาใหม่ไม่สำเร็จ: " + err}), 502
                src["chars"] = len(text)
                src["fetched_at"] = time.strftime("%Y-%m-%d %H:%M")
                _source_text_path(sid).write_bytes(
                    crypto_store.encrypt_content(text.encode("utf-8")))
                _chunk_path(sid).unlink(missing_ok=True)
                invalidate_embeddings(sid)
                refetched = True
        # 5) เนื้อหา (type=text) — เขียนใหม่ + re-index
        if "text" in body and src.get("type") == "text":
            text = (body.get("text") or "").strip()
            if not text:
                return jsonify({"error": "เนื้อหาไม่อาจว่าง"}), 400
            src["chars"] = len(text)
            _source_text_path(sid).write_bytes(
                crypto_store.encrypt_content(text.encode("utf-8")))
            _chunk_path(sid).unlink(missing_ok=True)
            invalidate_embeddings(sid)
        _save_sources(srcs)
    return jsonify({"ok": True, "source": src, "refetched": refetched})


@app.get("/image/<sid>")
def api_get_image(sid):
    """Serve the original image file for an image source."""
    p = _images_dir() / sid
    if p.exists():
        return send_file(p)
    for ext in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"):
        p = _images_dir() / f"{sid}{ext}"
        if p.exists():
            return send_file(p)
    return jsonify({"error": "ไม่พบรูป"}), 404


_AUDIO_EXTS = (".mp3", ".m4a", ".wav", ".flac", ".ogg", ".opus", ".aac", ".wma", ".mp4", ".mov", ".webm")


@app.get("/audio/<sid>")
def api_get_audio(sid):
    """Serve the original audio file for an audio source."""
    p = _audio_dir() / sid
    if p.exists():
        return send_file(p)
    for ext in _AUDIO_EXTS:
        p = _audio_dir() / f"{sid}{ext}"
        if p.exists():
            return send_file(p)
    return jsonify({"error": "ไม่พบไฟล์เสียง"}), 404


@app.get("/api/sources/<sid>/text")
def api_source_text(sid):
    text = _read_source_text(sid)
    if text is None:
        return jsonify({"error": "ไม่พบแหล่งข้อมูล"}), 404
    return jsonify({"text": text})


# ---------------- API: notes ----------------


def _load_notes():
    p = _notes_json()
    if p.exists():
        try:
            return json.loads(crypto_store.read_text_file(p))
        except Exception:
            return []
    return []


def _save_notes(notes):
    p = _notes_json()
    p.parent.mkdir(parents=True, exist_ok=True)
    crypto_store.write_text_file(
        p, json.dumps(notes, ensure_ascii=False, indent=2))


@app.get("/api/notes")
def api_list_notes():
    notes = _load_notes()
    notes.sort(key=lambda n: n.get("created_at", ""), reverse=True)
    return jsonify({"notes": notes})


@app.post("/api/notes")
def api_add_note():
    body = request.get_json(silent=True) or {}
    content = (body.get("content") or "").strip()
    if not content:
        return jsonify({"error": "เนื้อหาว่างเปล่า"}), 400
    title = (body.get("title") or "").strip() or content.replace("\n", " ")[:50]
    nid = uuid.uuid4().hex[:10]
    note = {
        "id": nid,
        "title": title,
        "content": content,
        "created_at": time.strftime("%Y-%m-%d %H:%M"),
    }
    with _lock:
        notes = _load_notes()
        notes.append(note)
        _save_notes(notes)
    return jsonify({"note": note})


@app.put("/api/notes/<nid>")
def api_update_note(nid):
    body = request.get_json(silent=True) or {}
    with _lock:
        notes = _load_notes()
        note = next((n for n in notes if n["id"] == nid), None)
        if note is None:
            return jsonify({"error": "ไม่พบ note"}), 404
        if (body.get("title") or "").strip():
            note["title"] = body["title"].strip()
        if (body.get("content") or "").strip():
            note["content"] = body["content"].strip()
        _save_notes(notes)
        return jsonify({"note": note})


@app.delete("/api/notes/<nid>")
def api_delete_note(nid):
    with _lock:
        notes = _load_notes()
        _save_notes([n for n in notes if n["id"] != nid])
    return jsonify({"ok": True})


# ---------------- API: chat history (persistence ต่อโปรเจค — chat.json ในโฟลเดอร์โปรเจค) ----------------


def _chat_json(pid=None):
    return _proj_root(pid if pid else _active_pid()) / "chat.json"


def _load_chat(pid=None):
    try:
        v = json.loads(crypto_store.read_text_file(_chat_json(pid)))
        if isinstance(v, list):
            return [m for m in v if isinstance(m, dict) and m.get("role") in ("user", "assistant")]
    except Exception:
        pass
    return []


def _save_chat(msgs, pid=None):
    f = _chat_json(pid)
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name("chat.json.tmp")
    tmp.write_bytes(crypto_store.encrypt_content(
        json.dumps(msgs, ensure_ascii=False).encode("utf-8")))
    tmp.replace(f)


@app.get("/api/chat/history")
def api_get_chat_history():
    """Chat history. ?pid=<project_id> reads another project's chat (for cross-project
    search); without it the active project's history is returned (back-compat)."""
    pid = (request.args.get("pid") or "").strip()
    if pid and not _proj_root(pid).exists():
        return jsonify({"error": "ไม่พบโปรเจค"}), 404
    return jsonify({"messages": _load_chat(pid or None), "pid": pid or _active_pid()})


@app.post("/api/chat/history")
def api_save_chat_history():
    body = request.get_json(silent=True) or {}
    msgs = body.get("messages")
    if not isinstance(msgs, list):
        return jsonify({"error": "messages ต้องเป็น array"}), 400
    clean = []
    for m in msgs[:200]:
        if not isinstance(m, dict):
            continue
        role = m.get("role") if m.get("role") in ("user", "assistant") else "user"
        entry = {
            "role": role,
            "content": str(m.get("content") or "")[:20000],
        }
        if isinstance(m.get("cites"), list):
            entry["cites"] = m["cites"][:20]
        # pinned (bool) — คำตอบที่ผู้ใช้ติดดาว/ปักหมุดเป็น "สำคัญ"
        if m.get("pinned") is True:
            entry["pinned"] = True
        # id (stable, client-generated) — key คงที่สำหรับระบบปักหมุด
        mid = m.get("id")
        if isinstance(mid, str) and 0 < len(mid) <= 64:
            entry["id"] = mid
        # ts (epoch ms) — เวลาที่ถาม/ตอบจริง เก็บไว้ให้ระบบ search ตามวันที่ได้
        ts = m.get("ts")
        if isinstance(ts, (int, float)) and ts > 0:
            entry["ts"] = int(ts)
        clean.append(entry)
    with _lock:
        _save_chat(clean)
    return jsonify({"ok": True, "count": len(clean)})


@app.delete("/api/chat/history")
def api_clear_chat_history():
    with _lock:
        _save_chat([])
    return jsonify({"ok": True})


@app.get("/api/digest")
def api_digest():
    """Digest ของวันปัจจุบัน (per โปรเจคที่ active) — สำหรับสรุป daily + cron:
    จำนวนคำถาม/คำตอบวันนี้ + คำถามล่าสุด + แหล่งข้อมูลที่เพิ่มวันนี้.
    ใช้ ?pid=<project_id> เพื่อดูโปรเจคอื่น (read-only).
    """
    pid = (request.args.get("pid") or "").strip()
    if pid and not _proj_root(pid).exists():
        return jsonify({"error": "ไม่พบโปรเจค"}), 404
    pid = pid or _active_pid()
    root = _proj_root(pid)
    # ?date=YYYY-MM-DD — digest of a specific day (default: today).
    # Used by the 9 AM cron to report *yesterday's* activity.
    day = (request.args.get("date") or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        day = time.strftime("%Y-%m-%d")
    start_ms = int(time.mktime(time.strptime(day, "%Y-%m-%d")) * 1000)

    msgs = _load_chat(pid)
    todays = [m for m in msgs if isinstance(m.get("ts"), (int, float)) and start_ms <= m["ts"] < start_ms + 86400000]
    questions = [m for m in todays if m.get("role") == "user"]
    answers = [m for m in todays if m.get("role") == "assistant"]

    new_sources = []
    sf = root / "sources.json"
    if sf.exists():
        try:
            for s in json.loads(crypto_store.read_text_file(sf)):
                if isinstance(s, dict) and str(s.get("added_at") or "").startswith(day):
                    new_sources.append({
                        "id": s.get("id"), "name": s.get("name"),
                        "type": s.get("type"), "added_at": s.get("added_at"),
                    })
        except Exception:
            new_sources = []

    return jsonify({
        "pid": pid,
        "date": day,
        "n_questions": len(questions),
        "n_answers": len(answers),
        "n_new_sources": len(new_sources),
        "questions": [{"ts": m.get("ts"), "content": (m.get("content") or "")[:500]} for m in questions[-20:]],
        "new_sources": new_sources,
    })


@app.get("/api/chat/export")
def api_chat_export():
    """ส่งออก chat ของโปรเจคนี้เป็น markdown (md / txt)"""
    fmt = (request.args.get("format") or "md").lower()
    if fmt not in ("md", "txt"):
        return jsonify({"error": "รูปแบบไม่รองรับ (md/txt)"}), 400
    msgs = _load_chat()
    if not msgs:
        return jsonify({"error": "ยังไม่มีบทสนทนาให้ export"}), 404
    # ชื่อโปรเจค (สำหรับหัวเรื่อง)
    pname = "โปรเจค"
    try:
        for p in _load_projects():
            if p.get("id") == _active_pid():
                pname = p.get("name") or pname
                break
    except Exception:
        pass
    stamp = time.strftime("%Y-%m-%d_%H%M")
    # แยกคำตอบที่ติดดาว (⭐) ไว้ส่วนต้นไฟล์ — "เรื่องสำคัญ" หาอ่านง่าย
    pinned = [m for m in msgs if m.get("pinned") is True]

    def _when(m):
        if isinstance(m.get("ts"), (int, float)) and m["ts"] > 0:
            return " · " + time.strftime("%d/%m/%Y %H:%M", time.localtime(m["ts"] / 1000.0))
        return ""

    if fmt == "md":
        parts = [f"# SearchBook — Chat: {pname}\n\n_Exported: {stamp}_\n"]
        if pinned:
            parts.append(f"## ⭐ คำตอบสำคัญ ({len(pinned)})\n")
            for m in pinned:
                when = _when(m)
                parts.append(f"\n### 🤖 AI{when}\n\n{m.get('content', '')}\n")
                cites = m.get("cites")
                if isinstance(cites, list) and cites:
                    parts.append("\n> อ้างอิง: " + ", ".join(f"[{c}]" for c in cites) + "\n")
            parts.append("\n---\n")
        parts.append("\n## บทสนทนาทั้งหมด\n")
        for m in msgs:
            who = "🙋 คุณ" if m.get("role") == "user" else "🤖 AI"
            star = " ⭐" if m.get("pinned") is True else ""
            when = _when(m)
            parts.append(f"\n### {who}{star}{when}\n\n{m.get('content', '')}\n")
            cites = m.get("cites")
            if isinstance(cites, list) and cites:
                parts.append("\n> อ้างอิง: " + ", ".join(f"[{c}]" for c in cites) + "\n")
        content = "\n".join(parts)
        mime, ext = "text/markdown", "md"
    else:
        parts = [f"SearchBook — Chat: {pname}  ({stamp})", "=" * 50]
        if pinned:
            parts.append(f"\n===== ⭐ คำตอบสำคัญ ({len(pinned)}) =====")
            for m in pinned:
                when = _when(m)
                parts.append(f"\n----- 🤖 AI{when} -----\n{m.get('content', '')}\n")
            parts.append("\n" + "=" * 50)
        for m in msgs:
            who = "คุณ" if m.get("role") == "user" else "AI"
            star = " ⭐" if m.get("pinned") is True else ""
            when = _when(m)
            parts.append(f"\n----- {who}{star}{when} -----\n{m.get('content', '')}\n")
        content = "\n".join(parts)
        mime, ext = "text/plain", "txt"
    safe = re.sub(r"[^\w\-]+", "-", pname)[:40].strip("-") or "chat"
    return Response(
        content,
        mimetype=mime + "; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="searchbook-{safe}-{stamp}.{ext}"'},
    )


# ---------------- API: search ----------------


@app.get("/api/search")
def api_search():
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify({"results": [], "semantic": False})
    source_filter = request.args.get("source_id")
    mode = (request.args.get("mode") or "hybrid").lower()
    all_projects = request.args.get("all_projects") in ("1", "true", "yes")
    term_weights = build_terms(q)
    if not term_weights:
        return jsonify({"results": [], "semantic": False})
    # ---- semantic (vector) score — query vector (1 ตัวต่อ search) + cache ของแต่ละ source ----
    q_vec = None
    if mode != "bm25":
        try:
            q_vec = _embed_batch([q[:800]])[0]
        except Exception:
            q_vec = None  # embed model ไม่พร้อม → keyword only
    # Build the set of (pid, project_name, sources) to search.
    # Active-only (default) → just the active project (uses its cache-writing path).
    # All-projects → every registered project, read-only for the non-active ones.
    active = _active_pid()
    if all_projects:
        targets = [(p["id"], p.get("name", p["id"]), _load_sources_for(p["id"])) for p in _load_projects()]
    else:
        pname = next((p.get("name", p["id"]) for p in _load_projects() if p["id"] == active), active)
        targets = [(active, pname, _load_sources())]
    results = []
    semantic_used = False
    for pid, pname, srcs in targets:
        is_active = pid == active
        for src in srcs:
            if source_filter and src["id"] != source_filter:
                continue
            # 1) keyword (BM25-ish)
            chunks = get_chunks(src["id"]) if is_active else _chunks_for(pid, src["id"])
            for ch in chunks:
                s = score_chunk(term_weights, ch["text"])
                if s > 0:
                    results.append(
                        {
                            "project_id": pid,
                            "project_name": pname,
                            "source_id": src["id"],
                            "source_name": src["name"],
                            "source_type": src["type"],
                            "start": ch["start"],
                            "end": ch["end"],
                            "score": s,
                            "snippet": _snippet(ch["text"], term_weights),
                        }
                    )
            # 2) semantic — cosine ระหว่าง query vector กับ chunk vectors
            if is_active:
                idx = ensure_embeddings(src["id"])
            else:
                idx = _embeds_for(pid, src["id"])
            if idx and q_vec is not None:
                semantic_used = True
                for it in idx:
                    c = _cosine(q_vec, it["vec"])
                    if c > 0.35:
                        results.append(
                            {
                                "project_id": pid,
                                "project_name": pname,
                                "source_id": src["id"],
                                "source_name": src["name"],
                                "source_type": src["type"],
                                "start": it["start"],
                                "end": it["end"],
                                "score": 1000 + c * 100,  # semantic hits ลอยขึ้นกลุ่มบน
                                "snippet": _snippet(
                                    chunks[[x["start"] for x in idx].index(it["start"])]["text"],
                                    term_weights,
                                ),
                                "semantic": True,
                            }
                        )
    if q_vec is not None:
        semantic_used = any(r.get("semantic") for r in results)
    results.sort(key=lambda r: -r["score"])
    # dedupe: chunk เดียวกันจาก keyword+semantic → เก็บตัวที่ score สูง
    seen = set()
    out = []
    for r in results:
        k = (r["project_id"], r["source_id"], r["start"])
        if k in seen:
            continue
        seen.add(k)
        out.append(r)
    return jsonify({"results": out[:50], "semantic": semantic_used})


# ---------------- API: LM Studio ----------------


@app.get("/api/models")
def api_models():
    try:
        r = requests.get(LM_STUDIO_URL + "/models", timeout=4)
        r.raise_for_status()
        all_models = [m["id"] for m in r.json().get("data", [])]
        # embed model ไม่ใช้ chat → กรองออกจาก list ที่ UI เลือก (เก็บไว้ให้ semantic search)
        models = [m for m in all_models if m != EMBED_MODEL]
        if EMBED_MODEL in all_models and EMBED_MODEL not in models:
            models.append(EMBED_MODEL)  # ย้ายไปท้าย list (fallback ถ้า user อยากเห็น)
        return jsonify(
            {
                "up": True,
                "models": models,
                "default": LM_STUDIO_MODEL,
                "embed": EMBED_MODEL,
                "url": LM_STUDIO_URL,
            }
        )
    except Exception:
        return jsonify(
            {
                "up": False,
                "models": [],
                "default": LM_STUDIO_MODEL,
                "embed": EMBED_MODEL,
                "url": LM_STUDIO_URL,
            }
        )


@app.get("/api/status")
def api_status():
    try:
        r = requests.get(LM_STUDIO_URL + "/models", timeout=3)
        r.raise_for_status()
        n = len(r.json().get("data", []))
        return jsonify({"up": True, "models": n, "url": LM_STUDIO_URL})
    except Exception:
        return jsonify({"up": False, "models": 0, "url": LM_STUDIO_URL})


@app.get("/api/lm/status")
def api_lm_status():
    """สถานะ LM Studio: server up/down + model ที่ load อยู่ (lms ps --json)"""
    up = _lm_server_up()
    loaded = _lm_loaded_models() if up else []
    return jsonify(
        {
            "up": up,
            "loaded": [{"model": m, "status": s, "vision": v} for m, s, v in loaded],
            "default": LM_STUDIO_MODEL,
            "url": LM_STUDIO_URL,
            "auto_refresh": {
                "interval": _settings_refresh_interval(),
                "last_ts": _AUTO_REFRESH_LAST["ts"],
                "last_changed": _AUTO_REFRESH_LAST["changed"],
            },
        }
    )


@app.post("/api/lm/start")
def api_lm_start():
    """เปิด server LM Studio ผ่าน lms CLI (idempotent — safe กดซ้ำ)"""
    t0 = time.time()
    res = _lm_start_server()
    up = _lm_server_up()
    return jsonify(
        {
            "ok": res["ok"] or up,
            "up": up,
            "elapsed": round(time.time() - t0, 2),
            "stdout": res["stdout"],
            "stderr": res["stderr"] if not up else "",
        }
    )


@app.post("/api/lm/open")
def api_lm_open():
    """เปิดแอป LM Studio (GUI) — เผื่อ user อยากจัดการ model เอง"""
    import subprocess

    try:
        r = subprocess.run(["open", "-a", "LM Studio"], capture_output=True, text=True, timeout=15)
        return jsonify({"ok": r.returncode == 0, "stderr": (r.stderr or "")[:200]})
    except Exception as e:
        return jsonify({"ok": False, "stderr": str(e)[:200]}), 500


def llm_stream(messages, model, temperature=0.4, max_tokens=4000):
    """Stream (content, reasoning) tuples from LM Studio.

    thinking models (qwen3.x) emit `reasoning_content` deltas for a long time
    before any `content` — old code dropped them, so the UI showed nothing for
    30–120s and the frontend watchdog aborted the stream (looked like "can't
    connect"). Forward reasoning as its own channel so the UI can show progress.
    """
    url = LM_STUDIO_URL + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {LM_STUDIO_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "messages": messages,
        "stream": True,
        "temperature": temperature,
        "max_tokens": max_tokens,
        # thinking models (qwen3.x) — ปิด thinking ให้ตอบตรงๆ ไม่เปลือง token
        "chat_template_kwargs": {"enable_thinking": False},
        # NOTE: these LM Studio builds IGNORE enable_thinking=false (verified
        # 2026-08-27) - thinking then eats the whole max_tokens budget and the
        # answer comes back empty (finish_reason=length). reasoning_effort=none
        # is the only switch they actually honor.
        "reasoning_effort": "none",
    }
    with requests.post(url, headers=headers, json=payload, stream=True, timeout=(10, 600)) as r:
        r.raise_for_status()
        for line in r.iter_lines():
            if not line:
                continue
            s = line.decode("utf-8", errors="replace")
            if not s.startswith("data:"):
                continue
            data = s[5:].strip()
            if data == "[DONE]":
                break
            try:
                obj = json.loads(data)
            except Exception:
                continue
            try:
                delta = obj["choices"][0]["delta"]
            except Exception:
                continue
            content = delta.get("content")
            reasoning = delta.get("reasoning_content") or ""
            if content or reasoning:
                yield content or "", reasoning


# ---------------- API: chat (SSE) ----------------

SYSTEM_PROMPT = (
    "คุณคือ SearchBook ผู้ช่วยค้นคว้าข้อมูลจากเอกสารของผู้ใช้ "
    "ตอบคำถามโดยอิงจากเนื้อหาแหล่งข้อมูลที่แนบมาเท่านั้น หากไม่มีข้อมูลให้บอกว่าไม่พบในแหล่งข้อมูล "
    "ใส่การอ้างอิงในคำตอบเป็น [1] [2] ตามลำดับแหล่งข้อมูลที่แนบมา "
    "ตอบเป็นภาษาเดียวกับที่ผู้ใช้ถาม (ถ้าผู้ใช้ถามภาษาไทย ให้ตอบภาษาไทย) "
    "ใช้ Markdown ย่อๆ ได้ (ตัวหนา, รายการ)"
)


def _build_rag_context(message, limit=MAX_CTX_CHARS, top_k=TOP_K, source_ids=None):
    term_weights = build_terms(message)
    scope = set(source_ids) if source_ids else None
    def in_scope(sid):
        return scope is None or sid in scope
    scored = []
    if term_weights:
        for src in _load_sources():
            if not in_scope(src["id"]):
                continue
            for ch in get_chunks(src["id"]):
                s = score_chunk(term_weights, ch["text"])
                if s > 0:
                    scored.append((s, src, ch))
    scored.sort(key=lambda x: -x[0])
    picked = []
    total = 0
    for s, src, ch in scored:
        if total > limit:
            break
        picked.append((src, ch))
        total += len(ch["text"])
    # fallback: query ไม่ตรงภาษา (เช่น ถามไทย vs แหล่งอังกฤษ) → ใช้เต็มของแหล่งที่เลือก
    if not picked and scope:
        for src in _load_sources():
            if not in_scope(src["id"]) or total > limit:
                continue
            full = _read_source_text(src["id"])
            if not full:
                continue
            if len(full) > limit - total:
                full = full[: max(0, limit - total)]
            picked.append((src, {"start": 0, "end": len(full), "text": full}))
            total += len(full)
    cites = []
    parts = []
    for i, (src, ch) in enumerate(picked, 1):
        cites.append(
            {
                "n": i,
                "source_id": src["id"],
                "name": src["name"],
                "start": ch["start"],
                "end": ch["end"],
            }
        )
        parts.append(f"[{i}] (แหล่งข้อมูล: {src['name']})\n{ch['text']}")
    return "\n\n".join(parts), cites


@app.post("/api/chat/stream")
def api_chat_stream():
    body = request.get_json(silent=True) or {}
    message = (body.get("message") or "").strip()
    mode = body.get("mode") or "chat"
    if not message and mode != "summarize":
        return jsonify({"error": "ข้อความว่างเปล่า"}), 400
    model = body.get("model") or LM_STUDIO_MODEL
    history = [
        {"role": m.get("role"), "content": m.get("content", "")}
        for m in (body.get("history") or [])[-10:]
        if m.get("role") in ("user", "assistant")
    ]

    if mode == "summarize":
        sid = body.get("source_id") or ""
        full = _read_source_text(sid) if sid else None
        if full is None:
            return jsonify({"error": "ไม่พบแหล่งข้อมูล"}), 404
        src = next((s for s in _load_sources() if s["id"] == sid), {})
        orig_len = len(full)
        text = full
        if len(text) > SUMMARY_MAX_CHARS:
            third = SUMMARY_MAX_CHARS // 3
            mid = len(text) // 2
            text = (
                text[:third]
                + "\n\n[…ตัดช่วงกลาง…]…\n\n"
                + text[mid - third // 2 : mid + third // 2]
                + "\n\n[…ตัดช่วงกลาง…]…\n\n"
                + text[-third:]
            )
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT + " หน้าที่ตอนนี้: สรุปแหล่งข้อมูล"},
            {
                "role": "user",
                "content": (
                    f"สรุปแหล่งข้อมูล «{src.get('name', sid)}» ให้กระชับเป็นภาษาไทย "
                    f"พร้อมหัวข้อหลัก 3-5 ข้อ:\n\n{text}"
                ),
            },
        ]
        cites = [
            {
                "n": 1,
                "source_id": sid,
                "name": src.get("name", sid),
                "start": 0,
                "end": orig_len,
            }
        ]
    else:
        _sids = [s for s in (body.get("source_ids") or []) if s]
        if not _sids and body.get("source_id"):
            _sids = [body["source_id"]]
        sids = [s for s in _sids if s]
        ctx, cites = _build_rag_context(message, source_ids=sids or None)
        if ctx:
            sysp = SYSTEM_PROMPT + f"\n\n## แหล่งข้อมูลที่เกี่ยวข้อง\n\n{ctx}"
        elif sids:
            sysp = SYSTEM_PROMPT + "\n\n(ไม่มีข้อมูลจากแหล่งที่เลือก — ตอบตามความรู้ทั่วไป และแจ้งผู้ใช้ว่าแหล่งที่เลือกไม่มีเนื้อหาที่เกี่ยวข้อง)"
        else:
            sysp = SYSTEM_PROMPT + "\n\n(ตอนนี้ยังไม่มีแหล่งข้อมูล — ให้ผู้ใช้เพิ่มแหล่งข้อมูลก่อน)"
        messages = [{"role": "system", "content": sysp}]
        messages.extend(history)
        messages.append({"role": "user", "content": message})

    def gen():
        try:
            for content, reasoning in llm_stream(messages, model):
                if content:
                    yield "data: " + json.dumps({"t": content}, ensure_ascii=False) + "\n\n"
                if reasoning:
                    # thinking progress — UI แสดง "กำลังคิด…" ไม่ให้ค้างเงียบ (ดูเป็นต่อไม่ได้)
                    yield "data: " + json.dumps({"r": reasoning}, ensure_ascii=False) + "\n\n"
            yield "data: " + json.dumps({"done": True, "cites": cites}, ensure_ascii=False) + "\n\n"
        except requests.exceptions.ConnectionError:
            yield (
                "data: "
                + json.dumps(
                    {
                        "error": "ต่อ LM Studio ไม่ได้ — เปิด LM Studio และเปิด Server (ใช้ port ใน .env) ก่อน"
                    },
                    ensure_ascii=False,
                )
                + "\n\n"
            )
        except Exception as e:
            yield "data: " + json.dumps({"error": f"เกิดข้อผิดพลาด: {e}"}, ensure_ascii=False) + "\n\n"

    resp = Response(stream_with_context(gen()), mimetype="text/event-stream")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


# ---------------- API: อัปรูป → ถาม AI เปรียบเทียบฐานข้อมูล ----------------


def _refetch_url_source(src):
    """ดึงเนื้อหาจาก URL ของ source → (text, err): text=None = ล้มเหลว (err = ข้อความ).
    ใช้ซ้ำใน endpoint refetch แบบ manual + background thread auto-refresh รายชั่วโมง."""
    url = (src.get("url") or "").strip()
    if not url:
        return None, "แหล่งข้อมูลนี้ไม่มี URL (เป็นไฟล์ในเครื่อง)"
    if not url.startswith("http"):
        url = "https://" + url
    try:
        gk = _google_kind(url)
        if gk:
            text = _google_export_text(gk[0], gk[1])
        else:
            if re.search(r"icloud\.com/", url):
                return None, "ลิงก์ iCloud ต้องล็อกอิน — เซฟไฟล์ลงเครื่องแล้วอัปเป็นไฟล์แทน"
            r = requests.get(url, timeout=60, headers={"User-Agent": "Mozilla/5.0 (SearchBook)"})
            ctype = (r.headers.get("Content-Type") or "").lower()
            if "pdf" in ctype:
                text = _pdf_extract_text(r.content)
                if not _has_meaningful_text(text):
                    text = _pdf_vision_text(r.content, src.get("name") or "PDF", LM_STUDIO_MODEL)
            elif "html" in ctype or (r.text or "")[:200].lstrip().lower().startswith(("<!doctype", "<html")):
                soup = BeautifulSoup(r.text, "html.parser")
                for tag in soup(["script", "style", "nav", "footer", "aside", "form", "noscript", "header"]):
                    tag.decompose()
                text = re.sub(r"\n{3,}", "\n\n", soup.get_text("\n"))
                if not _has_meaningful_text(text):
                    return None, "หน้าเว็บนี้ต้องล็อกอิน หรือไม่มีเนื้อหาที่อ่านได้ — แชร์ลิงก์แบบสาธารณะแล้วลองใหม่"
            else:
                text = r.text
    except ValueError as e:
        return None, str(e)
    except Exception as e:
        return None, f"ดึง URL ไม่ได้: {e}"
    text = re.sub(r"\n{3,}", "\n\n", text or "").strip()
    if not _has_meaningful_text(text):
        return None, "เนื้อหาที่อ่านได้น้อยเกินไป (อาจเป็นหน้า login) — แชร์ลิงก์แบบสาธารณะแล้วลองใหม่"
    return text, None


@app.post("/api/sources/<sid>/refetch")
def api_refetch_source(sid):
    """ดึงเนื้อหาจาก URL ของ source นี้ใหม่ — ใช้เมื่อเก็บตอนแรกได้หน้า login/ว่าง"""
    with _lock:
        srcs = _load_sources()
        src = next((s for s in srcs if s["id"] == sid), None)
        if not src:
            return jsonify({"error": "ไม่พบแหล่งข้อมูลนี้"}), 404
        text, err = _refetch_url_source(src)
        if err is not None:
            return jsonify({"error": err}), (502 if err.startswith("ดึง URL ไม่ได้") else 400)
        src["chars"] = len(text)
        src["fetched_at"] = time.strftime("%Y-%m-%d %H:%M")
        _source_text_path(sid).write_bytes(crypto_store.encrypt_content(text.encode("utf-8")))
        _chunk_path(sid).unlink(missing_ok=True)
        invalidate_embeddings(sid)
        _save_sources(srcs)
    return jsonify({"ok": True, "chars": len(text), "preview": text[:80]})


@app.post("/api/image-compare")
def api_image_compare():
    """อัปรูป → อ่านรูปในเครื่อง (tesseract OCR → LM Studio vision fallback)
    → ดึง context จากฐานข้อมูลโปรเจค (RAG) → LM Studio ตอบเปรียบเทียบ (SSE stream)

    Multipart fields: file (รูป), message (คำถาม), model, source_ids (csv), history (json)
    ทุกอย่าง local — ไม่ส่งข้อมูลออกนอกเครื่อง
    """
    f = request.files.get("file")
    if not f:
        return jsonify({"error": "ไม่พบไฟล์รูป"}), 400
    raw = f.read()
    if not raw:
        return jsonify({"error": "ไฟล์รูปว่างเปล่า"}), 400
    if len(raw) > 20 * 1024 * 1024:
        return jsonify({"error": "รูปใหญ่เกิน 20MB"}), 400
    name = f.filename or "image"
    message = (request.form.get("message") or "").strip() or (
        "รูปนี้คืออะไร? เทียบกับข้อมูลที่มีในโปรเจคนี้ให้หน่อย"
    )
    model = request.form.get("model") or LM_STUDIO_MODEL
    sids = [s for s in ((request.form.get("source_ids") or "").split(",")) if s.strip()]
    try:
        hist = json.loads(request.form.get("history") or "[]")
    except Exception:
        hist = []
    history = [
        {"role": m.get("role"), "content": m.get("content", "")}
        for m in (hist or [])[-10:]
        if isinstance(m, dict) and m.get("role") in ("user", "assistant")
    ]

    # 1) อ่านรูปในเครื่อง (OCR ก่อน ถ้าอ่านไม่ได้ค่อย vision)
    try:
        img_text, _kw = _analyze_image(raw, name, model)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if not img_text or not img_text.strip():
        return jsonify({"error": "อ่านเนื้อหารูปไม่ได้ (ไม่มีข้อความที่ OCR จับได้)"}), 400

    # 2) ดึง context จากฐานข้อมูลโปรเจค — ใช้ทั้งคำถาม + ข้อความในรูปช่วยค้น
    ctx, cites = _build_rag_context(message + " " + img_text[:500], source_ids=sids or None)

    sysp = (
        "คุณคือ SearchBook ผู้ช่วยเปรียบเทียบรูปภาพกับฐานข้อมูลของผู้ใช้ "
        "ผู้ใช้ส่งรูปมา (ข้อความที่ถอดจากรูปอยู่ในหัวข้อ [รูป]) พร้อมคำถาม "
        "เปรียบเทียบสิ่งที่อยู่ในรูปกับหัวข้อ [ข้อมูลที่มี] แล้วตอบตามนี้: "
        "1) รูปนี้คืออะไร (สรุปสั้นๆ) 2) การเปรียบเทียบ — ตรงกัน/ต่างจากข้อมูลที่มีตรงไหน "
        "หรือข้อมูลไหนในรูปยังไม่มีในฐานข้อมูล "
        "ใส่การอ้างอิง [1] [2] ตามลำดับเมื่ออ้างเนื้อหาใน [ข้อมูลที่มี] "
        "ถ้าไม่มีข้อมูลใน [ข้อมูลที่มี] ที่เกี่ยวข้อง ให้บอกชัดว่าไม่พบ แล้วอธิบายจากรูปอย่างเดียว "
        "ตอบเป็นภาษาเดียวกับที่ผู้ใช้ถาม ใช้ Markdown ย่อๆ ได้"
    )
    user_block = (
        f"[รูป: {name}]\n{img_text[:8000]}\n\n"
        f"[คำถาม]\n{message}\n\n"
        f"[ข้อมูลที่มี]\n{ctx if ctx else '(โปรเจคนี้ยังไม่มีข้อมูลที่เกี่ยวข้อง)'}"
    )
    messages = [{"role": "system", "content": sysp}]
    messages.extend(history)
    messages.append({"role": "user", "content": user_block})

    def gen():
        try:
            yield (
                "data: "
                + json.dumps(
                    {"status": "ocr_done", "chars": len(img_text)}, ensure_ascii=False
                )
                + "\n\n"
            )
            for content, reasoning in llm_stream(messages, model, temperature=0.3):
                if content:
                    yield "data: " + json.dumps({"t": content}, ensure_ascii=False) + "\n\n"
                if reasoning:
                    yield "data: " + json.dumps({"r": reasoning}, ensure_ascii=False) + "\n\n"
            yield (
                "data: "
                + json.dumps({"done": True, "cites": cites}, ensure_ascii=False)
                + "\n\n"
            )
        except requests.exceptions.ConnectionError:
            yield (
                "data: "
                + json.dumps(
                    {
                        "error": "ต่อ LM Studio ไม่ได้ — เปิด LM Studio และเปิด Server (ใช้ port ใน .env) ก่อน"
                    },
                    ensure_ascii=False,
                )
                + "\n\n"
            )
        except Exception as e:
            yield "data: " + json.dumps({"error": f"เกิดข้อผิดพลาด: {e}"}, ensure_ascii=False) + "\n\n"

    resp = Response(stream_with_context(gen()), mimetype="text/event-stream")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


def _parse_json_array(content):
    """Extract a JSON array of strings from an LLM reply that may wrap it in prose.
    Tries the innermost bracket span, then the first..last bracket span, then a
    non-greedy regex as a last resort. Returns a list of clean strings (may be empty)."""
    content = (content or "").strip()
    candidates = []
    i, j = content.find("["), content.rfind("]")
    if 0 <= i < j:
        candidates.append(content[i : j + 1])
    m = re.search(r"\[.*?\]", content, re.S)
    if m:
        candidates.append(m.group(0))
    for cand in candidates:
        try:
            arr = json.loads(cand)
        except Exception:
            continue
        if isinstance(arr, list):
            out = [str(x).strip() for x in arr if str(x).strip()]
            if out:
                return out
    return []


@app.post("/api/chat/suggestions")
def api_suggestions():
    """Brainstorms — 3 คำถามต่อยอดหลังคำตอบ (NotebookLM style).
    Honors the selected model and source scope (source_ids) like the chat stream.
    Returns {"suggestions": [..]} (empty list on any failure)."""
    body = request.get_json(silent=True) or {}
    message = (body.get("message") or "").strip()
    answer = (body.get("answer") or "").strip()
    if not message and not answer:
        return jsonify({"suggestions": []})
    model = body.get("model") or LM_STUDIO_MODEL
    # scope sources like the chat stream does
    _sids = [s for s in (body.get("source_ids") or []) if s]
    srcs = _load_sources()
    if _sids:
        srcs = [s for s in srcs if s["id"] in _sids]
    ctx_parts = []
    for src in srcs[:6]:
        t = _read_source_text(src["id"])
        if t:
            ctx_parts.append(f"[{src['name']}] {t[:400]}")
    ctx = "\n\n".join(ctx_parts)[:1200]
    # NOTE: keep the system prompt SHORT — a long one made the local model hit
    # finish_reason=length and return empty content (verified 2026-08-25).
    try:
        r = requests.post(
            LM_STUDIO_URL + "/chat/completions",
            headers={
                "Authorization": f"Bearer {LM_STUDIO_API_KEY}",
                "Content-Type": "application/json",
            },
            json={
                "model": model,
                "temperature": 0.8,
                # NOTE: thinking-mode Qwen spends 1k+ tokens thinking before content —
                # 400 budget made it hit finish_reason=length with empty content (verified).
                "max_tokens": 1200,
                # thinking off - same reason as llm_stream (thinking eats the budget)
                "reasoning_effort": "none",
                "stream": False,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "ให้ 3 คำถามต่อยอดที่ผู้ใช้จะอยากรู้ต่อ เป็นภาษาไทย "
                            "แต่ละข้อ 1 ประโยคสั้น ๆ ไม่ซ้ำกับคำถามเดิม "
                            "ตอบเป็น JSON array ของ string 3 ตัวเท่านั้น ห้ามมีข้อความอื่น"
                        ),
                    },
                    {
                        "role": "user",
                        "content": (
                            f"คำถามล่าสุด: {message[:600]}\n\n"
                            f"คำตอบล่าสุด: {answer[:1200]}\n\n"
                            f"บริบทแหล่งข้อมูล: {ctx}\n\n"
                            "ให้ 3 คำถามต่อยอด (JSON array 3 strings)"
                        ),
                    },
                ],
            },
            timeout=180,
        )
        r.raise_for_status()
        content = r.json()["choices"][0]["message"]["content"] or ""
        out = _parse_json_array(content)[:3]
        return jsonify({"suggestions": out})
    except Exception:
        return jsonify({"suggestions": []})


# ---------------- API: export ----------------


@app.get("/api/export")
def api_export():
    """ส่งออกแหล่งข้อมูล: md / txt / docx"""
    fmt = (request.args.get("format") or "md").lower()
    if fmt not in ("md", "txt", "docx"):
        return jsonify({"error": "รูปแบบไม่รองรับ (md/txt/docx)"}), 400
    ids = [i for i in (request.args.get("ids") or "").split(",") if i]
    srcs = _load_sources()
    if ids:
        srcs = [s for s in srcs if s["id"] in ids]
    if not srcs:
        return jsonify({"error": "ไม่พบแหล่งข้อมูล"}), 404
    stamp = time.strftime("%Y-%m-%d")

    if fmt == "docx":
        import docx

        d = docx.Document()
        d.add_heading("SearchBook — Export", level=0)
        d.add_paragraph("Exported: " + stamp)
        for s in srcs:
            text = _read_source_text(s["id"]) or ""
            d.add_heading(s["name"], level=1)
            for para in re.split(r"\n+", text):
                para = para.strip()
                if para:
                    d.add_paragraph(para)
        buf = io.BytesIO()
        d.save(buf)
        buf.seek(0)
        return send_file(
            buf,
            mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            as_attachment=True,
            download_name=f"searchbook-{stamp}.docx",
        )

    parts = []
    if fmt == "md":
        parts.append(f"# SearchBook — Export\n\n_Exported: {stamp}_\n")
    for s in srcs:
        text = _read_source_text(s["id"]) or ""
        if fmt == "md":
            parts.append(f"\n## {s['name']}\n\n{text}\n")
        else:
            parts.append(f"{'=' * 60}\n{s['name']}\n{'=' * 60}\n\n{text}\n")
    content = "\n".join(parts)
    mime = "text/markdown" if fmt == "md" else "text/plain"
    return Response(
        content,
        mimetype=mime + "; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="searchbook-{stamp}.{fmt}"'
        },
    )


@app.post("/api/export-text")
def api_export_text():
    """ส่งออกผลลัพธ์ AI (เนื้อหาใน outBox): md / txt"""
    body = request.get_json(silent=True) or {}
    text = (body.get("text") or "").strip()
    if not text:
        return jsonify({"error": "ไม่มีเนื้อหาให้ export"}), 400
    fmt = (body.get("format") or "md").lower()
    if fmt not in ("md", "txt"):
        return jsonify({"error": "รูปแบบไม่รองรับ (md/txt)"}), 400
    stamp = time.strftime("%Y-%m-%d")
    if fmt == "md":
        content = f"# SearchBook — Output\n\n_Exported: {stamp}_\n\n{text}\n"
        mime = "text/markdown"
    else:
        content = f"SearchBook — Output\nExported: {stamp}\n\n{text}\n"
        mime = "text/plain"
    return Response(
        content,
        mimetype=mime + "; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="searchbook-output-{stamp}.{fmt}"'
        },
    )


# ---------------- API: TTS (audio) ----------------

# TTS local-only: ใช้ macOS `say` (offline, voice ไทย Kanya th_TH) → aiff → ffmpeg → mp3
# (เดิมใช้ edge-tts ซึ่งต้องเรียก internet — ขัด local-only constraint)
SAY_BIN = "/usr/bin/say"
# ใช้ absolute path — launchd (LaunchAgent) ไม่มี /opt/homebrew/bin ใน PATH
FFMPEG_BIN = "/opt/homebrew/bin/ffmpeg"
SAY_VOICE_TH = "Kanya"  # th_TH — female


def _say_to_mp3(text, rate, out_mp3):
    """แปลงข้อความเป็น mp3 ผ่าน say (offline). rate ใช้แยกน้ำเสียง host (A=เร็ว, B=ช้า)"""
    import subprocess as _sp
    import tempfile

    text = (text or "").strip()[:1000]
    if not text:
        raise RuntimeError("ข้อความว่าง")
    with tempfile.TemporaryDirectory() as td:
        aiff = os.path.join(td, "seg.aiff")
        _sp.run(
            [SAY_BIN, "-v", SAY_VOICE_TH, "-r", str(rate), "-o", aiff, text],
            check=True, capture_output=True, timeout=120,
        )
        if not os.path.exists(aiff) or os.path.getsize(aiff) < 100:
            raise RuntimeError("say สร้างไฟล์ไม่ได้")
        _sp.run(
            [FFMPEG_BIN, "-y", "-i", aiff, "-c:a", "libmp3lame", "-q:a", "4", str(out_mp3)],
            check=True, capture_output=True, timeout=120,
        )
    if not os.path.exists(out_mp3) or os.path.getsize(out_mp3) < 100:
        raise RuntimeError("สร้าง mp3 ไม่ได้")


@app.post("/api/tts")
def api_tts():
    """แปลงข้อความเป็น mp3 ผ่าน macOS say (local, offline)"""
    import tempfile
    body = request.get_json(silent=True) or {}
    text = (body.get("text") or "").strip()
    if not text:
        return jsonify({"error": "ไม่มีข้อความ"}), 400
    rate = int(body.get("rate") or 170)
    try:
        with tempfile.TemporaryDirectory() as td:
            mp3 = os.path.join(td, "tts.mp3")
            _say_to_mp3(text, rate, mp3)
            audio = open(mp3, "rb").read()
    except Exception as e:
        return jsonify({"error": f"TTS (say) ไม่พร้อม: {type(e).__name__} — {e}"}), 502
    if not audio:
        return jsonify({"error": "สร้างไฟล์เสียงไม่ได้"}), 502
    name = re.sub(r"[^\w\-]", "", (body.get("name") or "searchbook"))[:40] or "searchbook"
    return Response(
        audio,
        mimetype="audio/mpeg",
        headers={"Content-Disposition": f'attachment; filename="{name}.mp3"'},
    )


# ---------------- API: Audio Overview (podcast 2 host) ----------------


def _job_path(job_id, pid=None):
    return _jobs_dir(pid) / f"{job_id}.json"


def _load_job(job_id, pid=None):
    p = _job_path(job_id, pid)
    if not p.exists():
        return None
    try:
        return json.loads(crypto_store.read_text_file(p))
    except Exception:
        return None


def _save_job(job, pid=None):
    p = _job_path(job["id"], pid)
    p.parent.mkdir(parents=True, exist_ok=True)
    crypto_store.write_text_file(p, json.dumps(job, ensure_ascii=False))


def _prune_jobs(pid=None):
    jd = _jobs_dir(pid)
    now = time.time()
    for p in jd.glob("*.json"):
        try:
            if now - p.stat().st_mtime > 86400:
                p.unlink()
        except Exception:
            pass
    for p in jd.glob("*.mp3"):
        try:
            if now - p.stat().st_mtime > 86400:
                p.unlink()
        except Exception:
            pass
    for p in jd.glob("*_parts"):
        try:
            if now - p.stat().st_mtime > 86400:
                shutil.rmtree(p, ignore_errors=True)
        except Exception:
            pass


_audio_lock = threading.Lock()


def _audio_overview_worker(job_id, topic, srcs, pid=None):
    with _audio_lock:
        base = _load_job(job_id, pid) or {
            "id": job_id,
            "status": "pending",
            "stage": "กำลังเตรียม…",
            "progress": 2,
            "mp3": None,
            "transcript": [],
            "error": None,
        }

        def update(stage, progress):
            j = _load_job(job_id, pid) or base
            j.update({"stage": stage, "progress": progress})
            _save_job(j, pid)

        try:
            # 1) sample context จากแต่ละ source
            ctx_parts = []
            for s in srcs:
                text = _read_source_text(s["id"]) or ""
                if len(text) > 6000:
                    mid = len(text) // 2
                    text = (
                        text[:2000]
                        + "\n…\n"
                        + text[mid - 1000:mid + 1000]
                        + "\n…\n"
                        + text[-2000:]
                    )
                ctx_parts.append(f"[{s['name']}]\n{text}")
            ctx = "\n\n".join(ctx_parts)[:12000]

            # 2) LLM เขียนบท podcast (A=host ชาย, B=host หญิง)
            update("กำลังเขียนบทสนทนา…", 20)
            r = requests.post(
                LM_STUDIO_URL + "/chat/completions",
                headers={
                    "Authorization": f"Bearer {LM_STUDIO_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": LM_STUDIO_MODEL,
                    "temperature": 0.8,
                    "max_tokens": 2600,
                    "reasoning_effort": "none",
                    "stream": False,
                    "messages": [
                        {
                            "role": "system",
                            "content": (
                                "คุณเขียนบท podcast สองคนสนทนากันเกี่ยวกับข้อมูลจากแหล่งเอกสารของผู้ใช้ "
                                "A เป็น host ชาย (เสียงหนัก นิ่ง) B เป็น host หญิง (เสียงสดใส ซักถาม) "
                                "น้ำเสียงเป็นกันเอง คุยเชิงลึกจากเนื้อหาจริงในแหล่งข้อมูล "
                                "อย่าแต่งข้อมูลเพิ่มจากเนื้อหา ถ้าข้อมูลไม่มีให้บอกอย่างตรงไปตรงมา "
                                "เขียนเป็นภาษาไทย สลับ A/B 12-14 รอบ แต่ละรอบ 1-2 ประโยค "
                                "ทุกบรรทัดขึ้นต้นด้วย A: หรือ B: เท่านั้น"
                            ),
                        },
                        {
                            "role": "user",
                            "content": (
                                f"หัวข้อพอดแคสต์: {topic or 'สรุปเนื้อหาทั้งหมดของแหล่งข้อมูล'}\n\n"
                                f"แหล่งข้อมูล:\n{ctx}\n\n"
                                "เขียนบทสนทนา podcast เปิดด้วย A แนะนำรายการสั้น ๆ ปิดด้วย B สรุป 1 ประโยค"
                            ),
                        },
                    ],
                },
                timeout=900,
            )
            r.raise_for_status()
            script = (r.json()["choices"][0]["message"]["content"] or "").strip()
            if not script:
                raise RuntimeError("LLM ไม่ได้สร้างบทสนทนา")

            # 3) parse บทเป็น (speaker, text)
            lines = []
            for raw in script.splitlines():
                raw = raw.strip().lstrip("-*• ")
                m = re.match(r"^([ABab])[)）:：.、]\s*(.+)$", raw)
                if m:
                    lines.append((m.group(1).upper(), m.group(2).strip()))
            if len(lines) < 4:
                lines = [("A", script)]
            merged = []
            for sp, txt in lines:
                if merged and merged[-1][0] == sp:
                    merged[-1] = [sp, merged[-1][1] + " " + txt]
                else:
                    merged.append([sp, txt])

            # 4) TTS ทีละบรรทัด ผ่าน say (local, offline) — A=เร็ว (185) / B=ช้า (150) แยกน้ำเสียง
            import subprocess

            rates = {"A": 185, "B": 150}
            parts_dir = _jobs_dir(pid) / (job_id + "_parts")
            parts_dir.mkdir(exist_ok=True)
            for old in parts_dir.glob("*.mp3"):
                old.unlink()

            for i, (sp, txt) in enumerate(merged):
                _say_to_mp3(txt, rates[sp], parts_dir / f"{i:03d}.mp3")
                update(
                    "กำลังสร้างเสียง…",
                    40 + int(55 * (i + 1) / len(merged)),
                )

            # 5) ต่อ MP3 ด้วย ffmpeg
            update("กำลังต่อไฟล์เสียง…", 97)
            lst = parts_dir / "list.txt"
            lst.write_text(
                "".join(
                    f"file '{parts_dir / (f'{i:03d}.mp3')}'\n"
                    for i in range(len(merged))
                ),
                encoding="utf-8",
            )
            out = _jobs_dir(pid) / f"{job_id}.mp3"
            subprocess.run(
                [
                    "ffmpeg", "-y", "-f", "concat", "-safe", "0",
                    "-i", str(lst), "-c", "copy", str(out),
                ],
                check=True,
                capture_output=True,
                timeout=180,
            )
            j = _load_job(job_id, pid)
            dur = 0
            try:
                probe = subprocess.run(
                    [
                        "ffprobe", "-v", "error",
                        "-show_entries", "format=duration",
                        "-of", "default=nw=1:nk=1", str(out),
                    ],
                    capture_output=True, text=True, timeout=30,
                )
                dur = int(float(probe.stdout.strip() or 0))
            except Exception:
                dur = 0
            j.update(
                {
                    "status": "done",
                    "stage": "เสร็จแล้ว",
                    "progress": 100,
                    "mp3": f"/api/audio-file/{job_id}",
                    "duration": dur,
                    "transcript": [
                        {"sp": sp, "text": txt} for sp, txt in merged
                    ],
                }
            )
            _save_job(j, pid)
            shutil.rmtree(parts_dir, ignore_errors=True)
        except Exception as e:
            j = _load_job(job_id, pid) or base
            j.update({"status": "error", "error": str(e)})
            _save_job(j, pid)


@app.post("/api/audio-overview")
def api_audio_create():
    body = request.get_json(silent=True) or {}
    topic = (body.get("topic") or "").strip()
    ids = [i for i in (body.get("ids") or "").split(",") if i]
    srcs = _load_sources()
    if ids:
        srcs = [s for s in srcs if s["id"] in ids]
    if not srcs:
        return jsonify({"error": "ไม่มีแหล่งข้อมูล — เพิ่มก่อนสร้างพอดแคสต์"}), 400
    pid = _active_pid()
    _prune_jobs(pid)
    job_id = uuid.uuid4().hex[:10]
    _save_job(
        {
            "id": job_id,
            "status": "pending",
            "stage": "กำลังเริ่ม…",
            "progress": 2,
            "mp3": None,
            "transcript": [],
            "error": None,
            "topic": topic,
        },
        pid,
    )
    threading.Thread(
        target=_audio_overview_worker,
        args=(job_id, topic, srcs, pid),
        daemon=True,
    ).start()
    return jsonify({"job_id": job_id})


@app.get("/api/audio-overview/<job_id>")
def api_audio_status(job_id):
    job = _load_job(job_id)
    if job is None:
        return jsonify({"error": "ไม่พบ job"}), 404
    return jsonify(job)


@app.get("/api/audio-file/<job_id>")
def api_audio_file(job_id):
    p = _jobs_dir() / f"{job_id}.mp3"
    if not p.exists():
        return jsonify({"error": "ไฟล์เสียงยังไม่พร้อม"}), 404
    return send_file(
        p,
        mimetype="audio/mpeg",
        as_attachment=True,
        download_name="audio-overview.mp3",
    )


@app.get("/api/projects")
def api_projects_list():
    lst = _load_projects()
    active = _active_pid()
    out = []
    for p in lst:
        if _is_trashed(p):
            continue  # โปรเจคใน trash → แสดงใน /api/trash เท่านั้น
        root = _proj_root(p["id"])
        nsrc = 0
        sf = root / "sources.json"
        if sf.exists():
            try:
                nsrc = len(json.loads(crypto_store.read_text_file(sf)))
            except Exception:
                nsrc = 0
        nnotes = 0
        nf = root / "notes.json"
        if nf.exists():
            try:
                nnotes = len(json.loads(nf.read_text(encoding="utf-8")))
            except Exception:
                nnotes = 0
        # n_pinned — จำนวนคำตอบที่ติดดาว (badge ⭐N ใน list โปรเจค)
        npin = 0
        cf = root / "chat.json"
        if cf.exists():
            try:
                _msgs = json.loads(cf.read_text(encoding="utf-8"))
                if isinstance(_msgs, list):
                    npin = sum(1 for x in _msgs if x.get("pinned") is True)
            except Exception:
                npin = 0
        out.append(
            {
                "id": p["id"],
                "name": p["name"],
                "created_at": p.get("created_at"),
                "n_sources": nsrc,
                "n_notes": nnotes,
                "n_pinned": npin,
                "active": p["id"] == active,
            }
        )
    return jsonify({"projects": out})


@app.post("/api/projects")
def api_project_create():
    body = request.get_json(silent=True) or {}
    name = (body.get("name") or "").strip() or "โปรเจคใหม่"
    pid = uuid.uuid4().hex[:10]
    _new_project_dirs(pid)
    # สร้าง sources.json ว่างในโปรเจคใหม่ (ต้องชี้ที่ pid ใหม่ ไม่ใช่ active — ถ้า _save_sources([])
    # จะเขียนทับ sources.json ของโปรเจค active ที่กำลังใช้งาน!)
    (_proj_root(pid) / "sources.json").write_text("[]", encoding="utf-8")
    (_proj_root(pid) / "notes.json").write_text("[]", encoding="utf-8")
    proj = {"id": pid, "name": name, "created_at": time.time()}
    lst = _load_projects()
    lst.append(proj)
    _save_projects(lst)
    ACTIVE_JSON.write_text(json.dumps({"pid": pid}))
    return jsonify({"project": proj})


@app.post("/api/projects/activate")
def api_project_activate():
    body = request.get_json(silent=True) or {}
    pid = (body.get("id") or "").strip()
    hit = next((p for p in _load_projects() if p["id"] == pid), None)
    if hit is None:
        return jsonify({"error": "ไม่พบโปรเจค"}), 404
    if _is_trashed(hit):
        return jsonify({"error": "โปรเจคอยู่ในถังขยะ — กู้คืนก่อนค่อยใช้งาน"}), 400
    ACTIVE_JSON.write_text(json.dumps({"pid": pid}))
    return jsonify({"active": pid})


@app.put("/api/projects/<pid>")
def api_project_rename(pid):
    body = request.get_json(silent=True) or {}
    name = (body.get("name") or "").strip()
    if not name:
        return jsonify({"error": "ชื่อไม่ว่าง"}), 400
    lst = _load_projects()
    hit = None
    for p in lst:
        if p["id"] == pid:
            p["name"] = name
            hit = p
    if hit is None:
        return jsonify({"error": "ไม่พบโปรเจค"}), 404
    _save_projects(lst)
    return jsonify({"project": hit})


@app.delete("/api/projects/<pid>")
def api_project_delete(pid):
    """soft-delete — ย้ายโฟลเดอร์เข้า trash/, เก็บ entry ใน projects.json
    (ติด deleted_at) → กู้คืนได้ภายใน 30 วัน (ลบจริงเมื่อครบ 30 วัน)"""
    lst = _load_projects()
    hit = None
    for p in lst:
        if p["id"] == pid:
            hit = p
            break
    if hit is None:
        return jsonify({"error": "ไม่พบโปรเจค"}), 404
    if _is_trashed(hit):
        return jsonify({"error": "โปรเจคอยู่ในถังขยะแล้ว"}), 400
    live_remaining = [p for p in lst if p["id"] != pid and not _is_trashed(p)]
    if not live_remaining:
        return jsonify({"error": "ต้องมีอย่างน้อย 1 โปรเจคที่ยังไม่ได้ลบ"}), 400
    was_active = _active_pid() == pid  # ต้องเช็คก่อนย้ายโฟลเดอร์ (folder check จะ fail หลัง rename)
    # ย้ายโฟลเดอร์ → trash/ (เก็บข้อมูลจริงไว้ครบ)
    TRASH_DIR.mkdir(parents=True, exist_ok=True)
    src = _proj_root(pid)
    dst = TRASH_DIR / pid
    if src.is_dir():
        if dst.exists():
            shutil.rmtree(dst, ignore_errors=True)  # ไม่ควรเกิดขึ้น — กันชน
        try:
            src.rename(dst)
        except OSError:
            return jsonify({"error": "ย้ายโปรเจคเข้า trash ไม่ได้"}), 500
    deleted_at = time.time()
    hit["deleted_at"] = deleted_at
    hit["deleted_name"] = hit.get("name")  # จำชื่อตอนลบ (กัน rename ทับ)
    _save_projects(lst)
    if was_active:
        ACTIVE_JSON.write_text(json.dumps({"pid": live_remaining[0]["id"]}))
    expires_at = deleted_at + TRASH_DAYS * 86400
    print(f"[trash] delete (soft): {hit.get('name')} → trash/ (ครบ {TRASH_DAYS} วันจะย้ายไป trash_purged/)", flush=True)
    return jsonify({
        "ok": True, "active": _active_pid(), "trashed": True,
        "deleted_at": deleted_at, "expires_at": expires_at, "days": TRASH_DAYS,
    })


@app.get("/api/trash")
def api_trash_list():
    """list โปรเจคใน trash — พร้อมวันหมดอายุ + จำนวนวันที่เหลือ."""
    out = []
    for p in _load_projects():
        if not _is_trashed(p):
            continue
        deleted_at, expires_at, days_left = _trash_meta(p)
        # นับ sources/notes (ไฟล์อยู่ใน trash/<pid>/) — sources.json อาจเป็น ciphertext
        root = TRASH_DIR / p["id"]
        nsrc = 0
        sf = root / "sources.json"
        if sf.exists():
            try:
                nsrc = len(json.loads(crypto_store.read_text_file(sf)))
            except Exception:
                nsrc = 0
        nnotes = 0
        nf = root / "notes.json"
        if nf.exists():
            try:
                nnotes = len(json.loads(nf.read_text(encoding="utf-8")))
            except Exception:
                nnotes = 0
        out.append({
            "id": p["id"],
            "name": p.get("deleted_name") or p.get("name"),
            "n_sources": nsrc,
            "n_notes": nnotes,
            "deleted_at": deleted_at,
            "expires_at": expires_at,
            "days_left": days_left,
        })
    out.sort(key=lambda x: x.get("deleted_at") or 0, reverse=True)
    return jsonify({"projects": out, "days": TRASH_DAYS})


def _trash_entry(pid):
    """คืน entry ของ trash + โฟลเดอร์จริง (data/trash/<pid>)."""
    for p in _load_projects():
        if p["id"] == pid and _is_trashed(p):
            return p
    return None


@app.post("/api/projects/<pid>/restore")
def api_project_restore(pid):
    """กู้คืนโปรเจคจาก trash → กลับมาใช้งานปกติ (ลบ deleted_at)."""
    p = _trash_entry(pid)
    if p is None:
        return jsonify({"error": "ไม่พบโปรเจคในถังขยะ"}), 404
    src = TRASH_DIR / pid
    dst = _proj_root(pid)
    if not src.is_dir():
        return jsonify({"error": "ไม่พบโฟลเดอร์ข้อมูล (อาจถูกลบไปแล้ว)"}), 404
    if dst.exists():
        return jsonify({"error": "มีโปรเจค id เดิมอยู่แล้ว — ลบออกก่อน"}), 409
    try:
        src.rename(dst)
    except OSError:
        return jsonify({"error": "กู้คืนโฟลเดอร์ไม่ได้"}), 500
    lst = _load_projects()
    for q in lst:
        if q["id"] == pid:
            q.pop("deleted_at", None)
    _save_projects(lst)
    print(f"[trash] restore: {p.get('name')} ← trash/", flush=True)
    return jsonify({"ok": True, "project": p})


@app.delete("/api/projects/<pid>/permanent")
def api_project_permanent(pid):
    """ลบจริงถาวร (ลบโฟลเดอร์ใน trash + entry) — ใช้เมื่อกด 'ลบถาวร' ใน trash."""
    p = _trash_entry(pid)
    if p is None:
        return jsonify({"error": "ไม่พบโปรเจคในถังขยะ"}), 404
    was_active = _active_pid() == pid
    shutil.rmtree(TRASH_DIR / pid, ignore_errors=True)
    lst = [x for x in _load_projects() if x["id"] != pid]
    _save_projects(lst)
    if was_active:
        # active.json ชี้มาที่โปรเจคนี้ → ย้ายไป live project แรก (กัน dangling)
        nxt = next((x["id"] for x in lst if not _is_trashed(x)), None)
        ACTIVE_JSON.write_text(json.dumps({"pid": nxt if nxt else "default"}))
    print(f"[trash] permanent delete: {p.get('name')}", flush=True)
    return jsonify({"ok": True, "active": _active_pid()})


@app.post("/api/trash/purge")
def api_trash_purge():
    """purge trash ที่ครบ 30 วัน (เรียกจาก UI/สคริปต์ได้ นอกเหนือจากตอน start)."""
    moved = _purge_expired_trash()
    return jsonify({"ok": True, "purged": moved})


@app.get("/api/projects/<pid>/export")
def api_project_export(pid):
    """ส่งออกทั้งโปรเจค (sources, notes, chat, ไฟล์) เป็น zip
    ตัดโฟลเดอร์ที่สร้างซ้ำได้: chunks, embeds, jobs"""
    root = _proj_root(pid)
    if not root.is_dir():
        return jsonify({"error": "ไม่พบโปรเจค"}), 404
    skip = {"chunks", "embeds", "jobs"}
    buf = io.BytesIO()
    n = 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(root.rglob("*")):
            if not f.is_file():
                continue
            rel = f.relative_to(root)
            if set(rel.parts) & skip:
                continue
            # export ต้องเป็น plaintext เสมอ — decrypt on-the-fly ถ้า encrypt อยู่
            raw = f.read_bytes()
            k = crypto_store.get_key()
            if k and crypto_store.is_encrypted(raw):
                raw = crypto_store.decrypt_bytes(raw, k)
            z.writestr(rel.as_posix(), raw)
            n += 1
    pname = pid
    try:
        for p in _load_projects():
            if p.get("id") == pid:
                pname = p.get("name") or pname
                break
    except Exception:
        pass
    safe = re.sub(r"[^\w\-]+", "-", pname)[:40].strip("-") or "project"
    stamp = time.strftime("%Y-%m-%d_%H%M")
    return Response(
        buf.getvalue(),
        mimetype="application/zip",
        headers={"Content-Disposition": f'attachment; filename="searchbook-{safe}-{stamp}.zip"'},
    )


# ---------------- API: Backup / Restore ----------------

BACKUP_DIR = DATA / "backups"


def _backup_now() -> str:
    """อัดโฟลเดอร์ data/ เป็น tar.gz ใน data/backups/ — เก็บไว้ 7 ไฟล์ล่าสุด คืนชื่อไฟล์"""
    import tarfile

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    name = "backup_" + time.strftime("%Y%m%d_%H%M%S") + ".tar.gz"
    path = BACKUP_DIR / name
    with tarfile.open(path, "w:gz") as tf:
        for item in sorted(DATA.iterdir()):
            if item.name == "backups":
                continue  # ไม่ซ้อน backup ของตัว backup เอง
            tf.add(item, arcname="data/" + item.name)
    # เก็บ 7 ล่าสุด
    files = sorted(BACKUP_DIR.glob("backup_*.tar.gz"))
    for old in files[:-7]:
        try:
            old.unlink()
        except OSError:
            pass
    return name


def _list_backups():
    out = []
    if BACKUP_DIR.exists():
        for f in sorted(BACKUP_DIR.glob("backup_*.tar.gz"), reverse=True):
            st = f.stat()
            out.append(
                {
                    "id": f.name,
                    "size_mb": round(st.st_size / 1048576, 1),
                    "at": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime)),
                }
            )
    return out


def _daily_backup_loop():
    """timer daemon — backup อัตโนมัติทุกวัน 03:00 (keep 7)"""
    while True:
        now = time.localtime()
        target = time.mktime(
            (now.tm_year, now.tm_mon, now.tm_mday, 3, 0, 0, 0, 0, -1)
        )
        if target <= time.time():
            target += 86400
        time.sleep(max(60, target - time.time()))
        try:
            _backup_now()
        except Exception:
            pass


threading.Thread(target=_daily_backup_loop, daemon=True).start()


# ---------------- r1: auto refresh แหล่ง URL (default รายชั่วโมง) ----------------
AUTO_REFRESH_INTERVAL = 3600  # default 1 ชั่วโมง (เปลี่ยนได้ผ่าน /api/settings)
REFRESH_INTERVALS = (3600, 10800, 21600)  # 1 / 3 / 6 ชั่วโมง
_AUTO_REFRESH_LAST = {"ts": 0, "changed": 0}  # ผล tick ล่าสุด (UI toast ผ่าน /api/lm/status)


def _load_settings():
    try:
        d = json.loads(SETTINGS_JSON.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_settings(d):
    SETTINGS_JSON.write_text(
        json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")


def _settings_refresh_interval():
    """ช่วงเวลา auto-refresh (sec) — จาก settings.json, fallback 1 ชม."""
    v = _load_settings().get("refresh_interval")
    return v if v in REFRESH_INTERVALS else AUTO_REFRESH_INTERVAL


def _auto_refresh_tick():
    """1 รอบ — ดึงเนื้อหาใหม่จากทุก url source ที่เปิด auto=True ทุกโปรเจค
    (ไม่ขึ้นกับ active project ตอนนั้น — iterate projects เอง)
    ดึงไม่สำเร็จ (ต้องล็อกอิน/ออฟไลน์) = เก็บเนื้อหาเดิม — log อย่างเดียว ไม่ raise."""
    global _AUTO_REFRESH_LAST
    stats = []
    now = time.strftime("%Y-%m-%d %H:%M")
    for p in _load_projects():
        pid = p.get("id")
        if not pid or _is_trashed(p):
            continue
        root = _proj_root(pid)
        srcs = _load_sources_for(pid)
        targets = [s for s in srcs if s.get("type") == "url" and s.get("auto") and s.get("id")]
        if not targets:
            continue
        changed = 0
        for src in targets:
            sid = src["id"]
            try:
                text, err = _refetch_url_source(src)
            except Exception as e:
                text, err = None, f"ดึง URL ไม่ได้: {e}"
            if text is None:
                print(f"[auto-refresh] {pid}/{sid} ({src.get('name') or ''}): {err}", flush=True)
                continue
            src["chars"] = len(text)
            src["fetched_at"] = now
            (root / "text" / f"{sid}.txt").write_bytes(
                crypto_store.encrypt_content(text.encode("utf-8")))
            (root / "chunks" / f"{sid}.json").unlink(missing_ok=True)
            (root / "embeds" / f"{sid}.json").unlink(missing_ok=True)
            changed += 1
        if changed:
            ppath = root / "sources.json"
            ppath.parent.mkdir(parents=True, exist_ok=True)
            crypto_store.write_text_file(
                ppath, json.dumps(srcs, ensure_ascii=False, indent=2))
            stats.append((pid, changed, len(targets)))
            print(f"[auto-refresh] {pid}: อัปเดต {changed}/{len(targets)} แหล่ง เมื่อ {now}", flush=True)
    _AUTO_REFRESH_LAST = {"ts": time.time(), "changed": sum(c for _, c, _ in stats)}
    return stats


def _write_summary_for(pid, sid, summary, when):
    """Lock-protected: set `summary` on source `sid` of project `pid`."""
    with _lock:
        srcs = _load_sources_for(pid)
        hit = next((x for x in srcs if x.get("id") == sid), None)
        if hit is None:
            return False
        hit["summary"] = summary[:4000]
        hit["summary_at"] = when
        ppath = _proj_root(pid) / "sources.json"
        crypto_store.write_text_file(
            ppath, json.dumps(srcs, ensure_ascii=False, indent=2))
        return True

# ---------------- FEAT: auto-summary on upload ----------------
AUTO_SUMMARY_MIN_CHARS = 800  # skip trivial sources (short notes, one-liners)

def _auto_summary_worker(pid, sid, name, text):
    """Background thread: summarize a newly-added source, store `summary` in
    sources.json. Best-effort — any failure just logs; upload is unaffected."""
    try:
        if not text:
            return
        if len(text) > SUMMARY_MAX_CHARS:
            third = SUMMARY_MAX_CHARS // 3
            mid = len(text) // 2
            text = (
                text[:third]
                + "\n\n[…cut…]…\n\n"
                + text[mid - third // 2: mid + third // 2]
                + "\n\n[…cut…]…\n\n"
                + text[-third:]
            )
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT + "\n\n## Role: source summary"},
            {"role": "user", "content": f"สรุปแหล่งข้อมูล «{name}» ให้กระชับเป็นภาษาไทย พร้อมหัวข้อหลัก 3-5 ข้อ:\n\n{text}"},
        ]
        parts = []
        for content, _reasoning in llm_stream(messages, LM_STUDIO_MODEL):
            if content:
                parts.append(content)
        summary = "".join(parts).strip()
        if not summary:
            return
        ok = _write_summary_for(pid, sid, summary, time.strftime("%Y-%m-%d %H:%M"))
        if ok:
            print(f"[auto-summary] {pid}/{sid} ({name}): done {len(summary)} chars", flush=True)
    except Exception as e:
        print(f"[auto-summary] {pid}/{sid} ({name}): failed {type(e).__name__}: {e}", flush=True)


def _auto_refresh_loop():
    """timer daemon — รอบแรก 2 นาทีหลัง start, แล้วพักตาม settings.refresh_interval
    (default 1 ชม. — user เปลี่ยนเป็น 3/6 ชม. ได้ผ่าน dropdown ใน UI)"""
    time.sleep(120)
    while True:
        try:
            _auto_refresh_tick()
        except Exception as e:
            print(f"[auto-refresh] loop error: {e}", flush=True)
        time.sleep(_settings_refresh_interval())


threading.Thread(target=_auto_refresh_loop, daemon=True).start()


# ---------------- log rotation — server.err.log / server.out.log ----------------
LOG_FILES = (BASE / "server.err.log", BASE / "server.out.log")
LOG_ROTATE_MAX = 5 * 1024 * 1024  # 5 MB
LOG_ROTATE_KEEP = 2  # เก็บ .1 + .2


def _rotate_one_log(p):
    """copytruncate — launchd ถือ FD ของไฟล์ค้างไว้: rename ไฟล์ไม่ได้
    (process จะเขียนต่อในไฟล์ที่ rename ไป) → คัดลอกเนื้อหาไป .1 แล้ว
    truncate ไฟล์เดิมที่ inode เดิม (FD ยัง valid)."""
    try:
        if not p.exists() or p.stat().st_size < LOG_ROTATE_MAX:
            return
        oldest = p.parent / (p.name + f".{LOG_ROTATE_KEEP}")
        if oldest.exists():
            oldest.unlink()
        for i in range(LOG_ROTATE_KEEP - 1, 0, -1):
            f = p.parent / (p.name + f".{i}")
            if f.exists():
                f.rename(p.parent / (p.name + f".{i + 1}"))
        shutil.copy2(p, p.parent / (p.name + ".1"))
        open(p, "wb").close()  # truncate in-place
        print(f"[log-rotation] {p.name}: rotate → {p.name}.1", flush=True)
    except Exception as e:
        print(f"[log-rotation] {p.name}: {e}", flush=True)


def _rotate_logs():
    for p in LOG_FILES:
        _rotate_one_log(p)


def _log_rotate_loop():
    """ตรวจทุก 30 นาที — rotate log ที่เกิน 5MB (keep 2 เจเนอเรชัน)"""
    time.sleep(60)
    _rotate_logs()
    while True:
        time.sleep(1800)
        _rotate_logs()


threading.Thread(target=_log_rotate_loop, daemon=True).start()


# ---------------- user settings (refresh interval) ----------------
@app.get("/api/settings")
def api_settings_get():
    return jsonify({
        "refresh_interval": _settings_refresh_interval(),
        "auto_summary": _load_settings().get("auto_summary", True),
    })


@app.put("/api/settings")
def api_settings_put():
    body = request.get_json(silent=True) or {}
    if "refresh_interval" in body:
        v = body.get("refresh_interval")
        if v not in REFRESH_INTERVALS:
            return jsonify({
                "error": "ค่า refresh_interval ไม่ถูกต้อง",
                "allowed": list(REFRESH_INTERVALS)}), 400
        s = _load_settings()
        s["refresh_interval"] = v
        _save_settings(s)
    if "auto_summary" in body:
        s = _load_settings()
        s["auto_summary"] = bool(body.get("auto_summary"))
        _save_settings(s)
    return jsonify({
        "ok": True,
        "refresh_interval": _settings_refresh_interval(),
        "auto_summary": _load_settings().get("auto_summary", True),
    })


@app.get("/api/backup")
def api_backup_list():
    return jsonify({"backups": _list_backups()})


@app.post("/api/backup")
def api_backup_create():
    try:
        name = _backup_now()
    except Exception as e:
        return jsonify({"error": f"สำรองข้อมูลไม่ได้: {e}"}), 500
    return jsonify({"ok": True, "id": name})


@app.post("/api/restore")
def api_restore():
    body = request.get_json(silent=True) or {}
    bid = (body.get("id") or "").strip()
    if "/" in bid or "\\" in bid or bid.startswith(".") or not bid.startswith("backup_"):
        return jsonify({"error": "ชื่อไฟล์ backup ไม่ถูกต้อง"}), 400
    src = BACKUP_DIR / bid
    if not src.exists():
        return jsonify({"error": "ไม่พบไฟล์ backup นี้"}), 404
    # 1) สำรองสถานะปัจจุบันก่อน (กัน restore ทับแล้วกู้ไม่คืน)
    try:
        pre = _backup_now()
    except Exception:
        pre = None
    # 2) ล้าง data/ (ยกเว้น backups/) ก่อน — กันไฟล์กำพร้าจากหลัง backup ค้างอยู่
    #    (เช่น โปรเจคที่สร้างหลัง backup / ไฟล์ที่เพิ่มภายหลัง)
    import tarfile

    for item in list(DATA.iterdir()):
        if item.name == "backups":
            continue
        try:
            if item.is_dir():
                shutil.rmtree(item)
            else:
                item.unlink()
        except OSError:
            pass
    # 3) แตกไฟล์ restore ทับ
    with tarfile.open(src, "r:gz") as tf:
        members = [m for m in tf.getmembers() if m.name != "backups" and not m.name.startswith("backups/")]
        tf.extractall(BASE, members=members)
    return jsonify(
        {"ok": True, "restored": bid, "pre_restore_backup": pre or "fail"}
    )


@app.get("/")
def index():
    # Cache-Control: no-store — กัน browser cache ให้ index.html เก่า (root fix ของ bug ส่งไม่ได้)
    return Response(
        (BASE / "static" / "index.html").read_text(encoding="utf-8"),
        mimetype="text/html; charset=utf-8",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    print(f"SearchBook: http://localhost:{port}   (LM Studio: {LM_STUDIO_URL})")
    _v = _bump_sb_version()  # +1 ทุกครั้งที่ (re)start จริง (ไม่ bump ตอน import/เทส)
    print(f"SearchBook ver {_v}")
    _purge_expired_trash()  # trash ที่ครบ 30 วัน → trash_purged/ (ตอน start จริงเท่านั้น)
    app.run(host="127.0.0.1", port=port, debug=False, threaded=True)
