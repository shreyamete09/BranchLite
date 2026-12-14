import base64
import hashlib
import http.client
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

import docx
from PIL import Image

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR / "gui"))
import collaborate_db as db
import server as srv
from server import BranchLiteHandler


def make_sample_docx(title: str, paragraph_text: str, extra_row: str = None) -> bytes:
    doc = docx.Document()
    doc.add_heading(title, level=1)
    doc.add_heading("Section 1: Overview", level=2)
    p = doc.add_paragraph(paragraph_text + " ")
    r_bold = p.add_run("bold emphasis")
    r_bold.bold = True
    p.add_run(" and ")
    r_italic = p.add_run("italic note")
    r_italic.italic = True
    p.add_run(".")

    doc.add_paragraph("First bullet item", style="List Bullet")
    doc.add_paragraph("Second bullet item", style="List Bullet")

    tbl = doc.add_table(rows=2 + (1 if extra_row else 0), cols=2)
    tbl.cell(0, 0).text = "Metric"
    tbl.cell(0, 1).text = "Value"
    tbl.cell(1, 0).text = "Throughput"
    tbl.cell(1, 1).text = "99.4%"
    if extra_row:
        tbl.cell(2, 0).text = "Revision"
        tbl.cell(2, 1).text = extra_row

    # Embed a tiny valid PNG image
    img = Image.new("RGB", (12, 12), color=(91, 60, 196))
    img_buf = io.BytesIO()
    img.save(img_buf, format="PNG")
    img_buf.seek(0)
    doc.add_picture(img_buf)

    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def make_sample_pdf() -> bytes:
    return (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >> endobj\n"
        b"xref\n0 4\n0000000000 65535 f \n"
        b"trailer << /Size 4 /Root 1 0 R >>\nstartxref\n190\n%%EOF\n"
    )


def call_raw(method, path, body=None, token=None, repo_id=None):
    headers = {}
    raw = b""
    if body is not None:
        headers["Content-Type"] = "application/json"
        raw = json.dumps(body).encode("utf-8")
        headers["Content-Length"] = str(len(raw))
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if repo_id:
        headers["X-Repo-Id"] = repo_id

    wfile = io.BytesIO()
    meta = {"code": 200, "headers": {}}

    handler = BranchLiteHandler.__new__(BranchLiteHandler)
    handler.rfile = io.BytesIO(raw)
    handler.wfile = wfile
    handler.headers = headers
    handler.path = path
    handler.command = method
    handler.send_response = lambda code, msg=None: meta.__setitem__("code", code)
    handler.send_header = lambda k, v: meta["headers"].__setitem__(k.lower(), v)
    handler.end_headers = lambda: None
    handler.send_error = lambda code, msg=None, exp=None: (
        meta.__setitem__("code", code),
        wfile.write(json.dumps({"error": msg or f"HTTP {code}"}).encode("utf-8")),
    )

    if method == "GET":
        handler.do_GET()
    elif method == "POST":
        handler.do_POST()
    else:
        raise ValueError(method)

    return meta["code"], meta["headers"], wfile.getvalue()


def call_json(method, path, body=None, token=None, repo_id=None):
    code, hdrs, raw_bytes = call_raw(method, path, body=body, token=token, repo_id=repo_id)
    text = raw_bytes.decode("utf-8", errors="replace")
    return code, hdrs, (json.loads(text) if text else {})


def _force_rmtree(path: Path):
    if not path.exists():
        return
    srv._safe_rmtree(path)


def cleanup_user(user_id):
    if not user_id:
        return
    conn = db.get_db()
    try:
        repos = [r["id"] for r in conn.execute("SELECT id FROM repositories WHERE owner_id = ?", (user_id,)).fetchall()]
        for rid in repos:
            for q in (
                "DELETE FROM shares WHERE file_id IN (SELECT id FROM shared_files WHERE repo_id = ?)",
                "DELETE FROM shared_files WHERE repo_id = ?",
            ):
                try:
                    conn.execute(q, (rid,))
                except Exception:
                    pass
        for q in (
            "DELETE FROM repositories WHERE owner_id = ?",
            "DELETE FROM sessions WHERE user_id = ?",
            "DELETE FROM notifications WHERE user_id = ?",
            "DELETE FROM users WHERE id = ?",
        ):
            try:
                conn.execute(q, (user_id,))
            except Exception:
                pass
        conn.commit()
    finally:
        conn.close()
    _force_rmtree(db.REPOS_DIR / user_id)


