#!/usr/bin/env python3
"""SearchBook API unit tests — stdlib unittest only (no pytest).

Runs against an isolated sandbox data dir (module globals are monkeypatched)
so real user data under data/ is NEVER touched.

Run:  .venv/bin/python3 tests/test_api.py -v
"""
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402

FAKE_LMS = """#!/bin/sh
if [ "$1" = "ps" ]; then
  echo '[{"modelKey":"qwen/test-7b","status":"idle","vision":true},{"modelKey":"no-status-model"}]'
  exit 0
fi
if [ "$1" = "server" ]; then
  echo "fake server start ok"
  exit 0
fi
exit 0
"""


class SearchBookAPITest(unittest.TestCase):
    def setUp(self):
        # sandbox data dir — redirect all module globals
        self.sandbox = Path(tempfile.mkdtemp(prefix="searchbook-test-"))
        self.projs = self.sandbox / "projects"
        self.projs.mkdir(parents=True)

        self.saved = {k: getattr(server, k) for k in (
            "DATA", "PROJECTS_DIR", "PROJECTS_JSON", "ACTIVE_JSON", "BACKUP_DIR",
            "AUTH_JSON", "VERSION_FILE", "TRASH_DIR", "PURGED_DIR")}
        server.DATA = self.sandbox
        server.PROJECTS_DIR = self.projs
        server.PROJECTS_JSON = self.sandbox / "projects.json"
        server.ACTIVE_JSON = self.sandbox / "active.json"
        server.BACKUP_DIR = self.sandbox / "backups"
        server.AUTH_JSON = self.sandbox / "auth.json"  # ไม่มี password → gate open (ไม่แตะ auth.json จริง)
        server.VERSION_FILE = self.sandbox / "VERSION"
        server.VERSION_FILE.write_text("1\n", encoding="utf-8")
        server.TRASH_DIR = self.sandbox / "trash"
        server.PURGED_DIR = self.sandbox / "trash_purged"

        # isolate encryption: tests seed/verify plaintext JSON ตรง ๆ
        # → pin key=None (degrade mode) — restore ใน tearDown
        import crypto_store
        self.saved_enc_key = crypto_store.get_key()
        crypto_store.set_key(None)

        # seed 2 projects
        for pid, name in (("sb-a", "โปรเจคทดสอบ A"), ("sb-b", "โปรเจคทดสอบ B")):
            root = self.projs / pid
            for sub in ("text", "chunks", "images", "audio", "video", "jobs", "other"):
                (root / sub).mkdir(parents=True)
            (root / "sources.json").write_text("[]", encoding="utf-8")
            (root / "notes.json").write_text("[]", encoding="utf-8")
        server.PROJECTS_JSON.write_text(json.dumps([
            {"id": "sb-a", "name": "โปรเจคทดสอบ A", "created_at": 1},
            {"id": "sb-b", "name": "โปรเจคทดสอบ B", "created_at": 2},
        ], ensure_ascii=False), encoding="utf-8")
        server.ACTIVE_JSON.write_text(json.dumps({"pid": "sb-a"}), encoding="utf-8")

        self.c = server.app.test_client()

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(server, k, v)
        import crypto_store
        crypto_store.set_key(getattr(self, "saved_enc_key", None))
        shutil.rmtree(self.sandbox, ignore_errors=True)

    # ---------- helpers ----------
    def seed_chat(self, pid="sb-a"):
        (self.projs / pid / "chat.json").write_text(json.dumps([
            {"role": "user", "content": "สวัสดี", "ts": 1750000000000},
            {"role": "assistant", "content": "ตอบกลับ", "cites": ["s1", "s2"], "ts": 1750000001000},
        ], ensure_ascii=False), encoding="utf-8")

    # ---------- projects ----------
    def test_projects_list(self):
        r = self.c.get("/api/projects")
        self.assertEqual(r.status_code, 200)
        ps = {p["id"]: p for p in r.get_json()["projects"]}
        self.assertIn("sb-a", ps)
        self.assertTrue(ps["sb-a"]["active"])
        self.assertFalse(ps["sb-b"]["active"])

    def test_project_create_activates_and_makes_dirs(self):
        r = self.c.post("/api/projects", json={"name": "ใหม่"})
        self.assertEqual(r.status_code, 200)
        pid = r.get_json()["project"]["id"]
        self.assertTrue((self.projs / pid / "text").is_dir())
        self.assertTrue((self.projs / pid / "sources.json").exists())
        self.assertEqual(json.loads(server.ACTIVE_JSON.read_text())["pid"], pid)
        lst = self.c.get("/api/projects").get_json()["projects"]
        self.assertEqual(len(lst), 3)

    def test_project_activate(self):
        r = self.c.post("/api/projects/activate", json={"id": "sb-b"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["active"], "sb-b")
        r = self.c.post("/api/projects/activate", json={"id": "nope"})
        self.assertEqual(r.status_code, 404)

    def test_project_rename(self):
        r = self.c.put("/api/projects/sb-b", json={"name": "ชื่อใหม่"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["project"]["name"], "ชื่อใหม่")
        self.assertEqual(self.c.put("/api/projects/sb-b", json={"name": "  "}).status_code, 400)

    def test_project_delete_soft(self):
        # soft-delete — โฟลเดอร์ย้ายเข้า trash/, entry คงอยู่ใน projects.json ติด deleted_at
        r = self.c.delete("/api/projects/sb-b")
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertTrue(d["trashed"])
        self.assertEqual(d["days"], 30)
        self.assertTrue(d["deleted_at"] > 0)
        self.assertEqual(d["active"], "sb-a")
        # โฟลเดอร์เดิมหาย, โฟลเดอร์ trash มี + sources.json ยังอยู่ครบ
        self.assertFalse((self.projs / "sb-b").exists())
        trashb = server.DATA / "trash" / "sb-b"
        self.assertTrue(trashb.is_dir())
        self.assertTrue((trashb / "sources.json").exists())
        # entry ยังอยู่ใน projects.json ติด deleted_at
        lst = json.loads(server.PROJECTS_JSON.read_text(encoding="utf-8"))
        b = next(x for x in lst if x["id"] == "sb-b")
        self.assertGreater(b["deleted_at"], 0)
        # list /api/projects ไม่แสดงโปรเจคใน trash
        ids = [p["id"] for p in self.c.get("/api/projects").get_json()["projects"]]
        self.assertNotIn("sb-b", ids)
        self.assertIn("sb-a", ids)
        # ลบซ้ำ → 400 (อยู่ใน trash แล้ว)
        self.assertEqual(self.c.delete("/api/projects/sb-b").status_code, 400)
        # deleting the last remaining LIVE project must be refused
        self.assertEqual(self.c.delete("/api/projects/sb-a").status_code, 400)

    def test_project_export_zip(self):
        self.seed_chat()
        (self.projs / "sb-a" / "chunks" / "x.json").write_text("[]", encoding="utf-8")
        (self.projs / "sb-a" / "jobs" / "y.json").write_text("{}", encoding="utf-8")
        r = self.c.get("/api/projects/sb-a/export")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["Content-Type"], "application/zip")
        z = zipfile.ZipFile(io.BytesIO(r.data))
        names = set(z.namelist())
        self.assertIn("chat.json", names)
        self.assertIn("notes.json", names)
        self.assertIn("sources.json", names)
        self.assertNotIn("chunks/x.json", names)
        self.assertNotIn("jobs/y.json", names)
        # zip content must contain the chat
        self.assertIn("สวัสดี", z.read("chat.json").decode("utf-8"))
        # unknown project
        self.assertEqual(self.c.get("/api/projects/zzz/export").status_code, 404)

    # ---------- chat history / export ----------
    def test_chat_history_roundtrip(self):
        r = self.c.post("/api/chat/history", json={"messages": [
            {"role": "user", "content": "ถาม"},
            {"role": "assistant", "content": "ตอบ", "cites": ["a", "b"]},
            {"role": "hacker", "content": "ต้องถูกบังคับเป็น user"},
            {"no_role": True},
        ]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["count"], 4)
        msgs = self.c.get("/api/chat/history").get_json()["messages"]
        self.assertEqual(msgs[0], {"role": "user", "content": "ถาม"})
        self.assertEqual(msgs[1]["cites"], ["a", "b"])
        self.assertEqual(msgs[2]["role"], "user")
        # invalid body
        self.assertEqual(self.c.post("/api/chat/history", json={"messages": "nope"}).status_code, 400)
        # clear
        self.assertEqual(self.c.delete("/api/chat/history").status_code, 200)
        self.assertEqual(self.c.get("/api/chat/history").get_json()["messages"], [])

    def test_chat_history_ts_roundtrip(self):
        # ts (epoch ms) ต้องรอดจากการ save → read (ระบบ search ตามวันที่พึ่งฟิลด์นี้)
        r = self.c.post("/api/chat/history", json={"messages": [
            {"role": "user", "content": "ถาม", "ts": 1750000000123},
            {"role": "assistant", "content": "ตอบ", "ts": 1750000000456, "cites": []},
            {"role": "user", "content": "เก่าไม่มี ts"},
            {"role": "user", "content": "ts เก๊อ", "ts": "not-a-number"},
        ]})
        self.assertEqual(r.status_code, 200)
        msgs = self.c.get("/api/chat/history").get_json()["messages"]
        self.assertEqual(msgs[0]["ts"], 1750000000123)
        self.assertEqual(msgs[1]["ts"], 1750000000456)
        self.assertNotIn("ts", msgs[2])          # ไม่มี ts → ไม่เพิ่ม
        self.assertNotIn("ts", msgs[3])          # ts ไม่เป็นตัวเลข → โดน drop
        # ts ในไฟล์ chat.json ตรงกัน
        ondisk = json.loads((self.projs / "sb-a" / "chat.json").read_text(encoding="utf-8"))
        self.assertEqual(ondisk[0]["ts"], 1750000000123)

    def test_chat_history_pinned_id_roundtrip(self):
        # pinned (bool) + id (stable key สำหรับปักหมุด) ต้องรอด save → read
        r = self.c.post("/api/chat/history", json={"messages": [
            {"role": "user", "content": "ถาม", "id": "mabc123"},
            {"role": "assistant", "content": "ตอบสำคัญ", "pinned": True, "id": "mdef456", "ts": 1750000002000},
            {"role": "assistant", "content": "ตอบธรรมดา", "pinned": False, "id": "mghi789"},
            {"role": "assistant", "content": "pinned เก๊อ", "pinned": "yes"},
            {"role": "assistant", "content": "id เก๊อ", "id": 12345},
        ]})
        self.assertEqual(r.status_code, 200)
        msgs = self.c.get("/api/chat/history").get_json()["messages"]
        self.assertEqual(msgs[0]["id"], "mabc123")
        self.assertIs(msgs[1]["pinned"], True)
        self.assertEqual(msgs[1]["id"], "mdef456")
        self.assertNotIn("pinned", msgs[2])        # pinned=False → ไม่เก็บ (default คือไม่ติดดาว)
        self.assertNotIn("pinned", msgs[3])        # pinned ไม่ใช่ bool → drop
        self.assertNotIn("id", msgs[4])            # id ไม่ใช่ string → drop
        # id ในไฟล์ chat.json ตรงกัน
        ondisk = json.loads((self.projs / "sb-a" / "chat.json").read_text(encoding="utf-8"))
        self.assertTrue(ondisk[1]["pinned"])
        self.assertEqual(ondisk[1]["id"], "mdef456")

    def test_chat_export_pinned_section(self):
        # คำตอบที่ติดดาวต้องถูกแยกไว้ส่วนต้นไฟล์ export (md + txt)
        (self.projs / "sb-a" / "chat.json").write_text(json.dumps([
            {"role": "user", "content": "ถาม", "ts": 1750000000000},
            {"role": "assistant", "content": "ตอบสำคัญ", "pinned": True, "id": "m1", "ts": 1750000001000},
            {"role": "assistant", "content": "ตอบธรรมดา", "ts": 1750000002000},
        ], ensure_ascii=False), encoding="utf-8")
        md = self.c.get("/api/chat/export").get_data(as_text=True)
        self.assertIn("⭐ คำตอบสำคัญ (1)", md)
        self.assertIn("ตอบสำคัญ", md)
        # ส่วนสำคัญต้องมาก่อนส่วนบทสนทนาทั้งหมด
        self.assertLess(md.index("⭐ คำตอบสำคัญ"), md.index("บทสนทนาทั้งหมด"))
        txt = self.c.get("/api/chat/export?format=txt").get_data(as_text=True)
        self.assertIn("⭐ คำตอบสำคัญ (1)", txt)
        # chat ไม่มี pinned → ไม่มีส่วนสำคัญ (แต่ยัง export ได้)
        (self.projs / "sb-a" / "chat.json").write_text(json.dumps([
            {"role": "user", "content": "ถาม"},
        ], ensure_ascii=False), encoding="utf-8")
        md2 = self.c.get("/api/chat/export").get_data(as_text=True)
        self.assertNotIn("คำตอบสำคัญ", md2)

    def test_projects_list_n_pinned(self):
        # list โปรเจคต้องมี n_pinned (badge ⭐N ใน UI)
        (self.projs / "sb-a" / "chat.json").write_text(json.dumps([
            {"role": "assistant", "content": "สำคัญ 1", "pinned": True},
            {"role": "assistant", "content": "สำคัญ 2", "pinned": True},
            {"role": "assistant", "content": "ธรรมดา"},
        ], ensure_ascii=False), encoding="utf-8")
        ps = self.c.get("/api/projects").get_json()["projects"]
        a = next(p for p in ps if p["id"] == "sb-a")
        b = next(p for p in ps if p["id"] == "sb-b")
        self.assertEqual(a["n_pinned"], 2)
        self.assertEqual(b["n_pinned"], 0)

    def test_chat_export_md(self):
        self.seed_chat()
        r = self.c.get("/api/chat/export")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.headers["Content-Type"].startswith("text/markdown"))
        body = r.get_data(as_text=True)
        self.assertIn("โปรเจคทดสอบ A", body)
        self.assertIn("## 🤖 AI", body)
        self.assertIn("[s1], [s2]", body)
        # ts → แสดงเวลาใน header (คำนวณแบบเดียวกับ server เพื่อให้ผ่านทุก timezone)
        import time as _t
        when = _t.strftime("%d/%m/%Y %H:%M", _t.localtime(1750000000000 / 1000.0))
        self.assertIn("· " + when, body)
        self.assertIn('filename="searchbook-', r.headers["Content-Disposition"])

    def test_chat_export_txt_and_errors(self):
        self.seed_chat()
        r = self.c.get("/api/chat/export?format=txt")
        self.assertTrue(r.headers["Content-Type"].startswith("text/plain"))
        self.assertEqual(self.c.get("/api/chat/export?format=pdf").status_code, 400)
        # empty chat → 404
        (self.projs / "sb-a" / "chat.json").write_text("[]", encoding="utf-8")
        self.assertEqual(self.c.get("/api/chat/export").status_code, 404)

    # ---------- tags ----------
    def test_source_tags_list_and_string(self):
        r = self.c.post("/api/sources", json={
            "kind": "text", "name": "doc1", "text": "เนื้อหาทดสอบ",
            "tags": ["การตลาด", "q3", "  "],
        })
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["source"]["tags"], ["การตลาด", "q3"])
        r = self.c.post("/api/sources", json={
            "kind": "text", "name": "doc2", "text": "อีกข้อความ",
            "tags": "a, b ,,c",
        })
        self.assertEqual(r.get_json()["source"]["tags"], ["a", "b", "c"])
        # empty text refused
        self.assertEqual(self.c.post("/api/sources", json={"kind": "text", "text": "  "}).status_code, 400)
        # sources persisted to sandbox only
        srcs = json.loads((self.projs / "sb-a" / "sources.json").read_text(encoding="utf-8"))
        self.assertEqual(len(srcs), 2)

    # ---------- r3: แก้ไขแหล่งข้อมูล (PATCH /api/sources/<sid>) ----------
    def _seed_url_source(self, pid="sb-a", sid="sburl0001", url="https://x.example.com", **extra):
        src = {"id": sid, "name": "url src", "type": "url", "url": url,
               "chars": 10, "added_at": "2026-01-01 00:00"}
        src.update(extra)
        (self.projs / pid / "sources.json").write_text(
            json.dumps([src], ensure_ascii=False), encoding="utf-8")
        (self.projs / pid / "text" / f"{sid}.txt").write_text(
            "เนื้อหาเดิมที่ยาวพอสำหรับทดสอบ", encoding="utf-8")
        return src

    def test_patch_source_name_tags(self):
        r = self.c.post("/api/sources", json={
            "kind": "text", "name": "เก่า", "text": "เนื้อหาข้อความเดิมที่ยาวพอ"})
        sid = r.get_json()["source"]["id"]
        r = self.c.patch(f"/api/sources/{sid}", json={"name": "ใหม่", "tags": ["a", "b"]})
        self.assertEqual(r.status_code, 200)
        src = r.get_json()["source"]
        self.assertEqual(src["name"], "ใหม่")
        self.assertEqual(src["tags"], ["a", "b"])
        # tags ว่าง → เคลียร์ tags
        r = self.c.patch(f"/api/sources/{sid}", json={"tags": ""})
        self.assertNotIn("tags", r.get_json()["source"])

    def test_patch_source_text_reindexes(self):
        r = self.c.post("/api/sources", json={
            "kind": "text", "name": "t", "text": "เนื้อหาเก่าที่ยาวพอสำหรับทดสอบ"})
        sid = r.get_json()["source"]["id"]
        # สร้าง chunk cache จากเนื้อหาเก่าก่อน
        chunks = server.get_chunks(sid)
        self.assertTrue(chunks)
        r = self.c.patch(f"/api/sources/{sid}", json={"text": "เนื้อหาใหม่ที่ยาวพอ"})
        self.assertEqual(r.status_code, 200)
        # chunk cache เก่าต้องถูกล้าง แล้ว build ใหม่จากเนื้อใหม่
        self.assertFalse(
            (server.PROJECTS_DIR / "sb-a" / "chunks" / f"{sid}.json").exists())
        chunks2 = server.get_chunks(sid)
        self.assertEqual(chunks2[0]["text"], "เนื้อหาใหม่ที่ยาวพอ")

    def test_patch_source_url_refetches(self):
        sid = self._seed_url_source(url="https://old.example.com")["id"]
        orig = server._refetch_url_source
        server._refetch_url_source = lambda src: ("เนื้อหาใหม่จาก URL ใหม่", None)
        try:
            r = self.c.patch(f"/api/sources/{sid}", json={"url": "https://new.example.com"})
        finally:
            server._refetch_url_source = orig
        self.assertEqual(r.status_code, 200)
        j = r.get_json()
        self.assertTrue(j["refetched"])
        self.assertEqual(j["source"]["url"], "https://new.example.com")
        self.assertIn("fetched_at", j["source"])
        self.assertEqual(
            (self.projs / "sb-a" / "text" / f"{sid}.txt").read_text(encoding="utf-8"),
            "เนื้อหาใหม่จาก URL ใหม่")
        self.assertFalse(
            (self.projs / "sb-a" / "chunks" / f"{sid}.json").exists())

    def test_patch_url_refetch_failure_keeps_old(self):
        sid = self._seed_url_source(sid="sburl0002")["id"]
        orig = server._refetch_url_source
        server._refetch_url_source = lambda src: (None, "ดึง URL ไม่ได้: DNS")
        try:
            r = self.c.patch(f"/api/sources/{sid}", json={"url": "https://bad.example.com"})
        finally:
            server._refetch_url_source = orig
        self.assertEqual(r.status_code, 502)
        # เนื้อหาเดิมไม่หาย + URL ไม่ได้ถูกเปลี่ยน
        self.assertEqual(
            (self.projs / "sb-a" / "text" / f"{sid}.txt").read_text(encoding="utf-8"),
            "เนื้อหาเดิมที่ยาวพอสำหรับทดสอบ")
        srcs = json.loads(
            (self.projs / "sb-a" / "sources.json").read_text(encoding="utf-8"))
        self.assertEqual(srcs[0]["url"], "https://x.example.com")

    def test_patch_auto_flag_toggle(self):
        sid = self._seed_url_source(sid="sburl0003")["id"]
        r = self.c.patch(f"/api/sources/{sid}", json={"auto": True})
        self.assertTrue(r.get_json()["source"].get("auto"))
        r = self.c.patch(f"/api/sources/{sid}", json={"auto": False})
        self.assertNotIn("auto", r.get_json()["source"])
        # text source — auto ถูก ignore
        r2 = self.c.post("/api/sources", json={
            "kind": "text", "name": "t", "text": "เนื้อหาข้อความที่ยาวพอ"})
        sid2 = r2.get_json()["source"]["id"]
        r3 = self.c.patch(f"/api/sources/{sid2}", json={"auto": True})
        self.assertNotIn("auto", r3.get_json()["source"])

    def test_patch_source_errors(self):
        self.assertEqual(
            self.c.patch("/api/sources/nope", json={"name": "x"}).status_code, 404)
        self.assertEqual(
            self.c.patch("/api/sources/nope", json={}).status_code, 400)
        r = self.c.post("/api/sources", json={
            "kind": "text", "name": "t", "text": "เนื้อหาข้อความที่ยาวพอ"})
        sid = r.get_json()["source"]["id"]
        self.assertEqual(
            self.c.patch(f"/api/sources/{sid}", json={"name": "  "}).status_code, 400)
        self.assertEqual(
            self.c.patch(f"/api/sources/{sid}", json={"text": "  "}).status_code, 400)

    # ---------- r1: auto refresh แหล่ง URL (background loop) ----------
    def test_add_url_source_auto_flag(self):
        class FakeResp:
            headers = {"Content-Type": "text/html; charset=utf-8"}
            text = "<html><head><title>test page</title></head><body>" + "A" * 200 + "</body></html>"

            def raise_for_status(self):
                pass
        orig = server.requests.get
        server.requests.get = lambda *a, **k: FakeResp()
        try:
            r = self.c.post("/api/sources", json={
                "kind": "url", "url": "https://example.com/p", "auto": True})
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.get_json()["source"].get("auto"))
            r = self.c.post("/api/sources", json={
                "kind": "url", "url": "https://example.com/q", "auto": False})
        finally:
            server.requests.get = orig
        self.assertFalse(r.get_json()["source"].get("auto"))

    def test_auto_refresh_tick_updates_all_projects(self):
        # 2 โปรเจค (active + inactive) — loop ต้อง cover ทั้งสอง
        self._seed_url_source(pid="sb-a", sid="sbauto001", auto=True)
        self._seed_url_source(pid="sb-b", sid="sbauto002", auto=True)
        # seed chunk cache เก่า — loop ต้องล้าง
        for sid in ("sbauto001", "sbauto002"):
            pid = "sb-a" if sid == "sbauto001" else "sb-b"
            (self.projs / pid / "chunks" / f"{sid}.json").write_text(
                json.dumps([{"start": 0, "end": 5, "text": "stale"}]), encoding="utf-8")
        calls = []

        def fake_refetch(src):
            calls.append(src["id"])
            return ("เนื้อหาใหม่ล่าสุดที่ยาวพอ", None)
        orig = server._refetch_url_source
        server._refetch_url_source = fake_refetch
        try:
            stats = server._auto_refresh_tick()
        finally:
            server._refetch_url_source = orig
        self.assertEqual(sorted(calls), ["sbauto001", "sbauto002"])
        self.assertEqual(len(stats), 2)
        for pid, sid in (("sb-a", "sbauto001"), ("sb-b", "sbauto002")):
            self.assertEqual(
                (self.projs / pid / "text" / f"{sid}.txt").read_text(encoding="utf-8"),
                "เนื้อหาใหม่ล่าสุดที่ยาวพอ")
            self.assertFalse(
                (self.projs / pid / "chunks" / f"{sid}.json").exists())
            srcs = json.loads(
                (self.projs / pid / "sources.json").read_text(encoding="utf-8"))
            self.assertEqual(srcs[0]["chars"], len("เนื้อหาใหม่ล่าสุดที่ยาวพอ"))
            self.assertIn("fetched_at", srcs[0])
            self.assertTrue(srcs[0].get("auto"))  # flag ยังคงอยู่

    def test_auto_refresh_tick_skips_non_auto_and_keeps_on_failure(self):
        (self.projs / "sb-a" / "sources.json").write_text(json.dumps([
            {"id": "sbauto003", "name": "no auto", "type": "url",
             "url": "https://y.example.com", "chars": 10, "added_at": "2026-01-01 00:00"},
            {"id": "sbauto004", "name": "auto fail", "type": "url",
             "url": "https://z.example.com", "chars": 10, "added_at": "2026-01-01 00:00",
             "auto": True},
        ], ensure_ascii=False), encoding="utf-8")
        (self.projs / "sb-a" / "text" / "sbauto003.txt").write_text(
            "เนื้อหาเดิมที่ยาวพอสำหรับทดสอบ", encoding="utf-8")
        (self.projs / "sb-a" / "text" / "sbauto004.txt").write_text(
            "เนื้อหาเดิมที่ยาวพอสำหรับทดสอบ", encoding="utf-8")

        def fake_refetch(src):
            if src["id"] == "sbauto004":
                return None, "ดึง URL ไม่ได้: 404"
            return ("ไม่ควรเกิดขึ้น", None)
        orig = server._refetch_url_source
        server._refetch_url_source = fake_refetch
        try:
            stats = server._auto_refresh_tick()
        finally:
            server._refetch_url_source = orig
        self.assertEqual(stats, [])
        # source ที่ไม่เปิด auto — ไม่ถูกแตะ
        self.assertEqual(
            (self.projs / "sb-a" / "text" / "sbauto003.txt").read_text(encoding="utf-8"),
            "เนื้อหาเดิมที่ยาวพอสำหรับทดสอบ")
        # source auto ที่ fetch fail — เนื้อหาเดิมคงอยู่
        self.assertEqual(
            (self.projs / "sb-a" / "text" / "sbauto004.txt").read_text(encoding="utf-8"),
            "เนื้อหาเดิมที่ยาวพอสำหรับทดสอบ")

    # ---------- r4: refresh interval settings + toast hook ----------
    def test_settings_refresh_interval_default_and_update(self):
        old = server.SETTINGS_JSON
        server.SETTINGS_JSON = self.sandbox / "settings.json"
        try:
            # default 1 ชม.
            self.assertEqual(self.c.get("/api/settings").get_json()["refresh_interval"], 3600)
            # update → 3 ชม. (persist)
            r = self.c.put("/api/settings", json={"refresh_interval": 10800})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.get_json()["refresh_interval"], 10800)
            self.assertEqual(
                json.loads(server.SETTINGS_JSON.read_text(encoding="utf-8"))["refresh_interval"],
                10800)
            self.assertEqual(self.c.get("/api/settings").get_json()["refresh_interval"], 10800)
            # ค่าไม่ถูกต้อง → 400
            self.assertEqual(
                self.c.put("/api/settings", json={"refresh_interval": 999}).status_code, 400)
        finally:
            server.SETTINGS_JSON = old

    def test_lm_status_includes_auto_refresh(self):
        orig = server._lm_server_up, server._lm_loaded_models
        server._lm_server_up = lambda: True
        server._lm_loaded_models = lambda: []
        try:
            d = self.c.get("/api/lm/status").get_json()
            self.assertIn("auto_refresh", d)
            self.assertEqual(d["auto_refresh"]["interval"], 3600)
            self.assertIn("last_ts", d["auto_refresh"])
            self.assertIn("last_changed", d["auto_refresh"])
        finally:
            server._lm_server_up, server._lm_loaded_models = orig

    # ---------- r4: log rotation (copytruncate — launchd ถือ FD) ----------
    def test_rotate_one_log(self):
        old_max = server.LOG_ROTATE_MAX
        server.LOG_ROTATE_MAX = 100  # ลด threshold เพื่อทดสอบ
        try:
            log = self.sandbox / "fake.err.log"
            log.write_text("x" * 300, encoding="utf-8")
            inode_before = log.stat().st_ino
            server._rotate_one_log(log)
            # truncate in-place (inode เดิม — FD ของ launchd ยัง valid) + สำเนา .1 ครบ
            self.assertEqual(log.stat().st_size, 0)
            self.assertEqual(log.stat().st_ino, inode_before)
            self.assertEqual((self.sandbox / "fake.err.log.1").read_text(encoding="utf-8"), "x" * 300)
            # รอบสอง: .1 → .2, .1 ใหม่
            log.write_text("y" * 300, encoding="utf-8")
            server._rotate_one_log(log)
            self.assertEqual((self.sandbox / "fake.err.log.2").read_text(encoding="utf-8"), "x" * 300)
            self.assertEqual((self.sandbox / "fake.err.log.1").read_text(encoding="utf-8"), "y" * 300)
            # เล็กกว่า threshold → ไม่ rotate
            log.write_text("z", encoding="utf-8")
            server._rotate_one_log(log)
            self.assertEqual(log.read_text(encoding="utf-8"), "z")
            self.assertEqual((self.sandbox / "fake.err.log.1").read_text(encoding="utf-8"), "y" * 300)
        finally:
            server.LOG_ROTATE_MAX = old_max

    # ---------- LM Studio ----------
    def test_lm_status_endpoint_shape(self):
        orig_up, orig_models = server._lm_server_up, server._lm_loaded_models
        server._lm_server_up = lambda: True
        server._lm_loaded_models = lambda: [("qwen/qwen3.8-27b", "idle", True)]
        try:
            r = self.c.get("/api/lm/status")
        finally:
            server._lm_server_up, server._lm_loaded_models = orig_up, orig_models
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertTrue(d["up"])
        self.assertEqual(d["loaded"], [{"model": "qwen/qwen3.8-27b", "status": "idle", "vision": True}])
        self.assertIn("url", d)
        self.assertIn("default", d)

    def test_lm_status_down(self):
        orig_up, orig_models = server._lm_server_up, server._lm_loaded_models
        server._lm_server_up = lambda: False
        try:
            d = self.c.get("/api/lm/status").get_json()
        finally:
            server._lm_server_up, server._lm_loaded_models = orig_up, orig_models
        self.assertFalse(d["up"])
        self.assertEqual(d["loaded"], [])

    def test_lm_loaded_models_parses_lms_json(self):
        fake = self.sandbox / "fake-lms"
        fake.write_text(FAKE_LMS, encoding="utf-8")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
        old = os.environ.get("LMSTUDIO_BIN")
        os.environ["LMSTUDIO_BIN"] = str(fake)
        try:
            out = server._lm_loaded_models()
        finally:
            if old is None:
                os.environ.pop("LMSTUDIO_BIN", None)
            else:
                os.environ["LMSTUDIO_BIN"] = old
        self.assertEqual(out[0], ("qwen/test-7b", "idle", True))
        self.assertEqual(out[1][0], "no-status-model")

    def test_lm_start_endpoint(self):
        orig_start, orig_up = server._lm_start_server, server._lm_server_up
        server._lm_start_server = lambda port=None: {"ok": True, "stdout": "fake start", "stderr": ""}
        server._lm_server_up = lambda: False
        try:
            r = self.c.post("/api/lm/start")
        finally:
            server._lm_start_server, server._lm_server_up = orig_start, orig_up
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertTrue(d["ok"])
        self.assertFalse(d["up"])
        self.assertIn("elapsed", d)

    # ---------- health ----------
    def test_frontend_served(self):
        r = self.c.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"SearchBook", r.data)

    # ---------- digest (FEAT s2) ----------
    def _today_str(self):
        return time.strftime("%Y-%m-%d")

    def test_digest_today_counts(self):
        now_ms = int(time.time() * 1000)
        (self.projs / "sb-a" / "chat.json").write_text(json.dumps([
            {"role": "user", "content": "คำถามวันนี้", "ts": now_ms},
            {"role": "assistant", "content": "คำตอบวันนี้", "ts": now_ms + 1000},
            {"role": "user", "content": "คำถามเก่า", "ts": 1750000000000},
        ], ensure_ascii=False), encoding="utf-8")
        (self.projs / "sb-a" / "sources.json").write_text(json.dumps([
            {"id": "n1", "name": "แหล่งใหม่", "type": "text", "added_at": self._today_str() + " 09:00"},
            {"id": "o1", "name": "แหล่งเก่า", "type": "text", "added_at": "2020-01-01 09:00"},
        ], ensure_ascii=False), encoding="utf-8")
        r = self.c.get("/api/digest")
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertEqual(d["pid"], "sb-a")
        self.assertEqual(d["date"], self._today_str())
        self.assertEqual(d["n_questions"], 1)
        self.assertEqual(d["n_answers"], 1)
        self.assertEqual(d["n_new_sources"], 1)
        self.assertEqual(d["questions"][0]["content"], "คำถามวันนี้")
        self.assertEqual(d["new_sources"][0]["id"], "n1")

    def test_digest_other_pid_readonly(self):
        now_ms = int(time.time() * 1000)
        (self.projs / "sb-b" / "chat.json").write_text(json.dumps([
            {"role": "user", "content": "ถามใน B", "ts": now_ms},
        ], ensure_ascii=False), encoding="utf-8")
        r = self.c.get("/api/digest?pid=sb-b")
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertEqual(d["pid"], "sb-b")
        self.assertEqual(d["n_questions"], 1)
        # active (sb-a) ต้องไม่ปนมา
        r2 = self.c.get("/api/digest")
        self.assertEqual(r2.get_json()["n_questions"], 0)

    def test_digest_unknown_pid_404(self):
        r = self.c.get("/api/digest?pid=zzz-nope")
        self.assertEqual(r.status_code, 404)


