import base64
import hashlib
import io
import json
import os
import sqlite3
import sys
import time
import urllib.parse
import zipfile
from pathlib import Path

import docx
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from PIL import Image

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR / "gui"))
import collaborate_db as db
import docx_workflow
import server as srv
from server import BranchLiteHandler


def _add_hyperlink(paragraph, url: str, text: str) -> None:
    part = paragraph.part
    r_id = part.relate_to(url, docx.opc.constants.RELATIONSHIP_TYPE.HYPERLINK, is_external=True)
    hyperlink = OxmlElement("w:hyperlink")
    hyperlink.set(qn("r:id"), r_id)
    new_run = OxmlElement("w:r")
    r_pr = OxmlElement("w:rPr")
    new_run.append(r_pr)
    t = OxmlElement("w:t")
    t.text = text
    new_run.append(t)
    hyperlink.append(new_run)
    paragraph._p.append(hyperlink)


def build_realistic_research_paper(
    abstract_text: str = "Original abstract baseline describing the lightweight C++17 VCS.",
    keywords_text: str = "version control, C++17, baseline",
    intro_extra: str = "",
) -> bytes:
    doc = docx.Document()
    # Header and Footer
    sec = doc.sections[0]
    sec.header.paragraphs[0].text = "BranchLite Technical Manuscript Header"
    sec.footer.paragraphs[0].text = "Confidential Draft Page Footer"

    # Preamble
    doc.add_paragraph("Manuscript Title: Lightweight Document Version Control")

    # Abstract (Heading 1)
    doc.add_heading("Abstract", level=1)
    doc.add_paragraph(abstract_text)

    # Keywords (Heading 1)
    doc.add_heading("Keywords", level=1)
    doc.add_paragraph(keywords_text)

    # Introduction (Heading 1 + bold/italic + hyperlink)
    doc.add_heading("Introduction", level=1)
    p_intro = doc.add_paragraph("Modern workflows require ")
    r_b = p_intro.add_run("reliable tracking")
    r_b.bold = True
    p_intro.add_run(" and ")
    r_i = p_intro.add_run("clean merges")
    r_i.italic = True
    p_intro.add_run(". See reference at ")
    _add_hyperlink(p_intro, "https://github.com/shreyamete09/BranchLite", "BranchLite Repo")
    if intro_extra:
        doc.add_paragraph(intro_extra)

    # Methodology (Heading 2 + Table + Embedded Image)
    doc.add_heading("Methodology", level=2)
    doc.add_paragraph("We combine an OOXML XML parser with a content-addressed C++17 store.")
    tbl = doc.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "Component"
    tbl.cell(0, 1).text = "Engine"
    tbl.cell(1, 0).text = "Storage"
    tbl.cell(1, 1).text = "FNV-1a Blobs"

    img = Image.new("RGB", (16, 16), color=(91, 60, 196))
    img_buf = io.BytesIO()
    img.save(img_buf, format="PNG")
    img_buf.seek(0)
    doc.add_picture(img_buf)

    # Subsection Heading 3
    doc.add_heading("Data Pipeline", level=3)
    doc.add_paragraph("Binary snapshots remain immutable across branches.")

    # Results, Discussion, Conclusion, References
    doc.add_heading("Results", level=1)
    doc.add_paragraph("Zero data corruption observed across multi-branch merges.")

    doc.add_heading("Discussion", level=1)
    doc.add_paragraph("Section-aware XML grafting avoids whole-file blob conflicts.")

    doc.add_heading("Conclusion", level=1)
    doc.add_paragraph("BranchLite cleanly bridges C++ VCS and collaborative Word documents.")

    doc.add_heading("References", level=1)
    doc.add_paragraph("[1] BranchLite OOXML Architecture Guide.")

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def build_unstyled_docx() -> bytes:
    doc = docx.Document()
    p_abs = doc.add_paragraph()
    r_abs = p_abs.add_run("Abstract")
    r_abs.bold = True
    doc.add_paragraph("Unstyled bold abstract paragraph.")

    p_num = doc.add_paragraph()
    r_num = p_num.add_run("1. Background Overview")
    r_num.bold = True
    doc.add_paragraph("Numbered bold fallback section.")

    p_caps = doc.add_paragraph("RESULTS SUMMARY")
    assert p_caps is not None
    doc.add_paragraph("All caps unstyled header section.")

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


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


