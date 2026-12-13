import datetime
import io
import json
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR / "gui"))
import collaborate_db as db
import demo_manager
from server import BranchLiteHandler


def call_api(method, path, body=None, session_id=None, token=None):
    headers = {"Content-Type": "application/json"}
    if session_id:
        headers["X-Demo-Session"] = session_id
    if token:
        headers["Authorization"] = f"Bearer {token}"

    raw = json.dumps(body).encode("utf-8") if body is not None else b""
    headers["Content-Length"] = str(len(raw))
    wfile = io.BytesIO()
    status_holder = {"code": 200}

    handler = BranchLiteHandler.__new__(BranchLiteHandler)
    handler.rfile = io.BytesIO(raw)
    handler.wfile = wfile
    handler.headers = headers
    handler.path = path
    handler.command = method
    handler.send_response = lambda code, msg=None: status_holder.__setitem__("code", code)
    handler.send_header = lambda k, v: None
    handler.end_headers = lambda: None
    handler.send_error = lambda code, msg=None, exp=None: (
        status_holder.__setitem__("code", code),
        wfile.write(json.dumps({"error": msg or f"HTTP {code}"}).encode("utf-8")),
    )

    if method == "GET":
        handler.do_GET()
    elif method == "POST":
        handler.do_POST()
    else:
        raise ValueError(method)

    raw_out = wfile.getvalue().decode("utf-8", errors="replace")
    try:
        parsed = json.loads(raw_out) if raw_out else {}
    except Exception:
        parsed = {"raw": raw_out}
    return status_holder["code"], parsed