# ================= Trash (soft-delete 30 วัน) tests =================
# DELETE /api/projects/<pid> = soft-delete (โฟลเดอร์ → data/trash/, entry ติด
# deleted_at ใน projects.json). กู้คืนได้ via /restore, ลบจริง via /permanent,
# และ auto-purge เมื่อครบ 30 วัน (โฟลเดอร์ → data/trash_purged/ + entry หาย).
# ทุก test ใช้ sandbox — ไม่แตะ data/ จริง.

class SearchBookTrashTest(unittest.TestCase):
    def setUp(self):
        self.sandbox = Path(tempfile.mkdtemp(prefix="searchbook-trash-test-"))
        self.projs = self.sandbox / "projects"
        self.projs.mkdir(parents=True)
        self.saved = {k: getattr(server, k) for k in (
            "DATA", "PROJECTS_DIR", "PROJECTS_JSON", "ACTIVE_JSON", "BACKUP_DIR",
            "AUTH_JSON", "TRASH_DIR", "PURGED_DIR")}
        server.DATA = self.sandbox
        server.PROJECTS_DIR = self.projs
        server.PROJECTS_JSON = self.sandbox / "projects.json"
        server.ACTIVE_JSON = self.sandbox / "active.json"
        server.BACKUP_DIR = self.sandbox / "backups"
        server.AUTH_JSON = self.sandbox / "auth.json"  # gate open
        server.TRASH_DIR = self.sandbox / "trash"
        server.PURGED_DIR = self.sandbox / "trash_purged"

        import crypto_store
        self.saved_enc_key = crypto_store.get_key()
        crypto_store.set_key(None)

        # seed 2 projects with content (sources + notes)
        for pid, name in (("t-a", "Trash A"), ("t-b", "Trash B")):
            root = self.projs / pid
            for sub in ("text", "chunks", "images", "audio", "video", "jobs", "other"):
                (root / sub).mkdir(parents=True)
            (root / "sources.json").write_text(
                json.dumps([{"id": "s1", "name": "src", "type": "text"}],
                           ensure_ascii=False), encoding="utf-8")
            (root / "notes.json").write_text("[]", encoding="utf-8")
            (root / "text" / "doc.txt").write_text("content-" + pid, encoding="utf-8")
        server.PROJECTS_JSON.write_text(json.dumps([
            {"id": "t-a", "name": "Trash A", "created_at": 1},
            {"id": "t-b", "name": "Trash B", "created_at": 2},
        ], ensure_ascii=False), encoding="utf-8")
        server.ACTIVE_JSON.write_text(json.dumps({"pid": "t-a"}), encoding="utf-8")
        self.c = server.app.test_client()

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(server, k, v)
        import crypto_store
        crypto_store.set_key(getattr(self, "saved_enc_key", None))
        shutil.rmtree(self.sandbox, ignore_errors=True)

    def _projects_json(self):
        return json.loads(server.PROJECTS_JSON.read_text(encoding="utf-8"))

    def _trash_by_id(self, pid):
        return next((p for p in self.c.get("/api/trash").get_json()["projects"]
                     if p["id"] == pid), None)

    def test_trash_empty_initially(self):
        d = self.c.get("/api/trash").get_json()
        self.assertEqual(d["projects"], [])
        self.assertEqual(d["days"], 30)

    def test_delete_moves_folder_and_flags_entry(self):
        r = self.c.delete("/api/projects/t-b")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["trashed"])
        self.assertFalse((self.projs / "t-b").exists())
        self.assertTrue((server.TRASH_DIR / "t-b" / "sources.json").exists())
        self.assertEqual((server.TRASH_DIR / "t-b" / "text" / "doc.txt")
                         .read_text(encoding="utf-8"), "content-t-b")
        b = next(p for p in self._projects_json() if p["id"] == "t-b")
        self.assertGreater(b["deleted_at"], 0)
        self.assertEqual(b["deleted_name"], "Trash B")
        self.assertNotIn("t-b", [p["id"] for p in
                                 self.c.get("/api/projects").get_json()["projects"]])

    def test_trash_list_shape_and_counts(self):
        self.c.delete("/api/projects/t-b")
        t = self._trash_by_id("t-b")
        self.assertIsNotNone(t)
        self.assertEqual(t["name"], "Trash B")
        self.assertEqual(t["n_sources"], 1)
        self.assertEqual(t["n_notes"], 0)
        self.assertGreater(t["deleted_at"], 0)
        self.assertGreater(t["expires_at"], t["deleted_at"])
        self.assertEqual(t["days_left"], 30)

    def test_trash_sorted_newest_first(self):
        self.c.delete("/api/projects/t-b")
        time.sleep(1.1)  # ให้ deleted_at ต่างกันชัด (sort key)
        # สร้าง + ลบ t-c (สร้างใหม่ id สุ่ม)
        r = self.c.post("/api/projects", json={"name": "Trash C"}).get_json()
        pidc = r["project"]["id"]
        self.c.delete("/api/projects/" + pidc)
        ids = [p["id"] for p in self.c.get("/api/trash").get_json()["projects"]]
        self.assertEqual(ids[0], pidc)
        self.assertEqual(ids[1], "t-b")

    def test_restore_roundtrip(self):
        self.c.delete("/api/projects/t-b")
        # ข้อมูลใน trash ยังครบ
        self.assertTrue((server.TRASH_DIR / "t-b" / "text" / "doc.txt").exists())
        r = self.c.post("/api/projects/t-b/restore")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        # โฟลเดอร์กลับมาที่เดิม + เนื้อหาครบ
        self.assertTrue((self.projs / "t-b" / "text" / "doc.txt").exists())
        self.assertEqual((self.projs / "t-b" / "text" / "doc.txt")
                         .read_text(encoding="utf-8"), "content-t-b")
        self.assertFalse((server.TRASH_DIR / "t-b").exists())
        # entry กลับเป็น live (ไม่มี deleted_at) + กลับมาใน list
        b = next(p for p in self._projects_json() if p["id"] == "t-b")
        self.assertNotIn("deleted_at", b)
        ids = [p["id"] for p in self.c.get("/api/projects").get_json()["projects"]]
        self.assertIn("t-b", ids)
        self.assertIsNone(self._trash_by_id("t-b"))
        # ลบ → restore ซ้ำได้ (cycle)
        self.c.delete("/api/projects/t-b")
        self.assertEqual(self.c.post("/api/projects/t-b/restore").status_code, 200)

    def test_restore_errors(self):
        # ยังไม่ถูก delete → ไม่อยู่ใน trash → 404
        self.assertEqual(self.c.post("/api/projects/t-b/restore").status_code, 404)
        self.c.delete("/api/projects/t-b")
        # entry มีแต่โฟลเดอร์หาย (จำลองถูกลบจาก disk) → 404
        shutil.rmtree(server.TRASH_DIR / "t-b")
        self.assertEqual(self.c.post("/api/projects/t-b/restore").status_code, 404)

    def test_restore_conflict_when_live_id_exists(self):
        self.c.delete("/api/projects/t-b")
        # จำลองกรณีที่ id ถูกใช้ใหม่ — โฟลเดอร์ projects/t-b มีอยู่แล้ว → 409
        # (กัน restore ทับข้อมูลของโปรเจคใหม่)
        (self.projs / "t-b").mkdir(parents=True)
        self.assertEqual(self.c.post("/api/projects/t-b/restore").status_code, 409)
        # entry trash ยังอยู่ครบ (ไม่ได้โดนแตะ)
        self.assertIsNotNone(self._trash_by_id("t-b"))

    def test_permanent_delete(self):
        self.c.delete("/api/projects/t-b")
        self.assertTrue((server.TRASH_DIR / "t-b").exists())
        r = self.c.delete("/api/projects/t-b/permanent")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        # โฟลเดอร์ trash + entry หายจริง
        self.assertFalse((server.TRASH_DIR / "t-b").exists())
        self.assertNotIn("t-b", [p["id"] for p in self._projects_json()])
        self.assertIsNone(self._trash_by_id("t-b"))
        # โปรเจคอื่นไม่ได้รับผลกระทบ
        self.assertIn("t-a", [p["id"] for p in self._projects_json()])

    def test_permanent_delete_unknown_404(self):
        self.assertEqual(self.c.delete("/api/projects/nope/permanent").status_code, 404)
        # entry อยู่แต่ยังไม่ได้ delete (ไม่ trashed) → 404 เช่นกัน
        self.assertEqual(self.c.delete("/api/projects/t-a/permanent").status_code, 404)

    def test_purge_moves_expired_to_purged_dir(self):
        self.c.delete("/api/projects/t-b")
        # ย้อนเวลา deleted_at กลับไป 31 วัน
        lst = self._projects_json()
        for p in lst:
            if p["id"] == "t-b":
                p["deleted_at"] = time.time() - 31 * 86400
        server.PROJECTS_JSON.write_text(json.dumps(lst, ensure_ascii=False),
                                        encoding="utf-8")
        moved = server._purge_expired_trash()
        self.assertIn("Trash B", moved)
        # โฟลเดอร์ย้าย → trash_purged/ (ข้อมูลยังอยู่ — ไม่ได้ลบ)
        self.assertFalse((server.TRASH_DIR / "t-b").exists())
        self.assertTrue((server.PURGED_DIR / "t-b" / "text" / "doc.txt").exists())
        # entry หายจาก projects.json
        self.assertNotIn("t-b", [p["id"] for p in self._projects_json()])
        self.assertIn("t-a", [p["id"] for p in self._projects_json()])

    def test_purge_keeps_recent_and_live(self):
        # trashed แต่ยังไม่ครบ 30 วัน → อยู่ต่อ; live project ไม่ถูกแตะ
        self.c.delete("/api/projects/t-b")
        moved = server._purge_expired_trash()
        self.assertEqual(moved, [])
        self.assertIn("t-b", [p["id"] for p in self._projects_json()])
        self.assertIn("t-a", [p["id"] for p in self._projects_json()])
        self.assertTrue((server.TRASH_DIR / "t-b").exists())

    def test_purge_endpoint(self):
        self.c.delete("/api/projects/t-b")
        r = self.c.post("/api/trash/purge")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["purged"], [])
        # ย้อนเวลา 31 วัน แล้ว purge ผ่าน endpoint
        lst = self._projects_json()
        for p in lst:
            if p["id"] == "t-b":
                p["deleted_at"] = time.time() - 31 * 86400
        server.PROJECTS_JSON.write_text(json.dumps(lst, ensure_ascii=False),
                                        encoding="utf-8")
        r = self.c.post("/api/trash/purge")
        self.assertEqual(r.get_json()["purged"], ["Trash B"])
        self.assertTrue((server.PURGED_DIR / "t-b").is_dir())

    def test_purge_keeps_entry_when_rename_fails(self):
        # สร้าง collision ที่ trash_purged/ ทิ้งไว้ก่อน → rename ไม่ลง →
        # entry ต้องถูกเก็บไว้ purge ซ้ำรอบหน้า (ข้อมูลไม่หลุด)
        self.c.delete("/api/projects/t-b")
        lst = self._projects_json()
        for p in lst:
            if p["id"] == "t-b":
                p["deleted_at"] = time.time() - 31 * 86400
        server.PROJECTS_JSON.write_text(json.dumps(lst, ensure_ascii=False),
                                        encoding="utf-8")
        (server.PURGED_DIR / "t-b").mkdir(parents=True)  # collision
        server._purge_expired_trash()
        self.assertIn("t-b", [p["id"] for p in self._projects_json()],
                      "entry must be kept for next purge attempt")
        self.assertTrue((server.TRASH_DIR / "t-b").exists(),
                        "source data must survive a failed rename")

    def test_permanent_delete_active_reassigns_active(self):
        # active ชี้ที่ t-b (live) → delete (active.json ถูกย้ายไป t-a) → permanent
        server.ACTIVE_JSON.write_text(json.dumps({"pid": "t-b"}), encoding="utf-8")
        self.c.delete("/api/projects/t-b")
        self.assertEqual(json.loads(server.ACTIVE_JSON.read_text())["pid"], "t-a")
        r = self.c.delete("/api/projects/t-b/permanent")
        self.assertEqual(r.status_code, 200)
        # active.json ต้องไม่ dangling (ชี้ไป live project)
        ap = json.loads(server.ACTIVE_JSON.read_text())["pid"]
        self.assertIn(ap, [p["id"] for p in self._projects_json()])

    def test_activate_trashed_refused(self):
        self.c.delete("/api/projects/t-b")
        r = self.c.post("/api/projects/activate", json={"id": "t-b"})
        self.assertEqual(r.status_code, 400)
        # active ไม่ถูกเปลี่ยน
        self.assertEqual(json.loads(server.ACTIVE_JSON.read_text())["pid"], "t-a")

    def test_active_pid_fallback_when_dangling(self):
        # active.json ชี้ไป pid ที่หายไปแล้ว → fallback ไป live project แรก
        server.ACTIVE_JSON.write_text(json.dumps({"pid": "zzz-gone"}),
                                      encoding="utf-8")
        self.assertEqual(server._active_pid(), "t-a")
        # ไม่มี live เลย (ทั้งคู่ trashed — set ตรง ๆ กัน guard สุดท้าย) → "default"
        lst = self._projects_json()
        for p in lst:
            p["deleted_at"] = time.time()
        server.PROJECTS_JSON.write_text(json.dumps(lst, ensure_ascii=False),
                                        encoding="utf-8")
        self.assertEqual(server._active_pid(), "default")