def run_backend_and_security_tests():
    db.init_db()
    ts = int(time.time() * 1000) % 1000000
    uid_a = None
    uid_b = None
    passed = 0

    try:
        # Setup User A & User B
        _, _, reg_a = call_json("POST", "/api/auth/register", {
            "username": f"docx_uA_{ts}",
            "email": f"docx_a_{ts}@example.com",
            "password": "Password123!",
            "display_name": "Docx Tester A"
        })
        assert reg_a.get("success"), reg_a
        tok_a = reg_a["token"]
        uid_a = reg_a["user"]["id"]

        _, _, reg_b = call_json("POST", "/api/auth/register", {
            "username": f"docx_uB_{ts}",
            "email": f"docx_b_{ts}@example.com",
            "password": "Password123!",
            "display_name": "Docx Tester B"
        })
        assert reg_b.get("success"), reg_b
        tok_b = reg_b["token"]
        uid_b = reg_b["user"]["id"]

        _, _, rc = call_json("POST", "/api/collab/repo_create", {"name": "docx-test-repo", "description": "DOCX QA"}, token=tok_a)
        assert rc.get("success"), rc
        repo_a = rc["repository"]["id"]
        passed += 1

        # 1. Generate & upload real RESEARCH_PAPER.docx (v1)
        docx_v1 = make_sample_docx("BranchLite Research Paper", "Version 1 introduction with", extra_row="v1.0")
        sha_v1 = hashlib.sha256(docx_v1).hexdigest()

        c, _, up = call_json("POST", "/api/upload", {
            "filename": "RESEARCH_PAPER.docx",
            "content_b64": base64.b64encode(docx_v1).decode("ascii")
        }, token=tok_a, repo_id=repo_a)
        assert c == 200 and up.get("success"), up

        # Also check working disk file byte identity directly
        disk_path = db.get_repo_storage_dir(uid_a, repo_a) / "RESEARCH_PAPER.docx"
        assert disk_path.read_bytes() == docx_v1
        passed += 1

        # 2. Preview RESEARCH_PAPER.docx -> HTML preview, never binary/XML garbage
        c, _, prev = call_json("POST", "/api/file_content", {"type": "working", "file": "RESEARCH_PAPER.docx"}, token=tok_a, repo_id=repo_a)
        assert c == 200 and prev.get("success"), prev
        assert prev["preview_type"] == "docx", prev
        assert prev["is_binary"] is True
        assert prev["content"] == ""
        assert prev["size"] == len(docx_v1)
        html = prev["html"]
        assert "<h1>BranchLite Research Paper</h1>" in html
        assert "<h2>Section 1: Overview</h2>" in html
        assert "<strong>bold emphasis</strong>" in html
        assert "<em>italic note</em>" in html
        assert "<table>" in html and "Throughput" in html and "99.4%" in html
        assert "<li>First bullet item</li>" in html
        assert "data:image/png;base64," in html
        assert "[Content_Types].xml" not in html and "word/document.xml" not in html
        passed += 1

        # 3. Download original RESEARCH_PAPER.docx and check Word OOXML validity + SHA-256
        c, hdrs, dl_bytes = call_raw("GET", "/api/file/download?file=RESEARCH_PAPER.docx&type=working", token=tok_a, repo_id=repo_a)
        assert c == 200
        assert hdrs.get("x-content-type-options") == "nosniff"
        assert "attachment;" in hdrs.get("content-disposition", "") and "RESEARCH_PAPER.docx" in hdrs.get("content-disposition", "")
        assert hashlib.sha256(dl_bytes).hexdigest() == sha_v1
        reopened = docx.Document(io.BytesIO(dl_bytes))
        assert reopened.paragraphs[0].text == "BranchLite Research Paper"
        assert reopened.tables[0].cell(1, 0).text == "Throughput"
        passed += 1

        # 4. Commit v1 -> create branch -> update DOCX (v2) -> commit v2
        _, _, add_r = call_json("POST", "/api/execute", {"args": ["add", "RESEARCH_PAPER.docx"]}, token=tok_a, repo_id=repo_a)
        assert add_r["returncode"] == 0, add_r
        _, _, com1 = call_json("POST", "/api/execute", {"args": ["commit", "-m", "Add research paper v1"]}, token=tok_a, repo_id=repo_a)
        assert com1["returncode"] == 0, com1

        call_json("POST", "/api/execute", {"args": ["branch", "rev2"]}, token=tok_a, repo_id=repo_a)
        call_json("POST", "/api/execute", {"args": ["checkout", "rev2"]}, token=tok_a, repo_id=repo_a)

        docx_v2 = make_sample_docx("BranchLite Research Paper v2", "Version 2 updated text with", extra_row="v2.0")
        sha_v2 = hashlib.sha256(docx_v2).hexdigest()
        call_json("POST", "/api/upload", {
            "filename": "RESEARCH_PAPER.docx",
            "content_b64": base64.b64encode(docx_v2).decode("ascii")
        }, token=tok_a, repo_id=repo_a)
        call_json("POST", "/api/execute", {"args": ["add", "RESEARCH_PAPER.docx"]}, token=tok_a, repo_id=repo_a)
        call_json("POST", "/api/execute", {"args": ["commit", "-m", "Update research paper v2"]}, token=tok_a, repo_id=repo_a)
        passed += 1

        # 5. Verify per-file history & historical commit download + preview
        c, _, hist = call_json("GET", "/api/file/history?file=RESEARCH_PAPER.docx&scope=all", token=tok_a, repo_id=repo_a)
        assert c == 200 and hist["success"] and len(hist["history"]) >= 2, hist
        v1_cid = hist["history"][-1]["commit_id"]
        v2_cid = hist["history"][0]["commit_id"]

        c, _, prev_v1 = call_json("POST", "/api/file_content", {"type": "commit", "id": v1_cid, "file": "RESEARCH_PAPER.docx"}, token=tok_a, repo_id=repo_a)
        assert c == 200 and "BranchLite Research Paper</h1>" in prev_v1["html"]
        c, _, prev_v2 = call_json("POST", "/api/file_content", {"type": "commit", "id": v2_cid, "file": "RESEARCH_PAPER.docx"}, token=tok_a, repo_id=repo_a)
        assert c == 200 and "BranchLite Research Paper v2</h1>" in prev_v2["html"]

        c, _, dl_v1 = call_raw("GET", f"/api/file/download?file=RESEARCH_PAPER.docx&type=commit&id={v1_cid}", token=tok_a, repo_id=repo_a)
        assert c == 200 and hashlib.sha256(dl_v1).hexdigest() == sha_v1
        passed += 1

        # 6. Branch switching preserves exact DOCX bytes
        call_json("POST", "/api/execute", {"args": ["checkout", "main"]}, token=tok_a, repo_id=repo_a)
        assert hashlib.sha256(disk_path.read_bytes()).hexdigest() == sha_v1
        call_json("POST", "/api/execute", {"args": ["checkout", "rev2"]}, token=tok_a, repo_id=repo_a)
        assert hashlib.sha256(disk_path.read_bytes()).hexdigest() == sha_v2
        passed += 1

        # 7. Diff between main and rev2 marks binary cleanly without line diff noise
        c, _, diff_res = call_json("POST", "/api/diff", {
            "sourceA": {"type": "branch", "id": "main"},
            "sourceB": {"type": "branch", "id": "rev2"},
            "file": "RESEARCH_PAPER.docx"
        }, token=tok_a, repo_id=repo_a)
        assert c == 200 and diff_res["success"]
        assert diff_res["files"][0]["is_binary"] is True
        assert diff_res["files"][0]["chunks"] == []
        passed += 1

        # 8. Test C++, text, PDF, unsupported binary, malformed DOCX
        cpp_src = "#include <iostream>\nint main() { std::cout << \"OK\"; }\n"
        call_json("POST", "/api/file/save", {"path": "main.cpp", "content": cpp_src}, token=tok_a, repo_id=repo_a)
        _, _, cpp_prev = call_json("POST", "/api/file_content", {"type": "working", "file": "main.cpp"}, token=tok_a, repo_id=repo_a)
        assert cpp_prev["preview_type"] == "text" and cpp_prev["content"] == cpp_src and cpp_prev["is_binary"] is False

        call_json("POST", "/api/file/save", {"path": "notes.txt", "content": "Hello BranchLite"}, token=tok_a, repo_id=repo_a)
        _, _, txt_prev = call_json("POST", "/api/file_content", {"type": "working", "file": "notes.txt"}, token=tok_a, repo_id=repo_a)
        assert txt_prev["preview_type"] == "text" and txt_prev["content"] == "Hello BranchLite"

        pdf_bytes = make_sample_pdf()
        call_json("POST", "/api/upload", {"filename": "paper.pdf", "content_b64": base64.b64encode(pdf_bytes).decode("ascii")}, token=tok_a, repo_id=repo_a)
        _, _, pdf_prev = call_json("POST", "/api/file_content", {"type": "working", "file": "paper.pdf"}, token=tok_a, repo_id=repo_a)
        assert pdf_prev["preview_type"] == "pdf" and pdf_prev["is_binary"] is True and pdf_prev["content"] == ""
        c, hdrs, pdf_dl = call_raw("GET", "/api/file/download?file=paper.pdf&inline=1", token=tok_a, repo_id=repo_a)
        assert c == 200 and hdrs.get("content-type") == "application/pdf" and "inline;" in hdrs.get("content-disposition", "") and pdf_dl == pdf_bytes

        bin_bytes = b"\x7fELF\x00\x01\xff\xfe\xde\xad\xbe\xef"
        call_json("POST", "/api/upload", {"filename": "firmware.bin", "content_b64": base64.b64encode(bin_bytes).decode("ascii")}, token=tok_a, repo_id=repo_a)
        _, _, bin_prev = call_json("POST", "/api/file_content", {"type": "working", "file": "firmware.bin"}, token=tok_a, repo_id=repo_a)
        assert bin_prev["preview_type"] == "binary" and bin_prev["is_binary"] is True and bin_prev["content"] == ""

        # Fake/corrupted .docx (plain garbage / non-zip)
        bad_docx = b"Not a real ZIP archive at all \x00\x01\x02"
        call_json("POST", "/api/upload", {"filename": "broken.docx", "content_b64": base64.b64encode(bad_docx).decode("ascii")}, token=tok_a, repo_id=repo_a)
        c, _, bad_prev = call_json("POST", "/api/file_content", {"type": "working", "file": "broken.docx"}, token=tok_a, repo_id=repo_a)
        assert c == 200 and bad_prev["preview_type"] == "docx" and bad_prev["docx_error"]
        c, _, bad_dl = call_raw("GET", "/api/file/download?file=broken.docx", token=tok_a, repo_id=repo_a)
        assert c == 200 and bad_dl == bad_docx

        # Fake .docx ZIP missing word/document.xml
        zip_no_doc = io.BytesIO()
        with zipfile.ZipFile(zip_no_doc, "w") as zf:
            zf.writestr("hello.txt", "world")
        call_json("POST", "/api/upload", {"filename": "missing_doc.docx", "content_b64": base64.b64encode(zip_no_doc.getvalue()).decode("ascii")}, token=tok_a, repo_id=repo_a)
        _, _, nodoc_prev = call_json("POST", "/api/file_content", {"type": "working", "file": "missing_doc.docx"}, token=tok_a, repo_id=repo_a)
        assert nodoc_prev["preview_type"] == "docx" and "word/document.xml" in nodoc_prev["docx_error"]
        passed += 1

        # 9. HTML XSS sanitizer check
        dirty_html = (
            '<h1>Clean Title</h1>'
            '<script>alert("xss")</script>'
            '<p onclick="evil()">Safe <a href="javascript:alert(1)">BadLink</a> '
            '<a href="https://example.com" onmouseover="x()">GoodLink</a></p>'
            '<img src="data:image/svg+xml;base64,PHN2Zz4=" onerror="alert(9)">'
            '<img src="data:image/png;base64,AAAA" alt="ok">'
        )
        cleaned = srv.sanitize_docx_html(dirty_html)
        assert "<script" not in cleaned.lower() and "alert(" not in cleaned
        assert "onclick" not in cleaned.lower() and "onmouseover" not in cleaned.lower() and "onerror" not in cleaned.lower()
        assert "javascript:" not in cleaned.lower() and "svg+xml" not in cleaned.lower()
        assert 'href="https://example.com"' in cleaned and 'rel="noopener noreferrer"' in cleaned
        assert 'src="data:image/png;base64,AAAA"' in cleaned
        passed += 1

        # 10. Security: traversal & cross-tenant isolation
        c, _, _ = call_raw("GET", "/api/file/download?file=../../collaborate.db", token=tok_a, repo_id=repo_a)
        assert c == 400
        c, _, _ = call_raw("GET", "/api/file/download?file=RESEARCH_PAPER.docx", token=tok_b, repo_id=repo_a)
        assert c == 403
        c, _, _ = call_raw("GET", "/api/file/download?file=.branchlite/HEAD", token=tok_a, repo_id=repo_a)
        assert c == 400
        passed += 1

        # 11. Inline disposition check: .html cannot be forced inline via /api/file/download
        call_json("POST", "/api/file/save", {"path": "page.html", "content": "<script>alert(1)</script>"}, token=tok_a, repo_id=repo_a)
        c, hdrs, _ = call_raw("GET", "/api/file/download?file=page.html&inline=1", token=tok_a, repo_id=repo_a)
        assert c == 200 and hdrs.get("content-disposition", "").startswith("attachment;")
        passed += 1

        print(f"Backend DOCX/PDF/Binary tests: {passed}/12 groups PASSED")
    finally:
        cleanup_user(uid_a)
        cleanup_user(uid_b)