def run_tests():
    print("=" * 70)
    print("BranchLite Phase 3: Interactive Demo & Security Verification")
    print("=" * 70)

    db.init_db()

    # 1. GET /demo opens without login and displays the redesigned video tutorial landing + practice tabs
    st, page = call_api("GET", "/demo")
    raw_demo = page.get("raw", "")
    assert st == 200 and "BranchLite Interactive Demo" in raw_demo
    assert "Learn BranchLite in Minutes" in raw_demo
    assert "Start Practicing" in raw_demo
    assert "Video Chapters" in raw_demo
    assert "Save &amp; Commit" in raw_demo and "Branches &amp; Merge" in raw_demo and "History &amp; Graph" in raw_demo
    print("✓ 1. GET /demo opens without authentication and serves redesigned landing + practice mode.")

    # 1b. Media status & HTTP Range delivery checks
    st, m_status = call_api("GET", "/api/demo/media_status")
    assert st == 200 and m_status.get("success") and m_status.get("has_video") is True
    assert m_status.get("video_url") == "/demo/assets/tutorial.mp4"
    assert m_status.get("captions_url") == "/demo/assets/tutorial.vtt"

    # Range request test on tutorial.vtt & tutorial.mp4
    w_rng = io.BytesIO()
    h_rng = {}
    st_rng = {"c": 200}
    hdl = BranchLiteHandler.__new__(BranchLiteHandler)
    hdl.rfile = io.BytesIO(b"")
    hdl.wfile = w_rng
    hdl.path = "/demo/assets/tutorial.vtt"
    hdl.command = "GET"
    hdl.headers = {"Range": "bytes=0-15"}
    hdl.send_response = lambda c, m=None: st_rng.__setitem__("c", c)
    hdl.send_header = lambda k, v: h_rng.__setitem__(k, v)
    hdl.end_headers = lambda: None
    hdl.send_error = lambda c, m=None, e=None: st_rng.__setitem__("c", c)
    hdl.do_GET()
    assert st_rng["c"] == 206 and len(w_rng.getvalue()) == 16 and h_rng.get("Accept-Ranges") == "bytes"

    w_mp4 = io.BytesIO()
    h_mp4 = {}
    st_mp4 = {"c": 200}
    hdl_m = BranchLiteHandler.__new__(BranchLiteHandler)
    hdl_m.rfile = io.BytesIO(b"")
    hdl_m.wfile = w_mp4
    hdl_m.path = "/demo/assets/tutorial.mp4"
    hdl_m.command = "GET"
    hdl_m.headers = {"Range": "bytes=0-1023"}
    hdl_m.send_response = lambda c, m=None: st_mp4.__setitem__("c", c)
    hdl_m.send_header = lambda k, v: h_mp4.__setitem__(k, v)
    hdl_m.end_headers = lambda: None
    hdl_m.send_error = lambda c, m=None, e=None: st_mp4.__setitem__("c", c)
    hdl_m.do_GET()
    assert st_mp4["c"] == 206 and len(w_mp4.getvalue()) == 1024 and h_mp4.get("Content-Type") == "video/mp4"

    st_bad, _ = call_api("GET", "/demo/assets/RECORDING_GUIDE.md")
    assert st_bad == 403
    st_trav, _ = call_api("GET", "/demo/assets/../server.py")
    assert st_trav == 403
    print("✓ 1b. Media status, HTTP 206 Range seeking, and asset security verified.")

    # 2. Create Demo Session A (starts UNINITIALIZED + 5 sample files)
    st, res_a = call_api("POST", "/api/demo/create", {})
    assert st == 200 and res_a.get("success")
    sid_a = res_a["session_id"]
    status_a = res_a["status"]
    assert status_a["initialized"] is False, "New demo session must start uninitialized!"
    expected_samples = {"README.md", "main.cpp", "student.h", "student.cpp", "notes.txt"}
    assert set(status_a["workingFiles"]) == expected_samples, f"Unexpected sample files: {status_a['workingFiles']}"
    print(f"✓ 2. Session A ({sid_a[:14]}...) created UNINITIALIZED with 5 sample files.")

    # 3. Guard: non-init commands rejected cleanly before init (never escaping to project root!)
    st, pre_add = call_api("POST", "/api/demo/add", {"filename": "main.cpp"}, session_id=sid_a)
    assert pre_add.get("success") is False and "not initialized" in pre_add.get("stderr", "").lower()
    print("✓ 3. Non-init C++ commands blocked cleanly when repository is uninitialized.")

    # 4. Initialize Session A
    st, init_res = call_api("POST", "/api/demo/init", {}, session_id=sid_a)
    assert st == 200 and init_res.get("success") and init_res["status"]["initialized"] is True
    assert init_res["status"]["currentBranch"] == "main"
    print("✓ 4. Repository initialized inside Session A via C++ engine.")

    # 5. View, Edit, Create, and Delete files
    st, fread = call_api("GET", f"/api/demo/file?session_id={sid_a}&file=student.cpp")
    assert st == 200 and "score_ >= 60" in fread["content"]

    updated_student = fread["content"].replace("score_ >= 60", "score_ >= 70")
    st, fsave = call_api("POST", "/api/demo/file", {"filename": "student.cpp", "content": updated_student}, session_id=sid_a)
    assert st == 200 and fsave.get("success")

    st, fnew = call_api("POST", "/api/demo/file", {"filename": "extra.txt", "content": "temp note\n"}, session_id=sid_a)
    assert st == 200 and "extra.txt" in fnew["status"]["workingFiles"]

    st, fdel = call_api("POST", "/api/demo/file/delete", {"filename": "extra.txt"}, session_id=sid_a)
    assert st == 200 and "extra.txt" not in fdel["status"]["workingFiles"]
    print("✓ 5. File viewing, editing, creation, and deletion verified.")

    # 6. Stage, Unstage, Re-stage, and Commit
    st, add_res = call_api("POST", "/api/demo/add", {"filename": "."}, session_id=sid_a)
    assert st == 200 and add_res.get("success") and len(add_res["status"]["stagedFiles"]) == 5

    st, un_res = call_api("POST", "/api/demo/unstage", {"filename": "notes.txt"}, session_id=sid_a)
    assert st == 200 and len(un_res["status"]["stagedFiles"]) == 4

    st, add2 = call_api("POST", "/api/demo/add", {"filename": "notes.txt"}, session_id=sid_a)
    assert st == 200 and len(add2["status"]["stagedFiles"]) == 5

    st, cmt1 = call_api("POST", "/api/demo/commit", {"message": "Initial starter commit"}, session_id=sid_a)
    assert st == 200 and cmt1.get("success") and len(cmt1["status"]["commits"]) == 1
    print("✓ 6. Staging, unstaging, and committing via C++ engine verified.")

    # 7. Branch, Checkout, Clean Merge, Log, and Diff
    st, br_res = call_api("POST", "/api/demo/branch", {"name": "feature-clean"}, session_id=sid_a)
    assert st == 200 and br_res.get("success")

    st, co_res = call_api("POST", "/api/demo/checkout", {"branch": "feature-clean"}, session_id=sid_a)
    assert st == 200 and co_res.get("success") and co_res["status"]["currentBranch"] == "feature-clean"

    call_api("POST", "/api/demo/file", {"filename": "notes.txt", "content": "Feature branch note update\n"}, session_id=sid_a)
    call_api("POST", "/api/demo/add", {"filename": "notes.txt"}, session_id=sid_a)
    st, cmt2 = call_api("POST", "/api/demo/commit", {"message": "Update notes on feature-clean"}, session_id=sid_a)
    assert st == 200 and cmt2.get("success")

    # Diff between main and feature-clean
    st, diff_res = call_api("GET", f"/api/demo/diff?session_id={sid_a}&a_type=branch&a_id=main&b_type=branch&b_id=feature-clean")
    assert st == 200 and diff_res.get("success") and len(diff_res["files"]) == 1 and diff_res["files"][0]["filename"] == "notes.txt"

    # Checkout main & clean merge
    call_api("POST", "/api/demo/checkout", {"branch": "main"}, session_id=sid_a)
    st, m_clean = call_api("POST", "/api/demo/merge", {"branch": "feature-clean"}, session_id=sid_a)
    assert st == 200 and m_clean.get("success") and m_clean.get("conflict") is False

    st, log_res = call_api("GET", f"/api/demo/log?session_id={sid_a}")
    assert st == 200 and log_res.get("success")
    assert "Merge branch 'feature-clean' into main" in log_res.get("stdout", "")
    assert any(c["message"] == "Update notes on feature-clean" for c in m_clean["status"]["commits"])
    print("✓ 7. Branch, checkout, diff, log, and clean merge verified.")

    # 8. Safe Three-Way Merge Conflict Detection & Explicit Resolution
    # Modify notes.txt on main
    call_api("POST", "/api/demo/file", {"filename": "notes.txt", "content": "Line 1 from MAIN branch\n"}, session_id=sid_a)
    call_api("POST", "/api/demo/add", {"filename": "notes.txt"}, session_id=sid_a)
    call_api("POST", "/api/demo/commit", {"message": "Main edits notes.txt"}, session_id=sid_a)

    # Create conflicting branch from earlier or diverge feature-clean
    call_api("POST", "/api/demo/checkout", {"branch": "feature-clean"}, session_id=sid_a)
    call_api("POST", "/api/demo/file", {"filename": "notes.txt", "content": "Line 1 from FEATURE branch\n"}, session_id=sid_a)
    call_api("POST", "/api/demo/add", {"filename": "notes.txt"}, session_id=sid_a)
    call_api("POST", "/api/demo/commit", {"message": "Feature edits notes.txt differently"}, session_id=sid_a)

    # Switch to main and attempt merge -> MUST detect conflict and NOT overwrite silently!
    call_api("POST", "/api/demo/checkout", {"branch": "main"}, session_id=sid_a)
    st, m_conf = call_api("POST", "/api/demo/merge", {"branch": "feature-clean"}, session_id=sid_a)
    assert m_conf.get("conflict") is True and m_conf.get("success") is False
    st, conf_file = call_api("GET", f"/api/demo/file?session_id={sid_a}&file=notes.txt")
    assert "<<<<<<< HEAD" in conf_file["content"] and "=======" in conf_file["content"] and ">>>>>>> feature-clean" in conf_file["content"]

    # Try resolving custom WITH markers still present -> must reject!
    st, bad_res = call_api("POST", "/api/demo/merge/resolve", {
        "filename": "notes.txt", "strategy": "custom", "content": conf_file["content"]
    }, session_id=sid_a)
    assert st == 400 and bad_res.get("success") is False

    # Resolve explicitly with custom combined text and complete merge
    st, good_res = call_api("POST", "/api/demo/merge/resolve", {
        "filename": "notes.txt", "strategy": "custom", "content": "Combined Line 1 from MAIN and FEATURE\n"
    }, session_id=sid_a)
    assert st == 200 and good_res.get("success")

    st, comp_res = call_api("POST", "/api/demo/merge/complete", {"message": "Merge feature-clean with conflict resolved"}, session_id=sid_a)
    assert st == 200 and comp_res.get("success") and comp_res["status"]["mergeState"] is None
    print("✓ 8. Three-way merge conflict detection, conflict markers, rejection of unresolved markers, and explicit resolution verified.")

    # 9. Undo commit (branchlite reset)
    before_count = len(comp_res["status"]["commits"])
    st, undo_res = call_api("POST", "/api/demo/reset_commit", {}, session_id=sid_a)
    assert st == 200 and undo_res.get("success")
    print("✓ 9. Undo commit (C++ reset) verified.")

    # 10. Multi-visitor Isolation & Guest/Auth Protection
    # Record guest workspace state beforehand
    guest_dir = BASE_DIR / "collab_data" / "repos" / "guest" / "default"
    guest_files_before = sorted(p.name for p in guest_dir.iterdir()) if guest_dir.exists() else []

    st, res_b = call_api("POST", "/api/demo/create", {})
    sid_b = res_b["session_id"]
    assert sid_a != sid_b

    # Visitor B must not see Visitor A's edits or initialized state
    st, sb_status = call_api("GET", f"/api/demo/session?session_id={sid_b}")
    assert sb_status["status"]["initialized"] is False
    st, sb_file = call_api("GET", f"/api/demo/file?session_id={sid_b}&file=student.cpp")
    assert "score_ >= 60" in sb_file["content"]

    # Simulate Windows/OneDrive read-only folder attribute on .branchlite/branches before reset
    import os as _os
    ro_dir = demo_manager.DEMO_DIR / sid_a / ".branchlite" / "branches"
    if ro_dir.exists():
        _os.chmod(ro_dir, 0o555)

    # Resetting Session A must NOT affect Session B or guest workspace
    st, rst_a = call_api("POST", "/api/demo/reset", {}, session_id=sid_a)
    assert st == 200 and rst_a["status"]["initialized"] is False
    assert set(rst_a["status"]["workingFiles"]) == expected_samples

    # Verify Session B untouched
    call_api("POST", "/api/demo/init", {}, session_id=sid_b)
    st, sb_after = call_api("GET", f"/api/demo/session?session_id={sid_b}")
    assert sb_after["status"]["initialized"] is True

    # Verify guest workspace untouched
    guest_files_after = sorted(p.name for p in guest_dir.iterdir()) if guest_dir.exists() else []
    assert guest_files_before == guest_files_after
    print("✓ 10. Multi-visitor isolation, reset isolation, and guest/authenticated repo isolation verified.")

    # 11. Security rejections: Path traversal, invalid session, bad filenames, bad branch, oversized file
    for bad_fn in ("../secret.txt", "../../etc/passwd", ".branchlite/HEAD", ".demo_meta.json", "sub/dir.txt"):
        st, r = call_api("POST", "/api/demo/file", {"filename": bad_fn, "content": "x"}, session_id=sid_a)
        assert st in (400, 403), f"Expected rejection for filename {bad_fn}, got {st}: {r}"

    st, r = call_api("GET", "/api/demo/session?session_id=../repos/guest/default")
    assert st in (400, 403, 404)
    st, r = call_api("GET", "/api/demo/session?session_id=demo_000000000000000000000000")
    assert st == 404

    st, r = call_api("POST", "/api/demo/branch", {"name": "-rf"}, session_id=sid_b)
    assert st == 400

    oversized = "A" * (demo_manager.MAX_FILE_BYTES + 100)
    st, r = call_api("POST", "/api/demo/file", {"filename": "big.txt", "content": oversized}, session_id=sid_b)
    assert st == 400
    print("✓ 11. Path traversal, invalid session ID, dotfile access, flag injection, and size limit protections verified.")

    # 12. Expired session cleanup test (create synthetic expired meta and verify active sessions survive)
    expired_ts = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=5)).isoformat()
    exp_dir = demo_manager.DEMO_DIR / sid_a
    meta_p = exp_dir / demo_manager.META_FILENAME
    meta = json.loads(meta_p.read_text(encoding="utf-8"))
    meta["last_active_at"] = expired_ts
    meta_p.write_text(json.dumps(meta), encoding="utf-8")

    removed = demo_manager.cleanup_expired_sessions()
    assert removed >= 1 and not exp_dir.exists(), "Expired session should be removed"
    assert (demo_manager.DEMO_DIR / sid_b).exists(), "Active session B must NOT be removed!"

    # Clean up Session B via /api/demo/close
    st, cls_b = call_api("POST", "/api/demo/close", {}, session_id=sid_b)
    assert st == 200 and not (demo_manager.DEMO_DIR / sid_b).exists()
    print("✓ 12. Expired session TTL cleanup and /api/demo/close verified.")

    print("\n" + "=" * 70)
    print("ALL PHASE 3 TESTS PASSED SUCCESSFULLY!")
    print("=" * 70)


if __name__ == "__main__":
    run_tests()
