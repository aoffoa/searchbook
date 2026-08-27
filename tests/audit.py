#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Full audit SearchBook — run all independent checks, print report.

Reflects the CURRENT app state (2026-08-24):
  * Layout: left = project list (#projList), center = chat, right = sources (#srcList)
  * 2 user projects (test, Mansion) — no "default" project
  * Chat is stateless streaming via POST /api/chat/stream (history is client-side)
  * Health = GET /api/status (not /api/health); OCR is via LM vision on upload (no /api/ocr)
  * Backups live in data/backups/*.tar.gz (not data/*.bak)
  * .env holds ONLY local LM Studio keys (no external LLM/OCR keys)
"""
import json, os, re, subprocess, urllib.request
from collections import Counter

D = "/Users/aof/Desktop/LMSTUDIO/SearchBook"
PROTECTED = ["a821f46953", "b314af2d09"]  # must always exist

ok, warn, fail = [], [], []
def check(label, cond, detail=""):
    (ok if cond else (fail if "HARD" in label else warn)).append(f"{label} {detail}")

# ---------- 1) index.html structure ----------
html = open(os.path.join(D, "static/index.html"), encoding="utf-8").read()
scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
open("/tmp/sb_full_audit.js", "w", encoding="utf-8").write("\n;\n".join(scripts))
# real HTML only (strip <script> bodies so JS template-string ids don't count as elements)
nojs = re.sub(r"<script.*?</script>", "", html, flags=re.S)

check("A1-no CALCDBG", "CALCDBG" not in html and "__cdb" not in html)
tb = html.index('<header class="topbar">'); tb_end = html.index('</header>')
btn_at = html.index('id="calcPipBtn"')
check("A2-topbar calc button", 'id="calcPipBtn"' in html and tb < btn_at < tb_end, f"header[{tb}:{tb_end}] btn@{btn_at}")
check("A2b-calcPipBtn not position:fixed", not re.search(r"#calcPipBtn\{position:fixed", html))
check("A2c-calcPip floating kept", re.search(r"#calcPip\{position:fixed;right:18px;bottom:18px", html) is not None)
check("A3-askAi reads chatInput", re.search(r'if\(!text\) text = \(\$\("#chatInput"\)\.value', html) is not None,
      "fix present" if re.search(r'if\(!text\) text = \(\$\("#chatInput"\)\.value', html) else "MISSING!")
check("A3b-askAi abort signal", "signal: ac.signal" in html)
check("A3c-askAi AbortError msg", 'AI ค้างนานเกิน 3 นาที' in html)
check("A3d-askAi finally resets chatBusy", re.search(r'finally\{\s*chatBusy = false', html) is not None or ("chatBusy = false; chatBtn.disabled = false" in html))
# duplicate IDs — check real HTML elements only (not JS template strings)
ids = re.findall(r'id="([^"]+)"', nojs)
dups = {k: v for k, v in Counter(ids).items() if v > 1}
check("A4-no duplicate element IDs", not dups, str(dups) if dups else "")
# required element ids present (current layout)
for eid in ["projList", "srcList", "ovProj", "projName", "projCreate", "projNewBtn",
            "ovDelProj", "delProjConfirm", "ovBackup", "ovYt",
            "calcPip", "calcPipBtn", "calcExpr", "calcMain", "calcKeys",
            "chatInput", "sendBtn", "chatMsgs", "chatWelcome", "viewBacklink",
            "cmpQuestion", "toast"]:
    check(f"A5-has #{eid}", f'id="{eid}"' in nojs)

# ---------- 2) JS syntax ----------
r = subprocess.run(["node", "--check", "/tmp/sb_full_audit.js"], capture_output=True, text=True)
check("A6-JS syntax node --check", r.returncode == 0, r.stderr[:200] if r.returncode else "")

# ---------- 3) server.py ----------
sp = open(os.path.join(D, "server.py"), encoding="utf-8").read()
check("B1-server uses local LM Studio", "LM_STUDIO_URL" in sp and "1235" in sp)
# external LLM/OCR check
ext = []
for pat, name in [("openai.com", "openai"), ("api.openai", "openai"), ("anthropic", "anthropic"),
                  ("huggingface.co/api", "hf-infer"), ("replicate.com", "replicate"),
                  ("googleapis.com/vision", "gcp-vision"), ("ocr.space", "ocrspace"),
                  ("tesseract", "tesseract(LOCAL-OK)")]:
    if pat in sp:
        ext.append(name)
bad = [e for e in ext if "OK" not in e]
check("B2-no external LLM/OCR APIs", not bad, str(ext))
# key endpoints that actually exist now (route strings as written in server.py)
for ep in ["/api/chat/stream", "/api/image-compare", "/api/sources/<sid>/refetch",
           'delete("/api/projects/<pid>")', "/api/sources", "/api/status",
           'post("/api/projects")', "/api/projects/activate"]:
    check(f"B3-has {ep}", ep in sp)
r2 = subprocess.run(["python3", "-m", "py_compile", os.path.join(D, "server.py")], capture_output=True, text=True)
check("B4-server.py compiles", r2.returncode == 0, r2.stderr[:200] if r2.returncode else "")

# ---------- 4) env ----------
env = open(os.path.join(D, ".env"), encoding="utf-8").read()
check("C1-.env has local LM url+model", "LM_STUDIO_URL" in env and "LM_STUDIO_MODEL" in env)
# no external LLM/OCR keys (only local lm-studio placeholder allowed)
check("C2-.env no external keys",
      not re.search(r"OPENAI_API_KEY|ANTHROPIC_API_KEY|REPLICATE_API_TOKEN|GROQ_API_KEY|CEREBRAS_API_KEY|LLAMA_API_KEY", env))

# ---------- 5) data integrity ----------
pj = json.load(open(os.path.join(D, "data/projects.json")))
projs = pj if isinstance(pj, list) else pj.get("projects", [])
pids = {p["id"] for p in projs}
names = {p["name"] for p in projs}
check("D1-registry has >=2 projects", len(projs) >= 2, f"found {len(projs)}: {sorted(names)}")
check("D2-test project exists", "test" in names)
check("D3-Mansion project exists", any("Mansion" in n for n in names))
for pp in PROTECTED:
    check(f"D3b-protected {pp} exists", pp in pids)
active = json.load(open(os.path.join(D, "data/active.json")))
act_id = active.get("active") or active.get("pid")
check("D5-active is a registered project", act_id in pids, f"active={act_id}")
# disk projects
disk = [d for d in os.listdir(os.path.join(D, "data/projects")) if not d.startswith(".")]
check("D6-disk folders cover registry", all(pid in disk for pid in pids), f"disk={sorted(disk)}")
def count_src(pid):
    base = os.path.join(D, "data/projects", pid)
    if not os.path.isdir(base):
        return -1
    n = 0
    for sub in os.listdir(base):
        p2 = os.path.join(base, sub)
        if os.path.isdir(p2):
            n += len([f for f in os.listdir(p2) if f.endswith((".txt", ".png", ".jpg", ".jpeg", ".webp", ".mp3", ".wav", ".pdf", ".md"))])
    return n
for p in projs:
    n = count_src(p["id"])
    check(f"D7-{p['name']} sources on disk", n >= 0, f"{n} sources")
# backups
baks = sorted(os.listdir(os.path.join(D, "data", "backups"))) if os.path.isdir(os.path.join(D, "data", "backups")) else []
check("D8-backups exist", len(baks) > 0, f"{len(baks)} backup(s): {baks[-3:]}")

# ---------- 6) server live ----------
# auth token (data/auth.json) — live API checks need it now that auth is on
try:
    _AUTH_TOKEN = json.load(open(os.path.join(D, "data/auth.json"))).get("api_token", "")
except Exception:
    _AUTH_TOKEN = ""
def http(path, method="GET", timeout=8):
    req = urllib.request.Request(f"http://127.0.0.1:8000{path}", method=method)
    if _AUTH_TOKEN:
        req.add_header("X-SearchBook-Token", _AUTH_TOKEN)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()[:4000]
    except Exception as e:
        return None, str(e)
st, body = http("/api/status")
lm_up = st == 200 and isinstance(body, bytes) and b'"up":true' in body
check("E1-server /api/status + LM up", lm_up, f"status={st} body={str(body)[:80]!r}")
st, _ = http("/api/projects")
check("E2-/api/projects", st == 200, f"status={st}")
st, body = http("/")
check("E3-/ serves index", st == 200 and isinstance(body, bytes) and b"calcPipBtn" in body, "index has calc btn")
st, body = http("/api/models")
check("E4-/api/models lists LM models", st == 200 and isinstance(body, bytes) and b"models" in body, f"status={st}")

# venv check
r3 = subprocess.run(["bash", "-c", f"cd {D} && ./.venv/bin/python3 -c 'import flask; print(flask.__version__)'"], capture_output=True, text=True)
check("E5-venv flask", r3.returncode == 0, r3.stdout.strip() or r3.stderr[:100])

print("=" * 60)
print(f"PASS ({len(ok)}):")
for x in ok: print("  ", x)
print(f"WARN ({len(warn)}):")
for x in warn: print("  ", x)
print(f"FAIL ({len(fail)}):")
for x in fail: print("  ", x)
print("=" * 60)
print("TOTAL:", len(ok) + len(warn) + len(fail), "| pass", len(ok), "| warn", len(warn), "| fail", len(fail))