def start_test_server(port: int):
    env = os.environ.copy()
    env["BRANCHLITE_PORT"] = str(port)
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(
        [sys.executable, "-u", str(BASE_DIR / "gui" / "server.py")],
        cwd=str(BASE_DIR),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
    )
    url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 15.0
    while time.time() < deadline:
        if proc.poll() is not None:
            out = proc.stdout.read() if proc.stdout else ""
            raise RuntimeError(f"Server exited early ({proc.returncode}): {out}")
        try:
            with urllib.request.urlopen(f"{url}/favicon.ico", timeout=1.5) as r:
                if r.status in (200, 204):
                    return proc, url
        except Exception:
            time.sleep(0.25)
    proc.terminate()
    raise RuntimeError("Test server did not become ready within 15s")


def stop_test_server(proc):
    if not proc:
        return
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=3)
        except Exception:
            pass
    if proc.stdout:
        try:
            proc.stdout.close()
        except Exception:
            pass


def setup_ui_fixture(tmp_dir: Path):
    docx_bytes = make_sample_docx("Browser Research Paper", "UI verification text with", extra_row="UI-Pass")
    docx_sha = hashlib.sha256(docx_bytes).hexdigest()
    (tmp_dir / "RESEARCH_PAPER.docx").write_bytes(docx_bytes)
    (tmp_dir / "paper.pdf").write_bytes(make_sample_pdf())
    (tmp_dir / "raw.bin").write_bytes(b"\x00\xff\xfeBINARY")
    (tmp_dir / "algo.cpp").write_text("#include <vector>\nint main() { return 0; }\n", encoding="utf-8")

    ts = int(time.time() * 1000) % 1000000
    _, _, reg = call_json("POST", "/api/auth/register", {
        "username": f"docx_ui_{ts}",
        "email": f"docx_ui_{ts}@example.com",
        "password": "Password123!",
        "display_name": "UI Tester"
    })
    assert reg.get("success"), reg
    tok = reg["token"]
    uid = reg["user"]["id"]
    _, _, rc = call_json("POST", "/api/collab/repo_create", {"name": "ui-docx-repo", "description": "UI"}, token=tok)
    assert rc.get("success"), rc
    repo_id = rc["repository"]["id"]

    for fname in ("RESEARCH_PAPER.docx", "paper.pdf", "raw.bin", "algo.cpp"):
        fpath = tmp_dir / fname
        _, _, up = call_json("POST", "/api/upload", {
            "filename": fname,
            "content_b64": base64.b64encode(fpath.read_bytes()).decode("ascii")
        }, token=tok, repo_id=repo_id)
        assert up.get("success"), up
    return uid, tok, repo_id, docx_sha