# ================= Encryption-at-rest tests =================
# Dedicated class with its own 32-byte key (NOT the real .env key) so it is
# self-contained and never touches real user data. Restores global key in tearDown.

import crypto_store as _cs  # noqa: E402


class SearchBookEncryptionTest(unittest.TestCase):
    KEY = b"\x5a" * 32  # test-only key (32 bytes)

    def setUp(self):
        self.sandbox = Path(tempfile.mkdtemp(prefix="searchbook-enc-test-"))
        self.projs = self.sandbox / "projects"
        self.projs.mkdir(parents=True)
        self.saved = {k: getattr(server, k) for k in (
            "DATA", "PROJECTS_DIR", "PROJECTS_JSON", "ACTIVE_JSON", "BACKUP_DIR",
            "AUTH_JSON", "VERSION_FILE")}
        server.DATA = self.sandbox
        server.PROJECTS_DIR = self.projs
        server.PROJECTS_JSON = self.sandbox / "projects.json"
        server.ACTIVE_JSON = self.sandbox / "active.json"
        server.BACKUP_DIR = self.sandbox / "backups"
        server.AUTH_JSON = self.sandbox / "auth.json"  # ไม่มี password → gate open (ไม่แตะ auth.json จริง)
        server.VERSION_FILE = self.sandbox / "VERSION"
        server.VERSION_FILE.write_text("1\n", encoding="utf-8")
        self.saved_key = _cs.get_key()
        _cs.set_key(self.KEY)
        root = self.projs / "e-a"
        for sub in ("text", "chunks", "images", "audio", "video", "jobs", "other"):
            (root / sub).mkdir(parents=True)
        (root / "sources.json").write_text("[]", encoding="utf-8")
        (root / "notes.json").write_text("[]", encoding="utf-8")
        server.PROJECTS_JSON.write_text(json.dumps([
            {"id": "e-a", "name": "E A", "created_at": 1}
        ], ensure_ascii=False), encoding="utf-8")
        server.ACTIVE_JSON.write_text(json.dumps({"pid": "e-a"}), encoding="utf-8")
        self.c = server.app.test_client()

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(server, k, v)
        _cs.set_key(self.saved_key)
        shutil.rmtree(self.sandbox, ignore_errors=True)

    def test_encrypt_bytes_roundtrip_and_magic(self):
        blob = _cs.encrypt_bytes("hello".encode(), self.KEY)
        self.assertTrue(_cs.is_encrypted(blob))
        self.assertTrue(blob.startswith(_cs.MAGIC))
        self.assertNotIn(b"hello", blob)
        self.assertEqual(_cs.decrypt_bytes(blob, self.KEY), b"hello")

    def test_encrypt_content_degrades_without_key(self):
        _cs.set_key(None)
        out = _cs.encrypt_content(b"plain")
        self.assertEqual(out, b"plain")
        self.assertEqual(_cs.decrypt_content(out), b"plain")

    def test_write_read_text_file_roundtrip(self):
        p = self.projs / "e-a" / "text"
        p.mkdir(parents=True, exist_ok=True)
        target = p / "secret.txt"
        text = "เนื้อหาลับ Thai 🤫"
        _cs.write_text_file(target, text)
        blob = target.read_bytes()
        self.assertTrue(_cs.is_encrypted(blob), "on-disk must be ciphertext")
        self.assertNotIn(text.encode(), blob)
        self.assertEqual(_cs.read_text_file(target), text)

    def test_read_text_file_backward_compat_plaintext(self):
        # ไฟล์ plaintext เก่าต้องอ่านได้เหมือนเดิม (auto-detect ทั้งมี/ไม่มี key)
        target = self.projs / "e-a" / "text" / "old.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("legacy plain", encoding="utf-8")
        self.assertEqual(_cs.read_text_file(target), "legacy plain")

    def test_read_text_file_missing_raises(self):
        with self.assertRaises(FileNotFoundError):
            _cs.read_text_file(self.projs / "e-a" / "nope.txt")

    def test_migrate_project_converts_plaintext(self):
        root = self.projs / "e-a"
        (root / "sources.json").write_text("[]", encoding="utf-8")
        (root / "text").mkdir(exist_ok=True)
        (root / "text" / "a.txt").write_text("A content", encoding="utf-8")
        n = _cs.migrate_project(root, self.KEY)
        self.assertGreaterEqual(n, 2)
        self.assertTrue(_cs.is_encrypted((root / "sources.json").read_bytes()))
        self.assertTrue(_cs.is_encrypted((root / "text" / "a.txt").read_bytes()))
        self.assertEqual(_cs.read_text_file(root / "text" / "a.txt"), "A content")
        # idempotent — run again ไม่แปลงเพิ่ม
        self.assertEqual(_cs.migrate_project(root, self.KEY), 0)

    def test_api_chat_history_roundtrip_encrypted(self):
        # API save → on-disk ciphertext → API read คืน plaintext
        self.c.post("/api/projects/activate", json={"id": "e-a"})
        r = self.c.post("/api/chat/history", json={"messages": [
            {"role": "user", "content": "ถามลับ", "ts": 1},
        ]})
        self.assertEqual(r.status_code, 200)
        chatp = self.projs / "e-a" / "chat.json"
        blob = chatp.read_bytes()
        self.assertTrue(_cs.is_encrypted(blob), "chat.json on-disk must be ciphertext")
        self.assertNotIn("ถามลับ".encode(), blob)
        msgs = self.c.get("/api/chat/history").get_json()["messages"]
        self.assertEqual(msgs[0]["content"], "ถามลับ")

    def test_export_zip_is_plaintext(self):
        # export ต้อง decrypt — zip ไม่มี ciphertext
        root = self.projs / "e-a"
        (root / "text").mkdir(exist_ok=True)
        (root / "text" / "doc.txt").write_text("exportable text", encoding="utf-8")
        _cs.migrate_project(root, self.KEY)
        r = self.c.get("/api/projects/e-a/export")
        self.assertEqual(r.status_code, 200)
        z = zipfile.ZipFile(io.BytesIO(r.data))
        self.assertIn("text/doc.txt", z.namelist())
        data = z.read("text/doc.txt")
        self.assertEqual(data, b"exportable text")
        self.assertFalse(data.startswith(_cs.MAGIC))


