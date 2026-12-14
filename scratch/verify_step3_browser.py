import base64
import hashlib
import io
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import docx
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from PIL import Image
from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent.parent
ART_DIR = Path(r"C:\Users\SHREYA\.gemini\antigravity\brain\284b5d41-b535-4bfb-bf52-9f414f562735")
sys.path.insert(0, str(BASE_DIR / "gui"))
import collaborate_db as db
import server as srv


def _add_hyperlink(paragraph, url: str, text: str) -> None:
    part = paragraph.part
    r_id = part.relate_to(url, docx.opc.constants.RELATIONSHIP_TYPE.HYPERLINK, is_external=True)
    hyperlink = OxmlElement("w:hyperlink")
    hyperlink.set(qn("r:id"), r_id)
    new_run = OxmlElement("w:r")
    t = OxmlElement("w:t")
    t.text = text
    new_run.append(t)
    hyperlink.append(new_run)
    paragraph._p.append(hyperlink)


def make_research_paper_bytes() -> bytes:
    doc = docx.Document()
    sec = doc.sections[0]
    sec.header.paragraphs[0].text = "BranchLite Document Studio Header"
    sec.footer.paragraphs[0].text = "Document Studio Confidential Footer"

    doc.add_paragraph("Manuscript Title: Collaborative Document Engineering")
    doc.add_heading("Abstract", level=1)
    doc.add_paragraph("Initial baseline abstract text.")

    doc.add_heading("Keywords", level=1)
    doc.add_paragraph("baseline, vcs, ooxml")

    doc.add_heading("Introduction", level=1)
    p = doc.add_paragraph("BranchLite keeps ")
    r1 = p.add_run("bold claims")
    r1.bold = True
    p.add_run(" and ")
    r2 = p.add_run("italic notes")
    r2.italic = True
    p.add_run(" via ")
    _add_hyperlink(p, "https://github.com/shreyamete09/BranchLite", "BranchLite")

    doc.add_heading("Methodology", level=2)
    doc.add_paragraph("Section-aware XML grafting preserves structure.")
    tbl = doc.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "Module"
    tbl.cell(0, 1).text = "Role"
    tbl.cell(1, 0).text = "C++ Core"
    tbl.cell(1, 1).text = "Commits"

    img = Image.new("RGB", (14, 14), color=(91, 60, 196))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    doc.add_picture(buf)

    doc.add_heading("Results", level=1)
    doc.add_paragraph("Original baseline results section.")

    doc.add_heading("Conclusion", level=1)
    doc.add_paragraph("Original baseline conclusion section.")

    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def call_json(base_url, method, path, body=None, token=None, repo_id=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if repo_id:
        headers["X-Repo-Id"] = repo_id
    raw = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(f"{base_url}{path}", data=raw, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status, json.loads(r.read().decode("utf-8"))


def main():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    base_url = f"http://127.0.0.1:{port}"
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

    uid = None
    tmp_dir = BASE_DIR / "scratch" / "tmp_step3_ui"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    paper_path = tmp_dir / "Research_Paper.docx"
    paper_path.write_bytes(make_research_paper_bytes())

    try:
        deadline = time.time() + 15
        while time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError("Server exited prematurely")
            try:
                with urllib.request.urlopen(f"{base_url}/favicon.ico", timeout=1.5) as r:
                    if r.status in (200, 204):
                        break
            except Exception:
                time.sleep(0.25)

        ts = int(time.time() * 1000) % 1000000
        _, reg = call_json(base_url, "POST", "/api/auth/register", {
            "username": f"step3_ui_{ts}",
            "display_name": "Dr. Shreya Author",
            "password": "Password123!"
        })
        tok = reg["token"]
        uid = reg["user"]["id"]
        _, rc = call_json(base_url, "POST", "/api/collab/repo_create", {
            "name": "research-studio-repo",
            "description": "Step 3 Browser Test"
        }, token=tok)
        repo_id = rc["repository"]["id"]

        console_errors = []
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context(viewport={"width": 1280, "height": 800}, accept_downloads=True)
            page = context.new_page()
            page.set_default_timeout(12000)
            page.on("dialog", lambda d: d.accept())
            page.on("pageerror", lambda err: console_errors.append(f"pageerror: {err}"))
            page.on("requestfailed", lambda req: console_errors.append(f"requestfailed: {req.url} ({req.failure})"))
            page.on("console", lambda msg: console_errors.append(f"console.{msg.type}: {msg.text}") if msg.type == "error" else None)

            page.add_init_script(f"""
                localStorage.setItem('bl_collab_token', {json.dumps(tok)});
                localStorage.setItem('bl_active_repo_id', {json.dumps(repo_id)});
                localStorage.setItem('bl_tour_completed_v1', '1');
            """)

            page.goto(f"{base_url}/app", wait_until="networkidle")
            page.wait_for_selector("#tab-workspace")
            page.click("#tab-workspace")
            page.wait_for_selector("#btn-mode-doc-studio")

            # Switch into Document Studio
            page.click("#btn-mode-doc-studio")
            page.wait_for_selector("#doc-studio-panel:not(.hidden)")

            # 1. Upload Research_Paper.docx
            page.set_input_files("#doc-studio-upload-input", str(paper_path))
            page.wait_for_selector("#doc-documents-list [data-doc-path='Research_Paper.docx']")
            assert "Valid DOCX" in page.locator("#doc-documents-list [data-doc-path='Research_Paper.docx']").inner_text()

            # 2. Initialize tracking & save Baseline Version 1
            page.wait_for_selector("#doc-init-prompt-banner:not(.hidden)")
            page.click("#doc-btn-save-baseline")
            page.wait_for_selector("#doc-versions-list [data-commit-id]")
            ver_txt = page.locator("#doc-versions-list").inner_text()
            assert "Version 1" in ver_txt, ver_txt
            assert "Dr. Shreya Author" in ver_txt, ver_txt
            print("✓ 1-2. Uploaded Research_Paper.docx and saved Baseline Version 1.")

            # 3-5. Create Abstract branch and save Version 1, Version 2, Version 3
            page.fill("#doc-new-branch-input", "Abstract")
            page.click("#doc-btn-create-branch")
            page.wait_for_function("() => document.getElementById('doc-studio-active-branch').textContent === 'Abstract'")
            assert page.locator("#doc-studio-target-branch").inner_text() == "main"

            for idx, txt in enumerate([
                "Abstract Version 1 draft.",
                "Abstract Version 2 expanded problem statement.",
                "Abstract Version 3 approved final manuscript abstract."
            ], start=1):
                page.click("#doc-sections-list button[data-section-key='abstract']")
                page.fill("#doc-editor-textarea", txt)
                page.wait_for_selector("#doc-editor-dirty-badge:not(.hidden)")
                page.fill("#doc-editor-summary", f"Abstract save {idx}")
                page.click("#doc-btn-save-section")
                page.wait_for_selector(f"#doc-versions-list:has-text('Abstract save {idx}')")
                page.wait_for_selector("#doc-editor-dirty-badge", state="hidden")
            assert "Version 3" in page.locator("#doc-versions-list").inner_text()
            print("✓ 3-5. Created Abstract branch and saved Versions 1-3 cleanly.")

            # 6-7. Switch back to main -> Create Keywords branch -> Save Versions 1 & 2
            page.select_option("#doc-branch-select", "main")
            page.click("#doc-btn-switch-branch")
            page.wait_for_function("() => document.getElementById('doc-studio-active-branch').textContent === 'main'")

            page.fill("#doc-new-branch-input", "Keywords")
            page.click("#doc-btn-create-branch")
            page.wait_for_function("() => document.getElementById('doc-studio-active-branch').textContent === 'Keywords'")

            for idx, txt in enumerate([
                "ooxml, C++17, branchlite",
                "document versioning, section-aware merge, C++17, OOXML"
            ], start=1):
                page.click("#doc-sections-list button[data-section-key='keywords']")
                page.fill("#doc-editor-textarea", txt)
                page.fill("#doc-editor-summary", f"Keywords save {idx}")
                page.click("#doc-btn-save-section")
                page.wait_for_selector(f"#doc-versions-list:has-text('Keywords save {idx}')")
            print("✓ 6-7. Created Keywords branch and saved Versions 1-2.")

            # 8. Compare versions (Keywords save 1 vs Keywords save 2)
            page.click("#doc-subtab-compare")
            page.wait_for_selector("#doc-pane-compare:not(.hidden)")
            opts = page.eval_on_selector_all("#doc-compare-source-a option", "els => els.map(e => ({v: e.value, t: e.textContent}))")
            kw1_val = next(o["v"] for o in opts if "Keywords save 1" in o["t"])
            kw2_val = next(o["v"] for o in opts if "Keywords save 2" in o["t"])
            page.select_option("#doc-compare-source-a", kw1_val)
            page.select_option("#doc-compare-source-b", kw2_val)
            page.click("#doc-btn-run-compare")
            page.wait_for_selector("#doc-compare-summary:has-text('1 Changed')")
            assert "document versioning, section-aware merge" in page.locator("#doc-compare-results").inner_text()
            print("✓ 8. Section-by-section version comparison verified.")

            # 9. Approve Abstract Version 3 and Keywords Version 2
            page.click("#doc-subtab-editor")
            page.locator("#doc-versions-list > div:has-text('Abstract save 3') button:has-text('Approve Version')").click()
            page.wait_for_selector("#doc-versions-list > div:has-text('Abstract save 3'):has-text('Approved Version')")
            page.locator("#doc-versions-list > div:has-text('Keywords save 2') button:has-text('Approve Version')").click()
            page.wait_for_selector("#doc-versions-list > div:has-text('Keywords save 2'):has-text('Approved Version')")
            print("✓ 9. Approved Abstract Version 3 and Keywords Version 2.")

            # 10. Multi-branch Merge Preview (Abstract v3 + Keywords v2 -> main)
            page.click("#doc-subtab-merge")
            page.wait_for_selector("#doc-pane-merge:not(.hidden)")
            page.click("#doc-btn-doc-merge-preview")
            page.wait_for_selector("#doc-merge-preview-box:not(.hidden):has-text('Merge Ready')")
            preview_txt = page.locator("#doc-merge-preview-box").inner_text()
            assert "Abstract" in preview_txt and "Keywords" in preview_txt
            assert "Introduction" in preview_txt and "Methodology" in preview_txt and "Conclusion" in preview_txt
            page.screenshot(path=str(ART_DIR / "step3_doc_studio_desktop.png"), full_page=False)

            # 12-15. Execute clean multi-branch merge & download Research_Paper_Final.docx
            page.click("#doc-btn-doc-merge-execute")
            page.wait_for_selector("#doc-merge-success-card:not(.hidden)")
            assert "Research_Paper_Final.docx" in page.locator("#doc-merge-success-card").inner_text()

            with page.expect_download() as dl_info:
                page.click("#btn-doc-download-final")
            dl = dl_info.value
            assert dl.suggested_filename == "Research_Paper_Final.docx"
            dl_path = tmp_dir / "Research_Paper_Final.docx"
            dl.save_as(str(dl_path))
            final_doc = docx.Document(str(dl_path))
            full_text = "\n".join(p.text for p in final_doc.paragraphs)
            assert "Abstract Version 3 approved final manuscript abstract." in full_text
            assert "document versioning, section-aware merge, C++17, OOXML" in full_text
            assert "Original baseline results section." in full_text
            assert "Original baseline conclusion section." in full_text
            assert final_doc.sections[0].header.paragraphs[0].text == "BranchLite Document Studio Header"
            assert final_doc.sections[0].footer.paragraphs[0].text == "Document Studio Confidential Footer"
            assert len(final_doc.tables) == 1 and final_doc.tables[0].cell(1, 0).text == "C++ Core"
            assert len(final_doc.inline_shapes) == 1
            intro_p = next(p for p in final_doc.paragraphs if "BranchLite keeps" in p.text)
            assert any(r.bold and "bold claims" in r.text for r in intro_p.runs)
            assert any(r.italic and "italic notes" in r.text for r in intro_p.runs)
            assert any(rel.is_external and "BranchLite" in rel.target_ref for rel in final_doc.part.rels.values())
            page.screenshot(path=str(ART_DIR / "step3_doc_studio_merge_desktop.png"), full_page=False)
            print("✓ 10, 12-15. Multi-branch merge -> Research_Paper_Final.docx downloaded & formatting/table/image/links verified.")

            # 11. Conflict Detection & Custom Resolution UI workflow
            page.click("#doc-subtab-editor")
            # Edit Results on main
            page.select_option("#doc-branch-select", "main")
            page.click("#doc-btn-switch-branch")
            page.wait_for_function("() => document.getElementById('doc-studio-active-branch').textContent === 'main'")
            page.click("#doc-sections-list button[data-section-key='results']")
            page.fill("#doc-editor-textarea", "Main branch results update A.")
            page.fill("#doc-editor-summary", "Main results edit")
            page.click("#doc-btn-save-section")
            page.wait_for_selector("#doc-versions-list:has-text('Main results edit')")

            # Edit Results differently on Abstract branch
            page.select_option("#doc-branch-select", "Abstract")
            page.click("#doc-btn-switch-branch")
            page.wait_for_function("() => document.getElementById('doc-studio-active-branch').textContent === 'Abstract'")
            page.click("#doc-sections-list button[data-section-key='results']")
            page.fill("#doc-editor-textarea", "Abstract branch results update B.")
            page.fill("#doc-editor-summary", "Conflict results edit")
            page.click("#doc-btn-save-section")
            page.wait_for_selector("#doc-versions-list:has-text('Conflict results edit')")

            page.click("#doc-subtab-merge")
            # Check Abstract branch row, leave Keywords unchecked for conflict focus
            abs_chk = page.locator("#doc-merge-selections-list [data-merge-branch='Abstract'] .doc-merge-branch-chk")
            if not abs_chk.is_checked():
                abs_chk.check()
            kw_chk = page.locator("#doc-merge-selections-list [data-merge-branch='Keywords'] .doc-merge-branch-chk")
            if kw_chk.is_checked():
                kw_chk.uncheck()
            # Select latest Abstract version (which edited Results) and Results section
            page.select_option("#doc-merge-selections-list [data-merge-branch='Abstract'] .doc-merge-ver-select", index=0)
            page.select_option("#doc-merge-selections-list [data-merge-branch='Abstract'] .doc-merge-sec-select", "results")
            page.click("#doc-btn-doc-merge-preview")
            page.wait_for_selector("#doc-merge-preview-box [data-conflict-id='results']")
            assert page.is_disabled("#doc-btn-doc-merge-execute")

            # Resolve with Custom Resolution
            page.click("#doc-merge-preview-box [data-conflict-id='results'] button:has-text('Custom Resolution')")
            page.fill("#doc-merge-preview-box [data-conflict-id='results'] textarea", "Resolved results combining main and Abstract findings.")
            page.click("#doc-merge-preview-box [data-conflict-id='results'] button:has-text('Apply Custom Text')")
            page.wait_for_selector("#doc-merge-preview-box:has-text('Merge Ready')")
            assert not page.is_disabled("#doc-btn-doc-merge-execute")
            page.click("#doc-btn-doc-merge-execute")
            page.wait_for_selector("#doc-merge-success-card:not(.hidden)")
            print("✓ 11. Conflict detection & Custom Resolution UI verified.")

            # 16. Advanced Git View verification
            page.click("#btn-mode-advanced-git")
            page.wait_for_selector("#advanced-git-grid:not(.hidden)")
            page.wait_for_selector("#workspace-files-list > div[data-file-path='Research_Paper.docx']")
            assert "Research_Paper.docx" in page.locator("#workspace-files-list").inner_text()
            assert page.locator("#commitList .commit-node-wrapper").count() >= 4
            print("✓ 16. Advanced Git View & C++ commit history verified.")

            # 17. Mobile 390x844 responsiveness in Document Studio
            page.click("#btn-mode-doc-studio")
            page.wait_for_selector("#doc-studio-panel:not(.hidden)")
            page.set_viewport_size({"width": 390, "height": 844})
            page.wait_for_timeout(300)
            overflow_mob = page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth + 1")
            assert not overflow_mob, "Horizontal overflow in Document Studio mobile 390x844"
            page.screenshot(path=str(ART_DIR / "step3_doc_studio_mobile.png"), full_page=False)
            print("✓ 17. Document Studio mobile 390x844 verified (0px horizontal overflow).")

            browser.close()

        assert not console_errors, f"Console errors detected: {console_errors}"
        print("\nALL 17 STEP 3 BROWSER WORKFLOW CHECKS PASSED WITH 0 CONSOLE ERRORS!")
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        if uid:
            conn = db.get_db()
            try:
                conn.execute("DELETE FROM doc_versions WHERE author_id = ?", (uid,))
                conn.execute("DELETE FROM repositories WHERE owner_id = ?", (uid,))
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (uid,))
                conn.execute("DELETE FROM notifications WHERE user_id = ?", (uid,))
                conn.execute("DELETE FROM users WHERE id = ?", (uid,))
                conn.commit()
            finally:
                conn.close()
            srv._safe_rmtree(db.REPOS_DIR / uid)
        srv._safe_rmtree(tmp_dir)


if __name__ == "__main__":
    main()