def run_browser_ui_test(targets=None):
    from playwright.sync_api import sync_playwright

    targets = set(targets or ("docx", "pdf", "binary", "cpp"))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    proc = None
    uid = None
    tmp_dir = Path(srv.REPO_DIR) / "scratch" / "tmp_docx_ui"
    tmp_dir.mkdir(parents=True, exist_ok=True)

    try:
        print(f"[UI] Starting isolated test server on port {port}...", flush=True)
        proc, base_url = start_test_server(port)
        uid, tok, repo_id, docx_sha = setup_ui_fixture(tmp_dir)
        print(f"[UI] Fixture ready (repo={repo_id}, targets={sorted(targets)})", flush=True)

        console_errors = []
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context(viewport={"width": 1280, "height": 800}, accept_downloads=True)
            page = context.new_page()
            page.set_default_timeout(8000)
            page.on("pageerror", lambda err: (console_errors.append(f"pageerror: {err}"), print(f"[PAGEERROR] {err}", flush=True)))
            page.on("console", lambda msg: (console_errors.append(f"console.{msg.type}: {msg.text}"), print(f"[CONSOLE.{msg.type}] {msg.text}", flush=True)) if msg.type == "error" else None)

            page.add_init_script(f"""
                localStorage.setItem('bl_collab_token', {json.dumps(tok)});
                localStorage.setItem('bl_active_repo_id', {json.dumps(repo_id)});
                localStorage.setItem('bl_tour_completed_v1', '1');
            """)

            print("[UI] Navigating to /app...", flush=True)
            page.goto(f"{base_url}/app", wait_until="domcontentloaded", timeout=10000)
            page.wait_for_selector("#tab-workspace", timeout=8000)
            page.click("#tab-workspace")
            page.wait_for_selector("[data-file-path='RESEARCH_PAPER.docx']", timeout=8000)

            assert page.locator("[data-file-path='RESEARCH_PAPER.docx'] button:has-text('Edit')").count() == 0
            assert page.locator("[data-file-path='paper.pdf'] button:has-text('Edit')").count() == 0
            assert page.locator("[data-file-path='raw.bin'] button:has-text('Edit')").count() == 0
            assert page.locator("[data-file-path='algo.cpp'] button:has-text('Edit')").count() == 1

            def close_modal():
                page.click("#file-preview-modal button:has(svg path[d='M6 18L18 6M6 6l12 12'])")
                page.wait_for_selector("#file-preview-modal.hidden", state="attached", timeout=5000)

            if "docx" in targets:
                print("[UI] Testing DOCX preview (desktop): clicking view...", flush=True)
                try:
                    page.locator("[data-file-path='RESEARCH_PAPER.docx'] button:has-text('view')").click(timeout=5000)
                    print("[UI] Clicked view, waiting for modal open...", flush=True)
                    page.wait_for_selector("#file-preview-modal:not(.hidden)", timeout=5000)
                    print("[UI] Modal unhidden, waiting for .docx-preview-sheet h1...", flush=True)
                    page.wait_for_selector("#preview-code-viewport .docx-preview-sheet h1", timeout=5000)
                except Exception as dbg_e:
                    snap = page.evaluate("""() => {
                        const m = document.getElementById('file-preview-modal');
                        const t = document.getElementById('terminal-stdout');
                        const v = document.getElementById('preview-code-viewport');
                        return {
                            modalClass: m ? m.className : null,
                            modalDisplay: m ? getComputedStyle(m).display : null,
                            terminal: t ? t.textContent : null,
                            viewportLen: v ? v.innerHTML.length : 0,
                            viewportHead: v ? v.innerHTML.slice(0, 200) : null
                        };
                    }""")
                    print(f"[UI-DIAG] {dbg_e} | snap={snap} | console={console_errors}", flush=True)
                    raise RuntimeError(f"DOCX modal failure: {dbg_e} | snap={snap} | console={console_errors}")

                print("[UI] Checking rendered DOCX HTML & buttons...", flush=True)
                viewport_text = page.locator("#preview-code-viewport").inner_text()
                assert "Browser Research Paper" in viewport_text
                assert "Throughput" in viewport_text and "99.4%" in viewport_text
                assert "[Content_Types].xml" not in viewport_text
                assert page.locator("#preview-code-viewport .docx-preview-sheet img[src^='data:image/png;base64,']").count() == 1
                assert page.locator("#btn-preview-edit").is_hidden()
                assert page.locator("#btn-copy-preview").is_hidden()

                print("[UI] Testing Download button inside modal...", flush=True)
                with page.expect_download(timeout=8000) as dl_info:
                    page.click("#btn-preview-download")
                dl = dl_info.value
                assert dl.suggested_filename == "RESEARCH_PAPER.docx"
                dl_target = tmp_dir / "downloaded_ui.docx"
                dl.save_as(str(dl_target))
                assert hashlib.sha256(dl_target.read_bytes()).hexdigest() == docx_sha
                print("[UI] Download verified, closing modal...", flush=True)
                close_modal()

                print("[UI] Testing DOCX preview (mobile 390x844)...", flush=True)
                page.set_viewport_size({"width": 390, "height": 844})
                page.locator("[data-file-path='RESEARCH_PAPER.docx'] button:has-text('view')").click(timeout=5000)
                page.wait_for_selector("#preview-code-viewport .docx-preview-sheet h1", timeout=5000)
                overflow = page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth + 1")
                assert not overflow, "Unexpected horizontal overflow on mobile"
                close_modal()
                page.set_viewport_size({"width": 1280, "height": 800})
                print("[UI] DOCX preview + Download SHA-256 + Mobile: PASSED", flush=True)

            if "pdf" in targets:
                print("[UI] Testing PDF preview...", flush=True)
                page.click("[data-file-path='paper.pdf'] button:has-text('view')")
                page.wait_for_selector("#preview-code-viewport iframe[src^='blob:']", timeout=8000)
                close_modal()
                print("[UI] PDF preview: PASSED", flush=True)

            if "binary" in targets:
                print("[UI] Testing unsupported binary preview...", flush=True)
                page.click("[data-file-path='raw.bin'] button:has-text('view')")
                page.wait_for_selector("#preview-code-viewport button:has-text('Download Original File')", timeout=8000)
                assert "Binary File Preview Unavailable" in page.locator("#preview-code-viewport").inner_text()
                close_modal()
                print("[UI] Binary preview: PASSED", flush=True)

            if "cpp" in targets:
                print("[UI] Testing C++ file preview...", flush=True)
                page.click("[data-file-path='algo.cpp'] button:has-text('view')")
                page.wait_for_selector("#preview-code-viewport pre", timeout=8000)
                assert "#include <vector>" in page.locator("#preview-code-viewport").inner_text()
                assert page.locator("#btn-copy-preview").is_visible()
                close_modal()
                print("[UI] C++ preview: PASSED", flush=True)

            browser.close()

        # Filter out expected offline CDN failures only if Tailwind CSS was blocked by offline sandbox
        real_errors = [e for e in console_errors if "ERR_NAME_NOT_RESOLVED" not in e and "Tailwind" not in e]
        assert not real_errors, f"Unexpected console errors: {real_errors}"
        print(f"Browser UI verification {sorted(targets)}: PASSED (real_errors=0, total_console={len(console_errors)})", flush=True)
    finally:
        stop_test_server(proc)
        cleanup_user(uid)
        _force_rmtree(tmp_dir)


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args or "--all" in args:
        run_backend_and_security_tests()
        run_browser_ui_test()
    else:
        if "--backend" in args:
            run_backend_and_security_tests()
        ui_targets = [a.replace("--ui-", "") for a in args if a.startswith("--ui-")]
        if ui_targets:
            run_browser_ui_test(ui_targets)