# ================= Auth + Touch ID (biometric) tests =================
# Password auth + Touch ID login endpoints. Uses a FAKE touchid_helper (a small
# Python script speaking the exact same protocol as the real Swift helper —
# ECDSA P-256, "OK <raw64hex>" / exit 0, "reject" → exit 5) so the suite is
# hermetic and NEVER spawns a real Touch ID prompt. Real data/ is never touched.
#
# The fake signs with cryptography and emits RAW 64-byte r||s (matching Swift
# CryptoKit rawRepresentation), exercising the exact same DER-encoding path in
# server._biom_verify_signature that the production Swift helper hits.

FAKE_TID_HELPER = '''#!/usr/bin/env python3
import os, sys
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode == "probe":
        print("CAPABLE")
        return 0
    if mode == "verify":
        if os.environ.get("FAKE_TID_REJECT"):
            print("user cancelled", file=sys.stderr)
            return 5
        chal = sys.argv[2]
        key_path = sys.argv[3]
        with open(key_path, "rb") as f:
            priv = serialization.load_der_private_key(f.read(), password=None)
        der = priv.sign(bytes.fromhex(chal), ec.ECDSA(hashes.SHA256()))
        r, s = decode_dss_signature(der)
        raw = r.to_bytes(32, "big") + s.to_bytes(32, "big")
        print("OK " + raw.hex())
        return 0
    return 3


if __name__ == "__main__":
    sys.exit(main())
'''