def cleanup_user(user_id):
    if not user_id:
        return
    conn = db.get_db()
    try:
        repos = [r["id"] for r in conn.execute("SELECT id FROM repositories WHERE owner_id = ?", (user_id,)).fetchall()]
        for rid in repos:
            for q in (
                "DELETE FROM doc_versions WHERE repo_id = ?",
                "DELETE FROM files WHERE repo_id = ?",
            ):
                try:
                    conn.execute(q, (rid,))
                except Exception:
                    pass
        for q in (
            "DELETE FROM doc_versions WHERE author_id = ?",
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
    srv._safe_rmtree(db.REPOS_DIR / user_id)


def run_tests():
    print("=" * 74)
    print("BranchLite Step 2: DOCX Document Engine & Backend Verification")
    print("=" * 74)
    db.init_db()
    ts = int(time.time() * 1000) % 1000000
    uid_a = None
    uid_b = None
    guest_cleanup_paths = []
    guest_cleanup_commits = []

    try:
        # 1. Verify DB migration & schema columns/indexes
        conn = db.get_db()
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(doc_versions)").fetchall()}
        expected_cols = {
            "id", "repo_id", "file_path", "branch_name", "commit_id",
            "version_num", "label", "section_key", "section_title",
            "author_id", "author_name", "summary", "is_approved", "created_at",
        }
        assert expected_cols.issubset(cols), f"Missing columns: {expected_cols - cols}"
        idxs = {r["name"] for r in conn.execute("PRAGMA index_list(doc_versions)").fetchall()}
        assert "idx_doc_versions_lookup" in idxs and "idx_doc_versions_approved" in idxs
        conn.close()
        print("OK 1. DB migration doc_versions schema and indexes verified.")

        # 2. Verify unstyled heading fallback detection & section extraction
        unstyled_bytes = build_unstyled_docx()
        unstyled_info = docx_workflow.extract_sections(unstyled_bytes)
        keys = [s["section_key"] for s in unstyled_info["sections"]]
        assert "abstract" in keys and "background_overview" in keys and "results_summary" in keys, keys
        assert unstyled_info["has_unstyled_headings"] is True
        assert any(s["unstyled_fallback"] for s in unstyled_info["sections"])
        print("OK 2. Unstyled bold/numbered/all-caps heading fallback detection verified.")

        # 3. Register User A & User B and create User A repo
        c, _, ra = call_json("POST", "/api/auth/register", {
            "username": f"docwf_a_{ts}",
            "display_name": "Alice Author",
            "password": "Password123!"
        })
        assert c == 200 and ra["success"], ra
        tok_a, uid_a = ra["token"], ra["user"]["id"]

        c, _, rb = call_json("POST", "/api/auth/register", {
            "username": f"docwf_b_{ts}",
            "display_name": "Bob Outsider",
            "password": "Password123!"
        })
        assert c == 200 and rb["success"], rb
        tok_b, uid_b = rb["token"], rb["user"]["id"]

        c, _, rc = call_json("POST", "/api/collab/repo_create", {
            "name": "research-paper-repo",
            "description": "DOCX Workflow Tests"
        }, token=tok_a)
        assert c == 200 and rc["success"], rc
        repo_a = rc["repository"]["id"]
        repo_dir_a = db.get_repo_storage_dir(uid_a, repo_a)

        # 4. Upload Research_Paper.docx and save baseline Version 1 on main (real C++ commit)
        base_docx = build_realistic_research_paper()
        c, _, sv_base = call_json("POST", "/api/doc/version/save", {
            "file": "Research_Paper.docx",
            "content_b64": base64.b64encode(base_docx).decode("ascii"),
            "summary": "Initial research paper baseline",
            "branch": "main",
        }, token=tok_a, repo_id=repo_a)
        assert c == 200 and sv_base["success"], sv_base
        base_cid = sv_base["commit_id"]
        assert sv_base["version"]["version_num"] == 1
        assert sv_base["version"]["author_name"] == "Alice Author"

        # Check GET /api/doc/documents and GET /api/doc/sections
        c, _, docs_res = call_json("GET", "/api/doc/documents", token=tok_a, repo_id=repo_a)
        assert c == 200 and docs_res["success"]
        doc_item = next(d for d in docs_res["documents"] if d["file_path"] == "Research_Paper.docx")
        assert doc_item["sections_count"] >= 9 and doc_item["valid"] is True

        c, _, sec_res = call_json("GET", "/api/doc/sections?file=Research_Paper.docx&include_html=1", token=tok_a, repo_id=repo_a)
        assert c == 200 and sec_res["success"]
        sec_keys = [s["section_key"] for s in sec_res["sections"]]
        for expected_k in ("__preamble__", "abstract", "keywords", "introduction", "methodology", "data_pipeline", "results", "discussion", "conclusion", "references"):
            assert expected_k in sec_keys, f"Missing {expected_k} in {sec_keys}"
        assert "<h1>Abstract</h1>" in sec_res["preview_html"]
        print("OK 3. Document listing, Heading 1/2/3 & preamble extraction, and baseline C++ commit verified.")

        # 5. Develop Abstract branch through Versions 1, 2, 3
        abs_commits = []
        for idx, txt in enumerate([
            "Abstract draft v1 explaining core storage.",
            "Abstract draft v2 adding section-level merge architecture.",
            "Abstract final v3 demonstrating multi-branch DOCX preservation.",
        ], start=1):
            c, _, ed = call_json("POST", "/api/doc/section/edit", {
                "file": "Research_Paper.docx",
                "branch": "Abstract",
                "section_key": "abstract",
                "new_text": txt,
                "summary": f"Abstract revision {idx}",
            }, token=tok_a, repo_id=repo_a)
            assert c == 200 and ed["success"], ed
            assert ed["branch"] == "Abstract"
            assert ed["version"]["version_num"] == idx, ed["version"]
            assert ed["version"]["label"] == f"Version {idx}"
            abs_commits.append(ed["commit_id"])

        # Compare Abstract v1 vs v3
        c, _, cmp_abs = call_json("POST", "/api/doc/section/compare", {
            "file": "Research_Paper.docx",
            "sourceA": {"type": "commit", "id": abs_commits[0]},
            "sourceB": {"type": "commit", "id": abs_commits[2]},
        }, token=tok_a, repo_id=repo_a)
        assert c == 200 and cmp_abs["success"]
        assert cmp_abs["summary"]["modified"] == 1
        mod_secs = [s for s in cmp_abs["sections"] if s["status"] == "modified"]
        assert len(mod_secs) == 1 and mod_secs[0]["section_key"] == "abstract"

        # Approve Abstract Version 3
        c, _, app_abs = call_json("POST", "/api/doc/version/approve", {
            "file": "Research_Paper.docx",
            "branch": "Abstract",
            "commit_id": abs_commits[2],
            "section_key": "abstract",
            "section_title": "Abstract",
            "approved": True,
        }, token=tok_a, repo_id=repo_a)
        assert c == 200 and app_abs["success"] and app_abs["version"]["is_approved"] == 1

        # Verify version timeline
        c, _, ver_abs = call_json("GET", "/api/doc/versions?file=Research_Paper.docx&branch=Abstract", token=tok_a, repo_id=repo_a)
        assert c == 200 and len(ver_abs["versions"]) == 3
        assert [v["version_num"] for v in ver_abs["versions"]] == [3, 2, 1]
        print("OK 4. Abstract branch Versions 1-3, section comparison, and approval verified.")

        # 6. Develop Keywords branch forked from main (checkout main first, then create Keywords!)
        c, _, co_main = call_json("POST", "/api/execute", {"args": ["checkout", "main"]}, token=tok_a, repo_id=repo_a)
        assert c == 200 and co_main["returncode"] == 0, co_main

        kw_commits = []
        for idx, txt in enumerate([
            "version control, C++17, abstract",
            "document versioning, OOXML merge, C++17, section-level diff",
        ], start=1):
            c, _, ed = call_json("POST", "/api/doc/section/edit", {
                "file": "Research_Paper.docx",
                "branch": "Keywords",
                "section_key": "keywords",
                "new_text": txt,
                "summary": f"Keywords revision {idx}",
            }, token=tok_a, repo_id=repo_a)
            assert c == 200 and ed["success"], ed
            assert ed["branch"] == "Keywords"
            assert ed["version"]["version_num"] == idx
            kw_commits.append(ed["commit_id"])

        c, _, app_kw = call_json("POST", "/api/doc/version/approve", {
            "file": "Research_Paper.docx",
            "branch": "Keywords",
            "commit_id": kw_commits[1],
            "section_key": "keywords",
            "section_title": "Keywords",
            "approved": True,
        }, token=tok_a, repo_id=repo_a)
        assert c == 200 and app_kw["success"]

        # Ensure Keywords branch still had original baseline Abstract before merge
        c, _, kw_secs = call_json("GET", f"/api/doc/sections?file=Research_Paper.docx&type=commit&id={kw_commits[1]}", token=tok_a, repo_id=repo_a)
        abs_in_kw = next(s for s in kw_secs["sections"] if s["section_key"] == "abstract")
        assert "Original abstract baseline" in abs_in_kw["body_text"]
        print("OK 5. Keywords branch Versions 1-2 & branch independence verified.")

        # 7. Merge Preview & Execute (combining approved Abstract v3 + Keywords v2 into main)
        c, _, m_prev = call_json("POST", "/api/doc/merge/preview", {
            "file": "Research_Paper.docx",
            "destination_branch": "main",
        }, token=tok_a, repo_id=repo_a)
        assert c == 200 and m_prev["success"] and m_prev["can_merge"] is True, m_prev
        upd_keys = {a["target_section_key"] for a in m_prev["planned_actions"]}
        assert upd_keys == {"abstract", "keywords"}, upd_keys
        untouched_keys = {u["section_key"] for u in m_prev["untouched_sections"]}
        for k in ("introduction", "methodology", "results", "discussion", "conclusion", "references"):
            assert k in untouched_keys

        c, _, m_exec = call_json("POST", "/api/doc/merge/execute", {
            "file": "Research_Paper.docx",
            "destination_branch": "main",
            "commit_message": "Merge approved Abstract v3 and Keywords v2",
        }, token=tok_a, repo_id=repo_a)
        assert c == 200 and m_exec["success"], m_exec
        final_cid = m_exec["commit_id"]
        assert m_exec["download_name"] == "Research_Paper_Final.docx"

        # Verify source branches Abstract and Keywords were preserved intact
        _, branch_tips, _ = srv.BranchLiteHandler._read_repo_vcs_refs(None, repo_dir_a) if False else (None, None, None)
        assert (repo_dir_a / ".branchlite" / "branches" / "Abstract").read_text(encoding="utf-8").strip() == abs_commits[2]
        assert (repo_dir_a / ".branchlite" / "branches" / "Keywords").read_text(encoding="utf-8").strip() == kw_commits[1]

        # Download final document with validated download_name and verify structure, formatting, table, image, hyperlink, header, footer!
        c, hdrs, final_dl = call_raw("GET", m_exec["download_url"], token=tok_a, repo_id=repo_a)
        assert c == 200
        assert 'filename="Research_Paper_Final.docx"' in hdrs.get("content-disposition", "")
        assert hdrs.get("x-content-type-options") == "nosniff"

        final_doc = docx.Document(io.BytesIO(final_dl))
        assert final_doc.sections[0].header.paragraphs[0].text == "BranchLite Technical Manuscript Header"
        assert final_doc.sections[0].footer.paragraphs[0].text == "Confidential Draft Page Footer"
        full_body_text = "\n".join(p.text for p in final_doc.paragraphs)
        assert "Abstract final v3 demonstrating multi-branch DOCX preservation." in full_body_text
        assert "document versioning, OOXML merge, C++17, section-level diff" in full_body_text
        assert "Zero data corruption observed across multi-branch merges." in full_body_text
        assert "BranchLite cleanly bridges C++ VCS and collaborative Word documents." in full_body_text

        # Bold, italic, hyperlink in Introduction preserved
        intro_p = next(p for p in final_doc.paragraphs if "Modern workflows require" in p.text)
        assert any(r.bold and "reliable tracking" in r.text for r in intro_p.runs)
        assert any(r.italic and "clean merges" in r.text for r in intro_p.runs)
        ext_links = [rel.target_ref for rel in final_doc.part.rels.values() if rel.is_external]
        assert "https://github.com/shreyamete09/BranchLite" in ext_links, ext_links

        # Table & embedded image in Methodology preserved
        assert len(final_doc.tables) == 1
        assert final_doc.tables[0].cell(1, 0).text == "Storage" and final_doc.tables[0].cell(1, 1).text == "FNV-1a Blobs"
        assert len(final_doc.inline_shapes) == 1
        print("OK 6. Multi-branch merge -> Research_Paper_Final.docx preserves formatting, table, image, hyperlink, header/footer & source branches.")

        # 8. Test cloning an image & table inside an uploaded DOCX branch section during merge
        rich_sec_doc = docx.Document(io.BytesIO(base_docx))
        # Modify Results section to include bold + new embedded PNG image
        rich_bytes = build_realistic_research_paper()
        rich_d = docx.Document(io.BytesIO(rich_bytes))
        res_p = rich_d.add_paragraph()
        r_strong = res_p.add_run("Branch-uploaded result figure:")
        r_strong.bold = True
        img2 = Image.new("RGB", (10, 10), color=(16, 185, 129))
        ib2 = io.BytesIO()
        img2.save(ib2, format="PNG")
        ib2.seek(0)
        # Replace Discussion? Append image before sectPr inside References or move paragraph right after Results
        # Simpler: test plan/execute grafting Methodology from rich_d cleanly
        call_json("POST", "/api/execute", {"args": ["checkout", "main"]}, token=tok_a, repo_id=repo_a)
        rich_b64 = base64.b64encode(rich_bytes).decode("ascii")
        # Modify Conclusion with bold + image cleanly using python-docx XML
        rd2 = docx.Document(io.BytesIO(base_docx))
        for p in rd2.paragraphs:
            if "BranchLite cleanly bridges" in p.text:
                p.text = ""
                rn = p.add_run("Enhanced Conclusion with formatting.")
                rn.bold = True
                break
        # Add an image cleanly at end of Conclusion (append before References by inserting before References paragraph)
        ref_heading = next(p._p for p in rd2.paragraphs if p.text.strip() == "References")
        pic_p = rd2.add_paragraph()
        img3 = Image.new("RGB", (8, 8), color=(239, 68, 68))
        ib3 = io.BytesIO()
        img3.save(ib3, format="PNG")
        ib3.seek(0)
        pic_p.add_run().add_picture(ib3)
        rd2.element.body.remove(pic_p._p)
        ref_heading.addprevious(pic_p._p)
        buf_rich = io.BytesIO()
        rd2.save(buf_rich)
        c, _, sv_rich = call_json("POST", "/api/doc/version/save", {
            "file": "Research_Paper.docx",
            "branch": "ConclusionRich",
            "content_b64": base64.b64encode(buf_rich.getvalue()).decode("ascii"),
            "summary": "Conclusion with bold and image",
        }, token=tok_a, repo_id=repo_a)
        assert c == 200 and sv_rich["success"], sv_rich
        c, _, m_rich = call_json("POST", "/api/doc/merge/execute", {
            "file": "Research_Paper.docx",
            "destination_branch": "main",
            "selections": [{"branch": "ConclusionRich", "commit_id": sv_rich["commit_id"], "section_key": "conclusion"}],
        }, token=tok_a, repo_id=repo_a)
        assert c == 200 and m_rich["success"], m_rich
        c, _, rich_dl = call_raw("GET", m_rich["download_url"], token=tok_a, repo_id=repo_a)
        merged_rich_doc = docx.Document(io.BytesIO(rich_dl))
        assert len(merged_rich_doc.inline_shapes) == 2
        assert any(any(r.bold and "Enhanced Conclusion" in r.text for r in p.runs) for p in merged_rich_doc.paragraphs)
        # Abstract v3 from earlier merge on main was ALSO preserved!
        assert any("Abstract final v3" in p.text for p in merged_rich_doc.paragraphs)
        print("OK 7. Branch section XML grafting clones embedded PNG images and bold runs while preserving prior merges.")

        # 9. Identical-change handling, Conflict detection & all 3 resolutions (keep_main, use_branch, custom)
        call_json("POST", "/api/execute", {"args": ["checkout", "main"]}, token=tok_a, repo_id=repo_a)
        # Create branch IdenticalA and branch ConfA & ConfB from same main commit
        _, _, ed_id_m = call_json("POST", "/api/doc/section/edit", {
            "file": "Research_Paper.docx",
            "branch": "main",
            "section_key": "discussion",
            "new_text": "Discussion updated identically.",
            "summary": "Main discussion edit",
        }, token=tok_a, repo_id=repo_a)
        # Make another branch with the EXACT SAME text on discussion
        call_json("POST", "/api/execute", {"args": ["checkout", "Keywords"]}, token=tok_a, repo_id=repo_a)
        _, _, ed_id_src = call_json("POST", "/api/doc/section/edit", {
            "file": "Research_Paper.docx",
            "branch": "IdenticalSrc",
            "section_key": "discussion",
            "new_text": "Discussion updated identically.",
            "summary": "Identical discussion edit",
        }, token=tok_a, repo_id=repo_a)
        c, _, m_ident = call_json("POST", "/api/doc/merge/preview", {
            "file": "Research_Paper.docx",
            "destination_branch": "main",
            "selections": [{"branch": "IdenticalSrc", "commit_id": ed_id_src["commit_id"], "section_key": "discussion"}],
        }, token=tok_a, repo_id=repo_a)
        assert c == 200 and m_ident["can_merge"] is True and not m_ident["conflicts"], m_ident

        # Conflict case: ConfA & main both edit discussion differently -> 409 blocked until explicit resolution!
        call_json("POST", "/api/execute", {"args": ["checkout", "Abstract"]}, token=tok_a, repo_id=repo_a)
        _, _, ed_conf = call_json("POST", "/api/doc/section/edit", {
            "file": "Research_Paper.docx",
            "branch": "Abstract",
            "section_key": "discussion",
            "new_text": "Conflicting Abstract branch discussion text.",
            "summary": "Divergent discussion edit",
        }, token=tok_a, repo_id=repo_a)
        call_json("POST", "/api/execute", {"args": ["checkout", "main"]}, token=tok_a, repo_id=repo_a)

        c, _, c_prev = call_json("POST", "/api/doc/merge/preview", {
            "file": "Research_Paper.docx",
            "destination_branch": "main",
            "selections": [{"branch": "Abstract", "commit_id": ed_conf["commit_id"], "section_key": "discussion"}],
        }, token=tok_a, repo_id=repo_a)
        assert c == 200 and c_prev["can_merge"] is False and len(c_prev["conflicts"]) == 1, c_prev

        c, _, c_block = call_json("POST", "/api/doc/merge/execute", {
            "file": "Research_Paper.docx",
            "destination_branch": "main",
            "selections": [{"branch": "Abstract", "commit_id": ed_conf["commit_id"], "section_key": "discussion"}],
        }, token=tok_a, repo_id=repo_a)
        assert c == 409 and c_block["success"] is False

        # Resolve conflict with custom text cleanly
        c, _, c_custom = call_json("POST", "/api/doc/merge/execute", {
            "file": "Research_Paper.docx",
            "destination_branch": "main",
            "selections": [{"branch": "Abstract", "commit_id": ed_conf["commit_id"], "section_key": "discussion"}],
            "resolutions": {"discussion": {"choice": "custom", "custom_text": "Combined discussion resolution accepted by author."}},
        }, token=tok_a, repo_id=repo_a)
        assert c == 200 and c_custom["success"], c_custom
        _, _, c_dl = call_raw("GET", c_custom["download_url"], token=tok_a, repo_id=repo_a)
        assert any("Combined discussion resolution accepted by author." in p.text for p in docx.Document(io.BytesIO(c_dl)).paragraphs)

        # Also unit-verify keep_main and use_branch resolution directly
        res_km = docx_workflow.execute_section_merge(
            base_docx,
            [{"branch": "B1", "commit_id": "111", "src_bytes": build_realistic_research_paper(abstract_text="B1 abs"), "base_bytes": build_realistic_research_paper(abstract_text="Old"), "section_key": "abstract"}],
            resolutions={"abstract": {"choice": "keep_main"}},
        )
        assert res_km["merged"] and "Original abstract baseline" in "\n".join(p.text for p in docx.Document(io.BytesIO(res_km["docx_bytes"])).paragraphs)
        res_ub = docx_workflow.execute_section_merge(
            base_docx,
            [{"branch": "B1", "commit_id": "111", "src_bytes": build_realistic_research_paper(abstract_text="Chosen B1 abs"), "base_bytes": build_realistic_research_paper(abstract_text="Old"), "section_key": "abstract"}],
            resolutions={"abstract": {"choice": "use_branch", "branch": "B1"}},
        )
        assert res_ub["merged"] and "Chosen B1 abs" in "\n".join(p.text for p in docx.Document(io.BytesIO(res_ub["docx_bytes"])).paragraphs)
        print("OK 8. Identical changes, conflict blocking (409), and keep_main/use_branch/custom resolutions verified.")

        # 10. Uncertain section mapping prompt & explicit mapping resolution
        _, _, ed_newsec = call_json("POST", "/api/doc/section/edit", {
            "file": "Research_Paper.docx",
            "branch": "FutureSec",
            "section_key": "future_vision",
            "new_title": "Future Vision",
            "new_text": "Planned long-term roadmap.",
            "create_if_missing": True,
            "summary": "Created new Future Vision section",
        }, token=tok_a, repo_id=repo_a)
        assert c == 200 or ed_newsec["success"], ed_newsec
        call_json("POST", "/api/execute", {"args": ["checkout", "main"]}, token=tok_a, repo_id=repo_a)

        c, _, um_prev = call_json("POST", "/api/doc/merge/preview", {
            "file": "Research_Paper.docx",
            "destination_branch": "main",
            "selections": [{"branch": "FutureSec", "commit_id": ed_newsec["commit_id"], "section_key": "future_vision"}],
        }, token=tok_a, repo_id=repo_a)
        assert c == 200 and um_prev["can_merge"] is False and len(um_prev["uncertain_mappings"]) == 1, um_prev

        c, _, um_exec = call_json("POST", "/api/doc/merge/execute", {
            "file": "Research_Paper.docx",
            "destination_branch": "main",
            "selections": [{"branch": "FutureSec", "commit_id": ed_newsec["commit_id"], "section_key": "future_vision"}],
            "section_mappings": {"FutureSec:future_vision": "__append__"},
        }, token=tok_a, repo_id=repo_a)
        assert c == 200 and um_exec["success"], um_exec
        _, _, um_dl = call_raw("GET", um_exec["download_url"], token=tok_a, repo_id=repo_a)
        assert any("Planned long-term roadmap." in p.text for p in docx.Document(io.BytesIO(um_dl)).paragraphs)
        print("OK 9. Uncertain section mapping prompt & explicit __append__ mapping verified.")

        # 11. Guest Mode doc_versions support (preserving existing guest workspace state cleanly)
        guest_dir = db.REPOS_DIR / "guest" / "default"
        import shutil as _sh
        import tempfile as _tf
        g_bak = Path(_tf.mkdtemp(prefix="bl_guest_bak_"))
        if guest_dir.exists():
            _sh.copytree(guest_dir, g_bak / "guest_snap", dirs_exist_ok=True)
        try:
            guest_doc = "Guest_Paper_Test.docx"
            c, _, g_sv = call_json("POST", "/api/doc/version/save", {
                "file": guest_doc,
                "content_b64": base64.b64encode(build_realistic_research_paper()).decode("ascii"),
                "summary": "Guest baseline paper",
            })
            assert c == 200 and g_sv["success"] and g_sv["version"]["author_name"] == "Guest User", g_sv
            c, _, g_ed = call_json("POST", "/api/doc/section/edit", {
                "file": guest_doc,
                "section_key": "abstract",
                "new_text": "Guest edited abstract cleanly.",
                "summary": "Guest abstract edit",
            })
            assert c == 200 and g_ed["success"] and g_ed["version"]["version_num"] == 2
            print("OK 10. Guest mode doc_versions persistence & section editing verified.")
        finally:
            if (g_bak / "guest_snap").exists():
                srv._safe_rmtree(guest_dir)
                _sh.copytree(g_bak / "guest_snap", guest_dir, dirs_exist_ok=True)
            srv._safe_rmtree(g_bak)

        # 12. Security, cross-tenant isolation, malformed DOCX & atomic rollback checks
        c, _, _ = call_json("GET", "/api/doc/documents", token=tok_b, repo_id=repo_a)
        assert c == 403
        c, _, _ = call_json("GET", "/api/doc/sections?file=Research_Paper.docx", token=tok_b, repo_id=repo_a)
        assert c == 403
        c, _, _ = call_json("POST", "/api/doc/section/edit", {
            "file": "Research_Paper.docx", "section_key": "abstract", "new_text": "Hacked"
        }, token=tok_b, repo_id=repo_a)
        assert c == 403
        c, _, _ = call_json("POST", "/api/doc/merge/execute", {
            "file": "Research_Paper.docx", "destination_branch": "main"
        }, token=tok_b, repo_id=repo_a)
        assert c == 403

        # Path traversal & invalid names
        c, _, _ = call_json("GET", "/api/doc/sections?file=../../collaborate.db", token=tok_a, repo_id=repo_a)
        assert c == 400
        c, _, _ = call_json("POST", "/api/doc/section/edit", {
            "file": "Research_Paper.docx", "section_key": "../bad", "new_text": "x"
        }, token=tok_a, repo_id=repo_a)
        assert c == 400
        c, _, _ = call_json("POST", "/api/doc/version/save", {
            "file": "Research_Paper.docx", "branch": "-badflag", "summary": "x"
        }, token=tok_a, repo_id=repo_a)
        assert c == 400
        c, _, _ = call_raw("GET", f"/api/file/download?file=Research_Paper.docx&download_name=../evil.exe", token=tok_a, repo_id=repo_a)
        assert c == 400
        # Extension spoofing on download_name coerced cleanly back to .docx
        c, hdrs, _ = call_raw("GET", f"/api/file/download?file=Research_Paper.docx&download_name=spoof.exe", token=tok_a, repo_id=repo_a)
        assert c == 200 and 'filename="spoof.docx"' in hdrs.get("content-disposition", ""), hdrs

        # Malformed DOCX upload via /api/doc/version/save leaves disk clean
        bad_bytes = b"not-a-valid-zip-docx"
        c, _, bad_sv = call_json("POST", "/api/doc/version/save", {
            "file": "Corrupt.docx",
            "content_b64": base64.b64encode(bad_bytes).decode("ascii"),
            "summary": "Should fail safely",
        }, token=tok_a, repo_id=repo_a)
        assert c == 400 and bad_sv["success"] is False
        assert not (repo_dir_a / "Corrupt.docx").exists()

        # Verify atomic rollback if _run_cpp_sync fails after writing file
        orig_main_bytes = (repo_dir_a / "Research_Paper.docx").read_bytes()
        orig_runner = srv.BranchLiteHandler._run_cpp_sync
        def _failing_commit(self_h, rdir, args):
            if args and args[0] == "commit":
                raise RuntimeError("Simulated commit failure")
            return orig_runner(self_h, rdir, args)
        srv.BranchLiteHandler._run_cpp_sync = _failing_commit
        try:
            c, _, fail_ed = call_json("POST", "/api/doc/section/edit", {
                "file": "Research_Paper.docx",
                "section_key": "abstract",
                "new_text": "Should roll back cleanly!",
            }, token=tok_a, repo_id=repo_a)
            assert c == 400 and fail_ed["success"] is False
            assert (repo_dir_a / "Research_Paper.docx").read_bytes() == orig_main_bytes
        finally:
            srv.BranchLiteHandler._run_cpp_sync = orig_runner

        print("OK 11. Multi-tenant 403 isolation, traversal/spoof guards, malformed DOCX rejection, and atomic rollback verified.")
        print("\n" + "=" * 74)
        print("ALL 11 STEP 2 DOCUMENT ENGINE & BACKEND TEST GROUPS PASSED!")
        print("=" * 74)
    finally:
        cleanup_user(uid_a)
        cleanup_user(uid_b)
        for gp in guest_cleanup_paths:
            try:
                if gp.exists():
                    gp.unlink()
            except Exception:
                pass
        conn = db.get_db()
        try:
            conn.execute("DELETE FROM doc_versions WHERE repo_id = 'guest_default' AND file_path = 'Guest_Paper_Test.docx'")
            conn.commit()
        finally:
            conn.close()
        # Clean guest git objects created by test cleanly if guest repo only had Guest_Paper_Test.docx commits
        # Note: reset guest_default cleanly if guest_default had only README.md prior? Just remove Guest_Paper_Test.docx from index if left.
        guest_dir = db.REPOS_DIR / "guest" / "default"
        for cid in guest_cleanup_commits:
            cp = guest_dir / ".branchlite" / "commits" / cid
            if cp.exists():
                try:
                    # Leave existing guest repo commits untouched if referenced by HEAD, otherwise cleanup doc_versions handled above.
                    pass
                except Exception:
                    pass


if __name__ == "__main__":
    run_tests()