class SearchBookAuthTest(unittest.TestCase):
    PW = "correct-horse-battery"
    PW2 = "new-password-999"

    def setUp(self):
        self.sandbox = Path(tempfile.mkdtemp(prefix="searchbook-auth-test-"))
        self.projs = self.sandbox / "projects"
        self.projs.mkdir(parents=True)
        self.saved = {k: getattr(server, k) for k in (
            "DATA", "PROJECTS_DIR", "PROJECTS_JSON", "ACTIVE_JSON", "BACKUP_DIR",
            "AUTH_JSON", "BIOM_KEY", "ENV_PATH", "AUDIT_JSON", "VERSION_FILE",
            "_BIOM_CAPABLE_CACHE")}
        server.DATA = self.sandbox
        server.PROJECTS_DIR = self.projs
        server.PROJECTS_JSON = self.sandbox / "projects.json"
        server.ACTIVE_JSON = self.sandbox / "active.json"
        server.BACKUP_DIR = self.sandbox / "backups"
        server.AUTH_JSON = self.sandbox / "auth.json"
        server.AUDIT_JSON = self.sandbox / "audit.json"
        server.BIOM_KEY = self.sandbox / "biometric.key"
        server.ENV_PATH = self.sandbox / ".env"
        server.VERSION_FILE = self.sandbox / "VERSION"
        server.VERSION_FILE.write_text("1\n", encoding="utf-8")
        server._BIOM_CAPABLE_CACHE = [None, 0.0]

        # fake hermetic Touch ID helper (shebang → the venv python running the
        # tests, so `cryptography` resolves)
        fake_src = FAKE_TID_HELPER.replace("#!/usr/bin/env python3",
                                           "#!" + sys.executable, 1)
        self.helper = self.sandbox / "fake_touchid_helper"
        self.helper.write_text(fake_src, encoding="utf-8")
        self.helper.chmod(self.helper.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
        self.saved_helper_env = os.environ.get("SEARCHBOOK_TID_HELPER")
        os.environ["SEARCHBOOK_TID_HELPER"] = str(self.helper)

        server._SESSIONS.revoke_all()

        # seed 1 project
        root = self.projs / "a1"
        for sub in ("text", "chunks", "images", "audio", "video", "jobs", "other"):
            (root / sub).mkdir(parents=True)
        (root / "sources.json").write_text("[]", encoding="utf-8")
        (root / "notes.json").write_text("[]", encoding="utf-8")
        server.PROJECTS_JSON.write_text(json.dumps([
            {"id": "a1", "name": "P A", "created_at": 1}], ensure_ascii=False), encoding="utf-8")
        server.ACTIVE_JSON.write_text(json.dumps({"pid": "a1"}), encoding="utf-8")

        self.c = server.app.test_client()

        # isolate encryption (not the focus of these tests)
        import crypto_store as _csx
        self.saved_enc_key = _csx.get_key()
        _csx.set_key(None)

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(server, k, v)
        if self.saved_helper_env is None:
            os.environ.pop("SEARCHBOOK_TID_HELPER", None)
        else:
            os.environ["SEARCHBOOK_TID_HELPER"] = self.saved_helper_env
        os.environ.pop("FAKE_TID_REJECT", None)
        import crypto_store as _csy
        _csy.set_key(getattr(self, "saved_enc_key", None))
        shutil.rmtree(self.sandbox, ignore_errors=True)

    # ---------- helpers ----------
    def _setup_pw(self, pw=None):
        pw = pw or self.PW
        r = self.c.post("/api/auth/setup", json={"password": pw, "password2": pw})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        return r.get_json()

    def _login(self, pw=None, client=None):
        cl = client or self.c
        r = cl.post("/api/auth/login", json={"password": pw or self.PW})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        return r

    def _auth_doc(self):
        return json.loads(server.AUTH_JSON.read_text(encoding="utf-8"))

    # ---------- initial / open state ----------
    def test_status_initially_open(self):
        d = self.c.get("/api/auth/status").get_json()
        self.assertFalse(d["enabled"])
        # open mode → /api/projects works with no credentials
        self.assertEqual(self.c.get("/api/projects").status_code, 200)

    # ---------- setup ----------
    def test_setup_stores_hash_not_plaintext(self):
        r = self._setup_pw()
        self.assertTrue(r.get("api_token"))
        doc = self._auth_doc()
        blob = server.AUTH_JSON.read_text(encoding="utf-8")
        self.assertNotIn(self.PW, blob, "password must never be stored in plaintext")
        self.assertEqual(doc["algo"], "pbkdf2_sha256")
        self.assertGreater(doc["iterations"], 100000)
        # token synced to sandbox .env for cron
        env = (self.sandbox / ".env").read_text(encoding="utf-8")
        self.assertIn("SEARCHBOOK_API_TOKEN=" + doc["api_token"], env)

    def test_setup_validation(self):
        self.assertEqual(self.c.post("/api/auth/setup",
                                     json={"password": "ab", "password2": "ab"}).status_code, 400)
        self.assertEqual(self.c.post("/api/auth/setup",
                                     json={"password": self.PW, "password2": "different"}).status_code, 400)

    def test_setup_twice_refused(self):
        self._setup_pw()
        self.assertEqual(self.c.post("/api/auth/setup",
                                     json={"password": self.PW2, "password2": self.PW2}).status_code, 409)

    # ---------- gate ----------
    def test_gate_blocks_after_setup(self):
        self._setup_pw()
        fresh = server.app.test_client()  # no cookie
        r = fresh.get("/api/projects")
        self.assertEqual(r.status_code, 401)
        self.assertTrue(r.get_json().get("auth_required"))
        # public auth paths stay open
        self.assertEqual(fresh.get("/api/auth/status").status_code, 200)
        self.assertEqual(fresh.get("/api/auth/biometric-status").status_code, 200)

    def test_login_wrong_password_401(self):
        self._setup_pw()
        self.assertEqual(self.c.post("/api/auth/login",
                                     json={"password": "wrong-pw"}).status_code, 401)

    def test_login_correct_sets_session(self):
        self._setup_pw()
        self._login()
        self.assertEqual(self.c.get("/api/projects").status_code, 200)

    def test_logout_revokes_session(self):
        self._setup_pw()
        self._login()
        self.assertEqual(self.c.post("/api/auth/logout").status_code, 200)
        # same client: cookie cleared → gate blocks again
        self.assertEqual(self.c.get("/api/projects").status_code, 401)

    # ---------- api token ----------
    def test_api_token_bypasses_gate(self):
        d = self._setup_pw()
        tok = d["api_token"]
        fresh = server.app.test_client()
        r = fresh.get("/api/projects", headers={"X-SearchBook-Token": tok})
        self.assertEqual(r.status_code, 200)
        bad = fresh.get("/api/projects", headers={"X-SearchBook-Token": "deadbeef"})
        self.assertEqual(bad.status_code, 401)

    # ---------- change password ----------
    def test_change_password_revokes_all(self):
        d = self._setup_pw()
        old_tok = d["api_token"]
        self._login()
        # wrong old password
        self.assertEqual(self.c.post("/api/auth/change", json={
            "old_password": "nope", "new_password": self.PW2, "new_password2": self.PW2}).status_code, 400)
        # correct
        r = self.c.post("/api/auth/change", json={
            "old_password": self.PW, "new_password": self.PW2, "new_password2": self.PW2})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json().get("relogin"))
        # old session cookie now invalid
        self.assertEqual(self.c.get("/api/projects").status_code, 401)
        # old api token dead, new token works
        fresh = server.app.test_client()
        self.assertEqual(fresh.get("/api/projects",
                                   headers={"X-SearchBook-Token": old_tok}).status_code, 401)
        new_tok = self._auth_doc()["api_token"]
        self.assertNotEqual(new_tok, old_tok)
        self.assertEqual(fresh.get("/api/projects",
                                   headers={"X-SearchBook-Token": new_tok}).status_code, 200)
        # relogin with the new password
        self._login(pw=self.PW2, client=fresh)
        self.assertEqual(fresh.get("/api/projects").status_code, 200)


class SearchBookBiometricTest(SearchBookAuthTest):
    """Touch ID endpoints — reuses the auth sandbox + fake helper."""

    def _enroll(self):
        r = self.c.post("/api/auth/biometric-enroll")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        return r.get_json()

    # ---------- status ----------
    def test_status_initial(self):
        d = self.c.get("/api/auth/biometric-status").get_json()
        self.assertFalse(d["enabled"])
        self.assertFalse(d["enrolled"])
        self.assertTrue(d["capable"], "fake helper must report CAPABLE")

    # ---------- enroll ----------
    def test_enroll_requires_password(self):
        # no password set at all → 400
        self.assertEqual(self.c.post("/api/auth/biometric-enroll").status_code, 400)

    def test_enroll_requires_login(self):
        self._setup_pw()
        fresh = server.app.test_client()  # logged out
        self.assertEqual(fresh.post("/api/auth/biometric-enroll").status_code, 401)

    def test_enroll_creates_keypair(self):
        self._setup_pw()
        self._login()
        self._enroll()
        self.assertTrue(server.BIOM_KEY.exists())
        self.assertEqual(stat.S_IMODE(server.BIOM_KEY.stat().st_mode), 0o600,
                         "private key file must be 0600")
        doc = self._auth_doc()
        self.assertTrue(doc.get("biom_pub"))
        d = self.c.get("/api/auth/biometric-status").get_json()
        self.assertTrue(d["enrolled"])

    # ---------- login ----------
    def test_login_not_enrolled(self):
        self._setup_pw()
        self.assertEqual(self.c.post("/api/auth/biometric-login").status_code, 400)

    def test_login_success_sets_session(self):
        self._setup_pw()
        self._login()
        self._enroll()
        # fresh client (logged out) signs in via Touch ID
        fresh = server.app.test_client()
        r = fresh.post("/api/auth/biometric-login")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertTrue(r.get_json().get("ok"))
        # now authorized
        self.assertEqual(fresh.get("/api/projects").status_code, 200)

    def test_login_rejected_scan(self):
        self._setup_pw()
        self._login()
        self._enroll()
        os.environ["FAKE_TID_REJECT"] = "1"
        try:
            fresh = server.app.test_client()
            r = fresh.post("/api/auth/biometric-login")
            self.assertEqual(r.status_code, 401)
            self.assertEqual(r.get_json().get("code"), 5)
        finally:
            os.environ.pop("FAKE_TID_REJECT", None)

    # ---------- disenroll ----------
    def test_disenroll_removes_key(self):
        self._setup_pw()
        self._login()
        self._enroll()
        self.assertTrue(server.BIOM_KEY.exists())
        r = self.c.post("/api/auth/biometric-disenroll")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(server.BIOM_KEY.exists())
        self.assertFalse(self._auth_doc().get("biom_pub"))
        self.assertFalse(self.c.get("/api/auth/biometric-status").get_json()["enrolled"])


class SearchBookAuditHealthTest(SearchBookAuthTest):
    """Audit trail, login lockout and /api/health.

    Server design: audit = JSON array in data/audit.json (chmod 600,
    entries {ts,event,ok,ip}); lockout = 5 wrong logins -> 429 + locked for
    LOCKOUT_SECS (15 min); /api/health is public with auth/lm_studio/disk_free_gb.
    """

    def setUp(self):
        super().setUp()
        server._LOCK["fails"] = 0
        server._LOCK["until"] = 0.0

    def tearDown(self):
        server._LOCK["fails"] = 0
        server._LOCK["until"] = 0.0
        super().tearDown()

    def test_health_public_and_shape(self):
        self._setup_pw()
        r = self.c.get("/api/health")
        self.assertEqual(r.status_code, 200)
        j = r.get_json()
        self.assertTrue(j["ok"])
        for k in ("auth", "lm_studio", "disk_free_gb"):
            self.assertIn(k, j)
        self.assertTrue(j["auth"]["enabled"])
        self.assertEqual(j["auth"]["lock_remaining"], 0)
        self.assertIn("up", j["lm_studio"])
        self.assertIn("any_loaded", j["lm_studio"])

    def test_health_lm_down_is_still_ok(self):
        self._setup_pw()
        # point LM Studio at a dead port -> up False, but health is still 200
        saved = server.LM_STUDIO_URL
        server.LM_STUDIO_URL = "http://127.0.0.1:1/v1"
        try:
            j = self.c.get("/api/health").get_json()
            self.assertTrue(j["ok"])
            self.assertFalse(j["lm_studio"]["up"])
        finally:
            server.LM_STUDIO_URL = saved

    def test_audit_file_permissions_and_entries(self):
        self._setup_pw()
        r = self.c.post("/api/auth/login", json={"password": self.PW})
        self.assertEqual(r.status_code, 200)
        r = self.c.post("/api/auth/login", json={"password": "nope"})
        self.assertEqual(r.status_code, 401)
        self.assertTrue(server.AUDIT_JSON.exists())
        self.assertEqual(server.AUDIT_JSON.stat().st_mode & 0o777, 0o600)
        events = json.loads(server.AUDIT_JSON.read_text(encoding="utf-8"))
        self.assertIsInstance(events, list)
        self.assertIn("setup", [e["event"] for e in events])
        logins = [e for e in events if e["event"] == "login"]
        self.assertTrue(any(e["ok"] for e in logins))
        self.assertTrue(any(not e["ok"] for e in logins))
        self.assertTrue(all(e.get("ts") for e in events))
        self.assertFalse(any("password" in e for e in events),
                         "audit entries must never contain secrets")

    def test_audit_endpoint_requires_auth(self):
        self._setup_pw()
        c2 = server.app.test_client()  # fresh client — no session cookie
        self.assertEqual(c2.get("/api/auth/audit").status_code, 401)
        r = self.c.get("/api/auth/audit")
        self.assertEqual(r.status_code, 200)
        j = r.get_json()
        self.assertIn("events", j)
        self.assertGreaterEqual(len(j["events"]), 1)
        # newest first
        self.assertGreaterEqual(j["events"][0]["ts"], j["events"][-1]["ts"])

    def test_lockout_after_five_failures(self):
        self._setup_pw()
        for _ in range(4):
            r = self.c.post("/api/auth/login", json={"password": "bad"})
            self.assertEqual(r.status_code, 401)
        # 5th wrong -> locked (429)
        r = self.c.post("/api/auth/login", json={"password": "bad"})
        self.assertEqual(r.status_code, 429)
        self.assertTrue(r.get_json().get("locked"))
        # 6th: even the RIGHT password is rejected while locked
        r = self.c.post("/api/auth/login", json={"password": self.PW})
        self.assertEqual(r.status_code, 429)
        j = r.get_json()
        self.assertTrue(j.get("locked"))
        self.assertGreater(j.get("remaining", 0), 0)
        # status surface shows the countdown
        st = self.c.get("/api/auth/status").get_json()
        self.assertGreater(st["lock_remaining"], 0)
        # health also reports the lock
        self.assertGreater(
            self.c.get("/api/health").get_json()["auth"]["lock_remaining"], 0)
        # lock cleared -> a successful login works and resets the counter
        server._lock_reset()
        self.assertEqual(
            self.c.post("/api/auth/login", json={"password": self.PW}).status_code,
            200)
        self.assertEqual(server._LOCK["fails"], 0)

    def test_lockout_expiry_allows_login_again(self):
        self._setup_pw()
        for _ in range(5):
            self.c.post("/api/auth/login", json={"password": "bad"})
        self.assertGreater(server._LOCK["until"], time.time())
        # fast-forward past the lockout window
        server._LOCK["until"] = time.time() - 1
        r = self.c.post("/api/auth/login", json={"password": self.PW})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(server._LOCK["fails"], 0)
        self.assertEqual(
            self.c.get("/api/auth/status").get_json()["lock_remaining"], 0)

    def test_setup_is_not_blocked_by_lockout(self):
        # fresh password setup must work even while a lockout is active —
        # setup has no password to check, so it is never subject to lockout
        server._LOCK["until"] = time.time() + 60
        server.AUDIT_JSON.unlink(missing_ok=True)
        self._setup_pw("brand-new-pw")  # must succeed while locked
        # login itself is still locked — let it expire, then it works
        server._LOCK["until"] = 0.0
        r = self.c.post("/api/auth/login", json={"password": "brand-new-pw"})
        self.assertEqual(r.status_code, 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
