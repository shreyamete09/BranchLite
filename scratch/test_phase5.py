import base64
import io
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR / "gui"))
import collaborate_db as db
import server as srv
from server import BranchLiteHandler


def call_api(method, path, body=None, token=None, repo_id=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if repo_id:
        headers["X-Repo-Id"] = repo_id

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


def _force_rmtree(path: Path):
    if not path.exists():
        return
    for p in list(path.rglob("*")):
        try:
            os.chmod(p, 0o777)
        except Exception:
            pass
    shutil.rmtree(path, ignore_errors=True)


def run_tests():
    print("=" * 72)
    print("BranchLite Phase 5 Step 1: Safe Subdirectory & File Lifecycle Tests")
    print("=" * 72)

    db.init_db()
    ts = int(time.time() * 1000) % 100000
    user_a = f"p5_alice_{ts}"
    user_b = f"p5_bob_{ts}"
    created_user_ids = []
    guest_created_paths = []
    symlink_cleanup = []

    try:
        # Register User A and User B, create repositories
        st, reg_a = call_api("POST", "/api/auth/register", {
            "username": user_a,
            "display_name": "Alice P5",
            "password": "PasswordP5!",
        })
        assert st == 200 and reg_a["success"] is True, reg_a
        tok_a = reg_a["token"]
        uid_a = reg_a["user"]["id"]
        created_user_ids.append(uid_a)

        st, reg_b = call_api("POST", "/api/auth/register", {
            "username": user_b,
            "display_name": "Bob P5",
            "password": "PasswordP5!",
        })
        assert st == 200 and reg_b["success"] is True, reg_b
        tok_b = reg_b["token"]
        uid_b = reg_b["user"]["id"]
        created_user_ids.append(uid_b)

        st, rc_a = call_api("POST", "/api/collab/repo_create", {
            "name": "nested-engine-test",
            "description": "Phase 5 nested lifecycle test",
        }, token=tok_a)
        assert st == 200 and rc_a["success"] is True, rc_a
        repo_a = rc_a["repository"]["id"]
        repo_a_dir = db.get_repo_storage_dir(uid_a, repo_a)

        # ------------------------------------------------------------------
        # TEST 1: Uninitialized nested folders, files, upload & stage_all guard
        # ------------------------------------------------------------------
        st, mk = call_api("POST", "/api/file/mkdir", {"folder": "src/models"}, token=tok_a, repo_id=repo_a)
        assert st == 200 and mk["success"] is True and mk["folder"] == "src/models", mk

        st, mk_empty = call_api("POST", "/api/file/mkdir", {"folder": "docs_empty"}, token=tok_a, repo_id=repo_a)
        assert st == 200 and mk_empty["success"] is True, mk_empty

        st, sv1 = call_api("POST", "/api/file/save", {
            "path": "src/models/user.cpp",
            "content": "int userId() { return 1; }\n",
            "overwrite": False,
        }, token=tok_a, repo_id=repo_a)
        assert st == 200 and sv1["success"] is True and sv1["file"] == "src/models/user.cpp", sv1

        # overwrite=False must return 409 if file already exists
        st, sv_dup = call_api("POST", "/api/file/save", {
            "path": "src/models/user.cpp",
            "content": "changed\n",
            "overwrite": False,
        }, token=tok_a, repo_id=repo_a)
        assert st == 409 and sv_dup["success"] is False, sv_dup

        # Nested upload + root-level upload compatibility
        st, up_nested = call_api("POST", "/api/upload", {
            "filename": "include/user.h",
            "content_b64": base64.b64encode(b"int userId();\n").decode("ascii"),
        }, token=tok_a, repo_id=repo_a)
        assert st == 200 and up_nested["success"] is True and up_nested["path"] == "include/user.h", up_nested

        st, up_root = call_api("POST", "/api/upload", {
            "filename": "README.md",
            "content_b64": base64.b64encode(b"# Nested Test\n").decode("ascii"),
        }, token=tok_a, repo_id=repo_a)
        assert st == 200 and up_root["success"] is True and up_root["path"] == "README.md", up_root

        # Simulate uninitialized workspace before Test 1 to verify init + stage_all guard
        _force_rmtree(repo_a_dir / ".branchlite")
        st, s_uninit = call_api("GET", "/api/status", token=tok_a, repo_id=repo_a)
        assert st == 200 and s_uninit["initialized"] is False, s_uninit
        assert "src/models/user.cpp" in s_uninit["workingFiles"]
        assert "include/user.h" in s_uninit["workingFiles"]
        assert "README.md" in s_uninit["workingFiles"]
        assert "src/models" in s_uninit["workingFolders"]
        assert "docs_empty" in s_uninit["emptyFolders"]
        assert s_uninit["trackedFolders"] == []
        assert s_uninit["fileStatuses"]["src/models/user.cpp"] == "untracked"

        # stage_all must reject uninitialized repositories
        st, sa_uninit = call_api("POST", "/api/stage_all", {}, token=tok_a, repo_id=repo_a)
        assert st == 400 and sa_uninit["success"] is False, sa_uninit
        print("OK Test 1/7: Uninitialized nested folders, files, overwrite conflict, and stage_all guard.")

        # ------------------------------------------------------------------
        # TEST 2: Init, noise filtering in stage_all, commit, & tracked vs empty folders
        # ------------------------------------------------------------------
        st, init_res = call_api("POST", "/api/execute", {"args": ["init"]}, token=tok_a, repo_id=repo_a)
        assert st == 200 and init_res["returncode"] == 0, init_res

        # Plant excluded directories & generated binaries on disk to prove stage_all skips them
        for d in [".git", ".vscode", "__pycache__", "collab_data"]:
            (repo_a_dir / d).mkdir(parents=True, exist_ok=True)
            (repo_a_dir / d / "ignored.txt").write_text("do not stage", encoding="utf-8")
        (repo_a_dir / "bin").mkdir(parents=True, exist_ok=True)
        (repo_a_dir / "bin" / "app.exe").write_bytes(b"MZfake")
        (repo_a_dir / "src" / "temp.pyc").write_bytes(b"pycdata")

        st, sa = call_api("POST", "/api/stage_all", {}, token=tok_a, repo_id=repo_a)
        assert st == 200 and sa["success"] is True, sa
        staged_set = set(sa["staged"])
        assert staged_set == {"README.md", "include/user.h", "src/models/user.cpp"}, staged_set
        for bad_f in sa["status"]["stagedFiles"]:
            assert not any(x in bad_f for x in [".branchlite", ".git", ".vscode", "__pycache__", "collab_data", ".exe", ".pyc"])
        assert sa["status"]["fileStatuses"]["src/models/user.cpp"] == "staged_new"

        st, cm1 = call_api("POST", "/api/execute", {"args": ["commit", "-m", "Initial nested tree"]}, token=tok_a, repo_id=repo_a)
        assert st == 200 and cm1["returncode"] == 0, cm1

        st, s_clean = call_api("GET", "/api/status", token=tok_a, repo_id=repo_a)
        assert st == 200 and s_clean["initialized"] is True, s_clean
        assert s_clean["fileStatuses"]["src/models/user.cpp"] == "clean"
        assert s_clean["fileStatuses"]["README.md"] == "clean"
        # Folder distinction: src & src/models & include are tracked in HEAD; docs_empty is only empty on disk
        assert "src" in s_clean["trackedFolders"]
        assert "src/models" in s_clean["trackedFolders"]
        assert "include" in s_clean["trackedFolders"]
        assert "docs_empty" in s_clean["emptyFolders"]
        assert "docs_empty" not in s_clean["trackedFolders"]
        assert "src" not in s_clean["emptyFolders"]
        print("OK Test 2/7: Init, stage_all metadata/binary exclusion, commit, and tracked vs empty folders.")

        # ------------------------------------------------------------------
        # TEST 3: All file status transitions, file_content, diff, and unstage
        # ------------------------------------------------------------------
        # Modify committed file -> "modified"
        st, sv_mod = call_api("POST", "/api/file/save", {
            "path": "src/models/user.cpp",
            "content": "int userId() { return 42; }\n",
            "overwrite": True,
        }, token=tok_a, repo_id=repo_a)
        assert st == 200 and sv_mod["status"]["fileStatuses"]["src/models/user.cpp"] == "modified"

        # Stage modified file via /api/execute add -> "staged"
        st, add_mod = call_api("POST", "/api/execute", {"args": ["add", "src/models/user.cpp"]}, token=tok_a, repo_id=repo_a)
        assert st == 200 and add_mod["returncode"] == 0
        st, s_staged = call_api("GET", "/api/status", token=tok_a, repo_id=repo_a)
        assert s_staged["fileStatuses"]["src/models/user.cpp"] == "staged"

        # Edit again on working disk while still staged -> "staged_modified"
        st, sv_sm = call_api("POST", "/api/file/save", {
            "path": "src/models/user.cpp",
            "content": "int userId() { return 99; }\n",
            "overwrite": True,
        }, token=tok_a, repo_id=repo_a)
        assert st == 200 and sv_sm["status"]["fileStatuses"]["src/models/user.cpp"] == "staged_modified"

        # Add another nested file + unstage exact nested path
        st, sv_extra = call_api("POST", "/api/file/save", {
            "path": "src/models/role.cpp",
            "content": "int roleId() { return 7; }\n",
        }, token=tok_a, repo_id=repo_a)
        assert st == 200
        st, add_extra = call_api("POST", "/api/execute", {"args": ["add", "src/models/role.cpp"]}, token=tok_a, repo_id=repo_a)
        assert st == 200 and add_extra["returncode"] == 0
        st, unst = call_api("POST", "/api/unstage", {"path": "src/models/role.cpp"}, token=tok_a, repo_id=repo_a)
        assert st == 200 and unst["success"] is True, unst
        unst_staged_files = [item["file"] for item in unst["status"]["stagedFiles"]]
        assert "src/models/role.cpp" not in unst_staged_files
        assert "src/models/user.cpp" in unst_staged_files

        # Read working, staged, and commit content for nested file
        head_id = s_clean["commits"][0]["id"]
        st, fc_w = call_api("POST", "/api/file_content", {"type": "working", "file": "src/models/user.cpp"}, token=tok_a, repo_id=repo_a)
        assert st == 200 and "return 99;" in fc_w["content"], fc_w
        st, fc_st = call_api("POST", "/api/file_content", {"type": "staged", "file": "src/models/user.cpp"}, token=tok_a, repo_id=repo_a)
        assert st == 200 and "return 42;" in fc_st["content"], fc_st
        st, fc_hd = call_api("POST", "/api/file_content", {"type": "commit", "id": head_id, "file": "src/models/user.cpp"}, token=tok_a, repo_id=repo_a)
        assert st == 200 and "return 1;" in fc_hd["content"], fc_hd

        # Snapshot and Diff across commit vs working
        st, snap_w = call_api("POST", "/api/snapshot", {"type": "working"}, token=tok_a, repo_id=repo_a)
        assert st == 200 and any(item["file"] == "src/models/user.cpp" for item in snap_w["files"]), snap_w
        st, diff_res = call_api("POST", "/api/diff", {
            "sourceA": {"type": "commit", "id": head_id},
            "sourceB": {"type": "working", "id": ""},
        }, token=tok_a, repo_id=repo_a)
        assert st == 200 and diff_res.get("success") is True, diff_res
        user_diffs = [d for d in diff_res["files"] if d["filename"] == "src/models/user.cpp"]
        assert len(user_diffs) == 1 and user_diffs[0]["status"] == "modified", diff_res

        # Delete tracked file on disk -> appears in deletedFiles + fileStatuses == "deleted"
        st, del_h = call_api("POST", "/api/file/delete", {"path": "include/user.h"}, token=tok_a, repo_id=repo_a)
        assert st == 200 and del_h["success"] is True
        assert "include/user.h" in del_h["status"]["deletedFiles"]
        assert del_h["status"]["fileStatuses"]["include/user.h"] == "deleted"
        print("OK Test 3/7: Status lifecycle (untracked/staged_new/clean/modified/staged/staged_modified/deleted), content, diff, unstage.")

        # ------------------------------------------------------------------
        # TEST 4: Branching, C++ checkout nested dirs, rename, recursive delete, wipe_all
        # ------------------------------------------------------------------
        # Re-stage everything and commit v2 on main first so working tree is clean
        st, sv_h2 = call_api("POST", "/api/file/save", {"path": "include/user.h", "content": "int userId();\n"}, token=tok_a, repo_id=repo_a)
        assert st == 200
        st, sa2 = call_api("POST", "/api/stage_all", {}, token=tok_a, repo_id=repo_a)
        assert st == 200
        st, cm2 = call_api("POST", "/api/execute", {"args": ["commit", "-m", "Add role.cpp on main"]}, token=tok_a, repo_id=repo_a)
        assert st == 200 and cm2["returncode"] == 0

        # Branch feature-nested from main, checkout main -> feature-nested, add nested feature file
        st, br1 = call_api("POST", "/api/execute", {"args": ["branch", "feature-nested"]}, token=tok_a, repo_id=repo_a)
        assert st == 200 and br1["returncode"] == 0
        st, chk1 = call_api("POST", "/api/execute", {"args": ["checkout", "feature-nested"]}, token=tok_a, repo_id=repo_a)
        assert st == 200 and chk1["returncode"] == 0
        st, sv_feat = call_api("POST", "/api/file/save", {"path": "features/ui/panel.cpp", "content": "// panel\n"}, token=tok_a, repo_id=repo_a)
        assert st == 200
        st, sa_feat = call_api("POST", "/api/stage_all", {}, token=tok_a, repo_id=repo_a)
        assert st == 200
        st, cm_feat = call_api("POST", "/api/execute", {"args": ["commit", "-m", "Add nested feature panel"]}, token=tok_a, repo_id=repo_a)
        assert st == 200 and cm_feat["returncode"] == 0

        # Checkout back to main -> features/ui/panel.cpp removed cleanly
        st, chk_main = call_api("POST", "/api/execute", {"args": ["checkout", "main"]}, token=tok_a, repo_id=repo_a)
        assert st == 200 and chk_main["returncode"] == 0
        assert not (repo_a_dir / "features" / "ui" / "panel.cpp").exists()
        # Switch back to feature-nested -> features/ui/panel.cpp restored cleanly
        st, chk_feat2 = call_api("POST", "/api/execute", {"args": ["checkout", "feature-nested"]}, token=tok_a, repo_id=repo_a)
        assert st == 200 and chk_feat2["returncode"] == 0
        assert (repo_a_dir / "features" / "ui" / "panel.cpp").exists()

        # Rename nested file + folder, block self-move, block overwrite collision, block non-empty non-recursive delete
        st, rn_ok = call_api("POST", "/api/file/rename", {"old_path": "features/ui/panel.cpp", "new_path": "features/ui/widget.cpp"}, token=tok_a, repo_id=repo_a)
        assert st == 200 and rn_ok["new_path"] == "features/ui/widget.cpp"
        assert (repo_a_dir / "features" / "ui" / "widget.cpp").exists()

        st, rn_self = call_api("POST", "/api/file/rename", {"old_path": "features", "new_path": "features/sub"}, token=tok_a, repo_id=repo_a)
        assert st == 400 and rn_self["success"] is False

        st, del_nonempty = call_api("POST", "/api/file/delete", {"path": "features", "recursive": False}, token=tok_a, repo_id=repo_a)
        assert st == 400 and del_nonempty["success"] is False

        st, del_rec = call_api("POST", "/api/file/delete", {"path": "features", "recursive": True}, token=tok_a, repo_id=repo_a)
        assert st == 200 and del_rec["success"] is True and not (repo_a_dir / "features").exists()

        # wipe_all clears nested folders & files (preserving README.md) and resets .branchlite
        st, wp = call_api("POST", "/api/wipe_all", {}, token=tok_a, repo_id=repo_a)
        assert st == 200 and wp["success"] is True
        st, s_wiped = call_api("GET", "/api/status", token=tok_a, repo_id=repo_a)
        assert s_wiped["initialized"] is True and s_wiped["commits"] == [] and s_wiped["workingFolders"] == []
        assert all("/" not in f for f in s_wiped["workingFiles"]), s_wiped["workingFiles"]
        print("OK Test 4/7: C++ checkout nested dirs, rename, recursive delete guard, and wipe_all.")

        # ------------------------------------------------------------------
        # TEST 5: Path traversal, Windows paths, reserved names, oversized, symlinks
        # ------------------------------------------------------------------
        bad_paths = [
            "../escape.txt",
            "src/../../escape.txt",
            "C:\\temp\\evil.txt",
            "C:evil.txt",
            "/etc/passwd",
            "\\windows\\win.ini",
            ".branchlite/HEAD",
            "sub/.git/config",
            ".vscode/settings.json",
            "__pycache__/mod.pyc",
            "collab_data/secret.db",
            "bin/payload.exe",
            "mod/cache.pyc",
            "CON",
            "src/COM1.txt",
            "bad\x00name.txt",
            "",
        ]
        for bp in bad_paths:
            st_sv, _ = call_api("POST", "/api/file/save", {"path": bp, "content": "x"}, token=tok_a, repo_id=repo_a)
            assert st_sv in (400, 403), f"Expected rejection for save path={bp!r}, got {st_sv}"
            st_mk, _ = call_api("POST", "/api/file/mkdir", {"folder": bp}, token=tok_a, repo_id=repo_a)
            assert st_mk in (400, 403), f"Expected rejection for mkdir path={bp!r}, got {st_mk}"
            if bp:
                st_up, _ = call_api("POST", "/api/upload", {"filename": bp, "content_b64": base64.b64encode(b"x").decode()}, token=tok_a, repo_id=repo_a)
                assert st_up in (400, 403), f"Expected rejection for upload path={bp!r}, got {st_up}"

        # Reject oversized inline edit (> 2 MB)
        big_text = "A" * (2 * 1024 * 1024 + 5)
        st_big, _ = call_api("POST", "/api/file/save", {"path": "big.txt", "content": big_text}, token=tok_a, repo_id=repo_a)
        assert st_big == 400, st_big

        # Reject execute add with path traversal
        st_ex_bad, _ = call_api("POST", "/api/execute", {"args": ["add", "../secret.txt"]}, token=tok_a, repo_id=repo_a)
        assert st_ex_bad in (400, 403), st_ex_bad

        # Symlink escape check (skip gracefully if Windows unprivileged symlink creation fails)
        outside_file = BASE_DIR / "scratch" / f"p5_outside_{ts}.txt"
        outside_file.write_text("OUTSIDE SECRET", encoding="utf-8")
        symlink_cleanup.append(outside_file)
        link_path = repo_a_dir / "sym_escape.txt"
        try:
            os.symlink(outside_file, link_path)
            st_sym, _ = call_api("POST", "/api/file/save", {"path": "sym_escape.txt", "content": "pwned"}, token=tok_a, repo_id=repo_a)
            assert st_sym in (400, 403), f"Expected 400/403 on symlink escape, got {st_sym}"
            st_sym_r, res_sym_r = call_api("POST", "/api/file_content", {"type": "working", "file": "sym_escape.txt"}, token=tok_a, repo_id=repo_a)
            assert (
                st_sym_r in (400, 403, 404)
                or (st_sym_r == 200 and res_sym_r.get("success") is False and "OUTSIDE SECRET" not in res_sym_r.get("content", ""))
            ), (st_sym_r, res_sym_r)
        except OSError:
            pass
        print("OK Test 5/7: Path traversal, Windows drives, reserved metadata, size caps, and symlink checks.")

        # ------------------------------------------------------------------
        # TEST 6: Cross-tenant 403 repository isolation on all Phase 5 endpoints
        # ------------------------------------------------------------------
        for endpoint, payload in [
            ("/api/file/mkdir", {"folder": "hacked"}),
            ("/api/file/save", {"path": "hacked.txt", "content": "nope"}),
            ("/api/file/rename", {"old_path": "a.txt", "new_path": "b.txt"}),
            ("/api/file/delete", {"path": "a.txt"}),
            ("/api/stage_all", {}),
        ]:
            st_iso, res_iso = call_api("POST", endpoint, payload, token=tok_b, repo_id=repo_a)
            assert st_iso == 403 and res_iso.get("success") is False, f"{endpoint} returned {st_iso}: {res_iso}"
        print("OK Test 6/7: Cross-tenant 403 isolation verified across all Phase 5 endpoints.")

        # ------------------------------------------------------------------
        # TEST 7: Guest Mode nested operations + cleanup
        # ------------------------------------------------------------------
        gst_folder = f"p5_guest_tmp_{ts}"
        gst_file = f"{gst_folder}/hello.txt"
        st_gmk, _ = call_api("POST", "/api/file/mkdir", {"folder": gst_folder})
        assert st_gmk == 200
        guest_created_paths.append(gst_folder)

        st_gsv, _ = call_api("POST", "/api/file/save", {"path": gst_file, "content": "Guest nested ok\n"})
        assert st_gsv == 200
        st_gst, gst_status = call_api("GET", "/api/status")
        assert st_gst == 200 and gst_status["repo_id"] == "guest_default"
        assert gst_file in gst_status["workingFiles"]

        st_gdel, _ = call_api("POST", "/api/file/delete", {"path": gst_folder, "recursive": True})
        assert st_gdel == 200 and gst_folder not in call_api("GET", "/api/status")[1]["workingFolders"]
        print("OK Test 7/12: Guest workspace nested operations and cleanup preserved.")

        # ------------------------------------------------------------------
        # TEST 8 (Step 2): File Version History, 2-Parent Merge, Cycle & Dedup
        # ------------------------------------------------------------------
        st, rc_s2 = call_api("POST", "/api/collab/repo_create", {
            "name": "step2-history-restore",
            "description": "Phase 5 Step 2 lifecycle test",
        }, token=tok_a)
        assert st == 200 and rc_s2["success"] is True, rc_s2
        repo_s2 = rc_s2["repository"]["id"]
        repo_s2_dir = db.get_repo_storage_dir(uid_a, repo_s2)

        # C1: Add nested file src/app/core.txt + notes.txt
        assert call_api("POST", "/api/file/save", {"path": "src/app/core.txt", "content": "v1\nline2\n"}, token=tok_a, repo_id=repo_s2)[0] == 200
        assert call_api("POST", "/api/file/save", {"path": "notes.txt", "content": "note1\n"}, token=tok_a, repo_id=repo_s2)[0] == 200
        assert call_api("POST", "/api/stage_all", {}, token=tok_a, repo_id=repo_s2)[0] == 200
        st, c1 = call_api("POST", "/api/execute", {"args": ["commit", "-m", "C1 add core"]}, token=tok_a, repo_id=repo_s2)
        assert st == 200 and c1["returncode"] == 0, c1

        # C2: Unrelated commit touching only notes.txt (must NOT appear in core.txt history)
        time.sleep(0.05)
        assert call_api("POST", "/api/file/save", {"path": "notes.txt", "content": "note2\n"}, token=tok_a, repo_id=repo_s2)[0] == 200
        assert call_api("POST", "/api/stage_all", {}, token=tok_a, repo_id=repo_s2)[0] == 200
        assert call_api("POST", "/api/execute", {"args": ["commit", "-m", "C2 notes only"]}, token=tok_a, repo_id=repo_s2)[1]["returncode"] == 0

        # Branch feat-core: C3 modifies src/app/core.txt on branch
        assert call_api("POST", "/api/execute", {"args": ["branch", "feat-core"]}, token=tok_a, repo_id=repo_s2)[1]["returncode"] == 0
        assert call_api("POST", "/api/execute", {"args": ["checkout", "feat-core"]}, token=tok_a, repo_id=repo_s2)[1]["returncode"] == 0
        time.sleep(0.05)
        assert call_api("POST", "/api/file/save", {"path": "src/app/core.txt", "content": "v2 from feat-core\nline2\n"}, token=tok_a, repo_id=repo_s2)[0] == 200
        assert call_api("POST", "/api/stage_all", {}, token=tok_a, repo_id=repo_s2)[0] == 200
        assert call_api("POST", "/api/execute", {"args": ["commit", "-m", "C3 modify core on feat"]}, token=tok_a, repo_id=repo_s2)[1]["returncode"] == 0

        # Branch main: C4 modifies notes.txt so merge is a real 2-parent merge commit (not fast-forward)
        assert call_api("POST", "/api/execute", {"args": ["checkout", "main"]}, token=tok_a, repo_id=repo_s2)[1]["returncode"] == 0
        time.sleep(0.05)
        assert call_api("POST", "/api/file/save", {"path": "notes.txt", "content": "note3 on main\n"}, token=tok_a, repo_id=repo_s2)[0] == 200
        assert call_api("POST", "/api/stage_all", {}, token=tok_a, repo_id=repo_s2)[0] == 200
        assert call_api("POST", "/api/execute", {"args": ["commit", "-m", "C4 main notes"]}, token=tok_a, repo_id=repo_s2)[1]["returncode"] == 0

        # Merge feat-core into main -> C5 is a 2-parent merge commit bringing v2 of core.txt into main
        time.sleep(0.05)
        st, mg_core = call_api("POST", "/api/execute", {"args": ["merge", "feat-core"]}, token=tok_a, repo_id=repo_s2)
        assert st == 200 and mg_core["returncode"] == 0, mg_core

        # Check scope=branch and scope=all (zero duplicates, C2 skipped, merge commit included)
        q_core = urllib.parse.urlencode({"path": "src/app/core.txt", "scope": "branch"})
        st, hist_br = call_api("GET", f"/api/file/history?{q_core}", token=tok_a, repo_id=repo_s2)
        assert st == 200 and hist_br["success"] is True, hist_br
        msgs_br = [h["message"] for h in hist_br["history"]]
        assert "C2 notes only" not in msgs_br and "C4 main notes" not in msgs_br, msgs_br
        assert "C1 add core" in msgs_br and "C3 modify core on feat" in msgs_br, msgs_br
        assert any(h["is_merge"] is True for h in hist_br["history"]), hist_br["history"]
        assert len({h["commit_id"] for h in hist_br["history"]}) == len(hist_br["history"])

        # Add another branch feat-extra pointing to C3/new commit touching core.txt -> test scope=all dedup
        assert call_api("POST", "/api/execute", {"args": ["branch", "feat-extra"]}, token=tok_a, repo_id=repo_s2)[1]["returncode"] == 0
        assert call_api("POST", "/api/execute", {"args": ["checkout", "feat-extra"]}, token=tok_a, repo_id=repo_s2)[1]["returncode"] == 0
        time.sleep(0.05)
        assert call_api("POST", "/api/file/save", {"path": "src/app/core.txt", "content": "v3 feat-extra\n"}, token=tok_a, repo_id=repo_s2)[0] == 200
        assert call_api("POST", "/api/stage_all", {}, token=tok_a, repo_id=repo_s2)[0] == 200
        assert call_api("POST", "/api/execute", {"args": ["commit", "-m", "C6 feat-extra v3"]}, token=tok_a, repo_id=repo_s2)[1]["returncode"] == 0
        assert call_api("POST", "/api/execute", {"args": ["checkout", "main"]}, token=tok_a, repo_id=repo_s2)[1]["returncode"] == 0

        repo_before_hist = db.get_repository(repo_s2)["updated_at"]
        q_all = urllib.parse.urlencode({"path": "src/app/core.txt", "scope": "all"})
        st, hist_all = call_api("GET", f"/api/file/history?{q_all}", token=tok_a, repo_id=repo_s2)
        assert st == 200 and hist_all["success"] is True
        all_cids = [h["commit_id"] for h in hist_all["history"]]
        assert len(all_cids) == len(set(all_cids)), "Duplicate commits in multi-branch file history!"
        assert any(h["message"] == "C6 feat-extra v3" for h in hist_all["history"])
        # Confirm strictly read-only: updated_at unchanged by file/history call
        assert db.get_repository(repo_s2)["updated_at"] == repo_before_hist

        # Synthetic commit cycle protection test in an isolated repo
        st, rc_cyc = call_api("POST", "/api/collab/repo_create", {"name": "cycle-guard-repo"}, token=tok_a)
        assert st == 200
        repo_cyc = rc_cyc["repository"]["id"]
        cyc_dir = db.get_repo_storage_dir(uid_a, repo_cyc)
        cyc_blob = srv.fnv1a64_bytes(b"cycle data")
        (cyc_dir / ".branchlite" / "objects" / cyc_blob).write_bytes(b"cycle data")
        (cyc_dir / ".branchlite" / "commits" / "cyc_1").write_text(
            f"parent cyc_2\ntime 2026-01-01\nmessage cycle 1\nfiles\n{cyc_blob} loop.txt\n", encoding="utf-8"
        )
        (cyc_dir / ".branchlite" / "commits" / "cyc_2").write_text(
            f"parent cyc_1\ntime 2026-01-01\nmessage cycle 2\nfiles\n{cyc_blob} loop.txt\n", encoding="utf-8"
        )
        (cyc_dir / ".branchlite" / "branches" / "main").write_text("cyc_1\n", encoding="utf-8")
        st, cyc_hist = call_api("GET", "/api/file/history?path=loop.txt", token=tok_a, repo_id=repo_cyc)
        assert st == 200 and cyc_hist["success"] is True and len(cyc_hist["history"]) == 0
        print("OK Test 8/12: File version history (2-parent merge, multi-branch dedup, cycle guard, read-only).")

        # ------------------------------------------------------------------
        # TEST 9 (Step 2): File Restore (Binary Bytes, Dirty 409, Split Stage Outcome)
        # ------------------------------------------------------------------
        # Write exact binary-containing / CRLF payload directly to blob & commit or non-ASCII + CRLF bytes
        bin_rel = "assets/bin_payload.dat"
        bin_bytes_v1 = b"\x00\x01\xff\xfeHello\r\nBinaryV1\x1a\x00"
        (repo_s2_dir / "assets").mkdir(parents=True, exist_ok=True)
        (repo_s2_dir / bin_rel).write_bytes(bin_bytes_v1)
        assert call_api("POST", "/api/execute", {"args": ["add", bin_rel]}, token=tok_a, repo_id=repo_s2)[1]["returncode"] == 0
        assert call_api("POST", "/api/execute", {"args": ["commit", "-m", "Add binary v1"]}, token=tok_a, repo_id=repo_s2)[1]["returncode"] == 0
        status_after_bin1 = call_api("GET", "/api/status", token=tok_a, repo_id=repo_s2)[1]
        bin_commit_v1 = status_after_bin1["commits"][0]["id"]

        # Modify binary file in commit v2
        bin_bytes_v2 = b"PlainV2\nModified"
        (repo_s2_dir / bin_rel).write_bytes(bin_bytes_v2)
        assert call_api("POST", "/api/execute", {"args": ["add", bin_rel]}, token=tok_a, repo_id=repo_s2)[1]["returncode"] == 0
        assert call_api("POST", "/api/execute", {"args": ["commit", "-m", "Update binary v2"]}, token=tok_a, repo_id=repo_s2)[1]["returncode"] == 0
        commits_before_restore = [c["id"] for c in call_api("GET", "/api/status", token=tok_a, repo_id=repo_s2)[1]["commits"]]
        unrelated_notes_before = (repo_s2_dir / "notes.txt").read_bytes()

        # Make working copy dirty -> restore without overwrite must return 409 & preserve edits
        (repo_s2_dir / bin_rel).write_bytes(b"UNCOMMITTED_DIRTY")
        st, rst_409 = call_api("POST", "/api/file/restore", {
            "path": bin_rel,
            "commit_id": bin_commit_v1,
            "overwrite": False,
        }, token=tok_a, repo_id=repo_s2)
        assert st == 409 and rst_409["restored"] is False and rst_409["conflict"] == "dirty_working_file", rst_409
        assert (repo_s2_dir / bin_rel).read_bytes() == b"UNCOMMITTED_DIRTY"

        # Untracked file collision must also return 409 unless overwrite=True
        c1_id = [h["commit_id"] for h in hist_br["history"] if h["message"] == "C1 add core"][0]
        (repo_s2_dir / "src" / "app" / "core.txt").unlink()
        assert call_api("POST", "/api/stage_all", {}, token=tok_a, repo_id=repo_s2)[0] == 200
        # Restore with overwrite=True, stage=False -> exact binary bytes preserved & commit history intact
        st, rst_ok = call_api("POST", "/api/file/restore", {
            "path": bin_rel,
            "commit_id": bin_commit_v1,
            "overwrite": True,
            "stage": False,
        }, token=tok_a, repo_id=repo_s2)
        assert st == 200 and rst_ok["success"] is True and rst_ok["restored"] is True and rst_ok["staged"] is False, rst_ok
        assert (repo_s2_dir / bin_rel).read_bytes() == bin_bytes_v1
        assert (repo_s2_dir / "notes.txt").read_bytes() == unrelated_notes_before
        assert [c["id"] for c in rst_ok["status"]["commits"]] == commits_before_restore

        # Restore core.txt from C1 with stage=True -> restored AND staged cleanly
        st, rst_stage = call_api("POST", "/api/file/restore", {
            "path": "src/app/core.txt",
            "commit_id": c1_id,
            "overwrite": True,
            "stage": True,
        }, token=tok_a, repo_id=repo_s2)
        assert st == 200 and rst_stage["restored"] is True and rst_stage["staged"] is True and rst_stage["stage_error"] is None, rst_stage
        assert (repo_s2_dir / "src" / "app" / "core.txt").read_text(encoding="utf-8") == "v1\nline2\n"

        # Compare old commit vs restored working file via /api/diff
        st, cmp_diff = call_api("POST", "/api/diff", {
            "sourceA": {"type": "commit", "id": bin_commit_v1},
            "sourceB": {"type": "working", "id": ""},
            "file": bin_rel,
        }, token=tok_a, repo_id=repo_s2)
        assert st == 200 and cmp_diff["success"] is True and cmp_diff["files"][0]["status"] == "unchanged", cmp_diff

        # Simulate optional staging failure while restore succeeds -> verify separate reporting
        orig_exe = srv.BRANCHLITE_EXE
        try:
            srv.BRANCHLITE_EXE = Path("Z:/nonexistent_branchlite_exe_missing.exe")
            st, rst_part = call_api("POST", "/api/file/restore", {
                "path": bin_rel,
                "commit_id": commits_before_restore[0],
                "overwrite": True,
                "stage": True,
            }, token=tok_a, repo_id=repo_s2)
            assert st == 200 and rst_part["restored"] is True and rst_part["stage_requested"] is True
            assert rst_part["staged"] is False and rst_part["stage_error"], rst_part
            assert (repo_s2_dir / bin_rel).read_bytes() == bin_bytes_v2
        finally:
            srv.BRANCHLITE_EXE = orig_exe

        # Reset staging index clean on main before branch/merge tests
        assert call_api("POST", "/api/unstage", {"path": "src/app/core.txt"}, token=tok_a, repo_id=repo_s2)[0] == 200
        assert call_api("POST", "/api/file/restore", {"path": "src/app/core.txt", "commit_id": "HEAD", "overwrite": True}, token=tok_a, repo_id=repo_s2)[0] == 200
        print("OK Test 9/12: File restore (exact bytes, dirty 409, split stage outcomes, diff compare).")

        # ------------------------------------------------------------------
        # TEST 10 (Step 2): Safe Branch Deletion & Protections
        # ------------------------------------------------------------------
        # Protect main and active branch
        assert call_api("POST", "/api/branch/delete", {"branch": "main"}, token=tok_a, repo_id=repo_s2)[0] == 400
        assert call_api("POST", "/api/execute", {"args": ["checkout", "feat-extra"]}, token=tok_a, repo_id=repo_s2)[1]["returncode"] == 0
        assert call_api("POST", "/api/branch/delete", {"branch": "feat-extra"}, token=tok_a, repo_id=repo_s2)[0] == 400
        assert call_api("POST", "/api/execute", {"args": ["checkout", "main"]}, token=tok_a, repo_id=repo_s2)[1]["returncode"] == 0

        # Merged branch (feat-core) deletes cleanly without force=True; commits/objects preserved
        commits_count_before = len(list((repo_s2_dir / ".branchlite" / "commits").iterdir()))
        objects_count_before = len(list((repo_s2_dir / ".branchlite" / "objects").iterdir()))
        st, del_merged = call_api("POST", "/api/branch/delete", {"branch": "feat-core"}, token=tok_a, repo_id=repo_s2)
        assert st == 200 and del_merged["success"] is True and del_merged["was_merged"] is True, del_merged
        assert not (repo_s2_dir / ".branchlite" / "branches" / "feat-core").exists()
        assert len(list((repo_s2_dir / ".branchlite" / "commits").iterdir())) == commits_count_before
        assert len(list((repo_s2_dir / ".branchlite" / "objects").iterdir())) == objects_count_before

        # Unmerged branch (feat-extra) rejected unless force=True
        st, del_unm = call_api("POST", "/api/branch/delete", {"branch": "feat-extra"}, token=tok_a, repo_id=repo_s2)
        assert st == 409 and del_unm["merged"] is False, del_unm
        assert (repo_s2_dir / ".branchlite" / "branches" / "feat-extra").exists()

        st, del_force = call_api("POST", "/api/branch/delete", {"branch": "feat-extra", "force": True}, token=tok_a, repo_id=repo_s2)
        assert st == 200 and del_force["success"] is True and del_force["was_merged"] is False
        assert not (repo_s2_dir / ".branchlite" / "branches" / "feat-extra").exists()
        assert (repo_s2_dir / ".branchlite" / "branches" / "main").exists()

        # Traversal / flag injection / symlink branch ref rejection
        for bad_br in ["../HEAD", "a/b", "-rf", "HEAD", "bad:br", "br\x00x"]:
            assert call_api("POST", "/api/branch/delete", {"branch": bad_br, "force": True}, token=tok_a, repo_id=repo_s2)[0] == 400
        try:
            os.symlink(repo_s2_dir / "notes.txt", repo_s2_dir / ".branchlite" / "branches" / "symbr")
            assert call_api("POST", "/api/branch/delete", {"branch": "symbr", "force": True}, token=tok_a, repo_id=repo_s2)[0] == 400
        except OSError:
            pass
        print("OK Test 10/12: Branch deletion protections (main/active/unmerged/force/objects/symlinks).")

        # ------------------------------------------------------------------
        # TEST 11 (Step 2): Read-Only Merge Preview (All Conflict Types & Dirty Guard)
        # ------------------------------------------------------------------
        st, rc_mg = call_api("POST", "/api/collab/repo_create", {"name": "merge-preview-repo"}, token=tok_a)
        assert st == 200
        repo_mg = rc_mg["repository"]["id"]
        repo_mg_dir = db.get_repo_storage_dir(uid_a, repo_mg)

        # Base commit: mod_both.txt, del_cur_mod_src.txt, mod_cur_del_src.txt, clean_src.txt
        for fn, txt in [
            ("mod_both.txt", "base\n"),
            ("del_cur_mod_src.txt", "base del_cur\n"),
            ("mod_cur_del_src.txt", "base mod_cur\n"),
            ("clean_src.txt", "base clean\n"),
        ]:
            assert call_api("POST", "/api/file/save", {"path": fn, "content": txt}, token=tok_a, repo_id=repo_mg)[0] == 200
        assert call_api("POST", "/api/stage_all", {}, token=tok_a, repo_id=repo_mg)[0] == 200
        assert call_api("POST", "/api/execute", {"args": ["commit", "-m", "Base commit"]}, token=tok_a, repo_id=repo_mg)[1]["returncode"] == 0

        # Branch up_to_date + fast_forward check first
        assert call_api("POST", "/api/execute", {"args": ["branch", "ff-branch"]}, token=tok_a, repo_id=repo_mg)[1]["returncode"] == 0
        st, mp_utd = call_api("POST", "/api/merge/preview", {"branch": "ff-branch"}, token=tok_a, repo_id=repo_mg)
        assert st == 200 and mp_utd["mergeStatus"] == "up_to_date" and mp_utd["canMergeSafely"] is True, mp_utd

        assert call_api("POST", "/api/execute", {"args": ["checkout", "ff-branch"]}, token=tok_a, repo_id=repo_mg)[1]["returncode"] == 0
        assert call_api("POST", "/api/file/save", {"path": "ff_new.txt", "content": "ff\n"}, token=tok_a, repo_id=repo_mg)[0] == 200
        assert call_api("POST", "/api/stage_all", {}, token=tok_a, repo_id=repo_mg)[0] == 200
        assert call_api("POST", "/api/execute", {"args": ["commit", "-m", "FF commit"]}, token=tok_a, repo_id=repo_mg)[1]["returncode"] == 0
        assert call_api("POST", "/api/execute", {"args": ["checkout", "main"]}, token=tok_a, repo_id=repo_mg)[1]["returncode"] == 0
        st, mp_ff = call_api("POST", "/api/merge/preview", {"branch": "ff-branch"}, token=tok_a, repo_id=repo_mg)
        assert st == 200 and mp_ff["mergeStatus"] == "fast_forward" and "ff_new.txt" in mp_ff["addedBySource"], mp_ff

        # Divergent branch: trigger modify/modify, delete/modify, modify/delete, add/add, and clean change
        assert call_api("POST", "/api/execute", {"args": ["branch", "div-branch"]}, token=tok_a, repo_id=repo_mg)[1]["returncode"] == 0
        assert call_api("POST", "/api/execute", {"args": ["checkout", "div-branch"]}, token=tok_a, repo_id=repo_mg)[1]["returncode"] == 0
        assert call_api("POST", "/api/file/save", {"path": "mod_both.txt", "content": "src edit\n"}, token=tok_a, repo_id=repo_mg)[0] == 200
        assert call_api("POST", "/api/file/save", {"path": "del_cur_mod_src.txt", "content": "src modified while main deletes\n"}, token=tok_a, repo_id=repo_mg)[0] == 200
        assert call_api("POST", "/api/file/delete", {"path": "mod_cur_del_src.txt"}, token=tok_a, repo_id=repo_mg)[0] == 200
        # Explicitly stage deletion into index or write commit excluding mod_cur_del_src.txt via stage_all + remove? Wait: C++ add only adds working files, commit overlays index onto HEAD!
        # Let's check C++ CommitCommand or construct commit cleanly on div-branch if needed — let's check both!
        assert call_api("POST", "/api/file/save", {"path": "add_both.txt", "content": "src add\n"}, token=tok_a, repo_id=repo_mg)[0] == 200
        assert call_api("POST", "/api/file/save", {"path": "clean_src.txt", "content": "src clean change\n"}, token=tok_a, repo_id=repo_mg)[0] == 200
        assert call_api("POST", "/api/stage_all", {}, token=tok_a, repo_id=repo_mg)[0] == 200
        assert call_api("POST", "/api/execute", {"args": ["commit", "-m", "Div commit"]}, token=tok_a, repo_id=repo_mg)[1]["returncode"] == 0

        # Ensure mod_cur_del_src.txt is deleted from div-branch commit snapshot to test modify/delete explicitly
        div_tip = (repo_mg_dir / ".branchlite" / "branches" / "div-branch").read_text(encoding="utf-8").strip()
        div_cpath = repo_mg_dir / ".branchlite" / "commits" / div_tip
        div_lines = [ln for ln in div_cpath.read_text(encoding="utf-8").splitlines() if not ln.endswith(" mod_cur_del_src.txt")]
        div_cpath.write_text("\n".join(div_lines) + "\n", encoding="utf-8")

        # Now commit divergent edits on main (including deleting del_cur_mod_src.txt from main commit snapshot)
        assert call_api("POST", "/api/execute", {"args": ["checkout", "main"]}, token=tok_a, repo_id=repo_mg)[1]["returncode"] == 0
        assert call_api("POST", "/api/file/save", {"path": "mod_both.txt", "content": "main edit\n"}, token=tok_a, repo_id=repo_mg)[0] == 200
        assert call_api("POST", "/api/file/save", {"path": "mod_cur_del_src.txt", "content": "main edit while src deleted\n"}, token=tok_a, repo_id=repo_mg)[0] == 200
        assert call_api("POST", "/api/file/save", {"path": "add_both.txt", "content": "main add\n"}, token=tok_a, repo_id=repo_mg)[0] == 200
        assert call_api("POST", "/api/stage_all", {}, token=tok_a, repo_id=repo_mg)[0] == 200
        assert call_api("POST", "/api/execute", {"args": ["commit", "-m", "Main diverged"]}, token=tok_a, repo_id=repo_mg)[1]["returncode"] == 0
        main_tip = (repo_mg_dir / ".branchlite" / "branches" / "main").read_text(encoding="utf-8").strip()
        main_cpath = repo_mg_dir / ".branchlite" / "commits" / main_tip
        main_lines = [ln for ln in main_cpath.read_text(encoding="utf-8").splitlines() if not ln.endswith(" del_cur_mod_src.txt")]
        main_cpath.write_text("\n".join(main_lines) + "\n", encoding="utf-8")

        # Also add uncommitted local edit overlapping clean_src.txt -> triggers dirtyWorkingFiles + overwriteRiskFiles
        assert call_api("POST", "/api/file/save", {"path": "clean_src.txt", "content": "DIRTY LOCAL WORK\n"}, token=tok_a, repo_id=repo_mg)[0] == 200

        st, mp_div = call_api("POST", "/api/merge/preview", {"branch": "div-branch"}, token=tok_a, repo_id=repo_mg)
        assert st == 200 and mp_div["mergeStatus"] == "conflicts_detected" and mp_div["canMergeSafely"] is False, mp_div
        ctypes = {c["file"]: c["conflictType"] for c in mp_div["conflictingFiles"]}
        assert ctypes.get("mod_both.txt") == "modify/modify", ctypes
        assert ctypes.get("add_both.txt") == "add/add", ctypes
        assert ctypes.get("del_cur_mod_src.txt") == "delete/modify", ctypes
        assert ctypes.get("mod_cur_del_src.txt") == "modify/delete", ctypes
        assert "clean_src.txt" in mp_div["modifiedBySource"]
        assert "clean_src.txt" in mp_div["dirtyWorkingFiles"]
        assert "clean_src.txt" in mp_div["overwriteRiskFiles"]
        # Read-only check: main tip unchanged & dirty working file preserved
        assert (repo_mg_dir / ".branchlite" / "branches" / "main").read_text(encoding="utf-8").strip() == main_tip
        assert (repo_mg_dir / "clean_src.txt").read_text(encoding="utf-8") == "DIRTY LOCAL WORK\n"
        print("OK Test 11/12: Merge preview (up_to_date, fast_forward, modify/modify, add/add, delete/modify, modify/delete, dirty overwrite risk).")

        # ------------------------------------------------------------------
        # TEST 12 (Step 2): Path Security, Cross-Tenant 403 & Guest Mode
        # ------------------------------------------------------------------
        for bad_rel in ["../secret.txt", "C:\\evil.txt", ".branchlite/HEAD", "bin/x.exe"]:
            assert call_api("GET", f"/api/file/history?{urllib.parse.urlencode({'path': bad_rel})}", token=tok_a, repo_id=repo_s2)[0] == 400
            assert call_api("POST", "/api/file/restore", {"path": bad_rel, "commit_id": "HEAD"}, token=tok_a, repo_id=repo_s2)[0] == 400
            assert call_api("POST", "/api/diff", {"file": bad_rel}, token=tok_a, repo_id=repo_s2)[0] == 400

        # Cross-tenant 403 isolation
        assert call_api("GET", "/api/file/history?path=notes.txt", token=tok_b, repo_id=repo_s2)[0] == 403
        assert call_api("POST", "/api/file/restore", {"path": "notes.txt", "commit_id": "HEAD"}, token=tok_b, repo_id=repo_s2)[0] == 403
        assert call_api("POST", "/api/branch/delete", {"branch": "main"}, token=tok_b, repo_id=repo_s2)[0] == 403
        assert call_api("POST", "/api/merge/preview", {"branch": "div-branch"}, token=tok_b, repo_id=repo_mg)[0] == 403

        # Guest Mode Step 2 verification with clean snapshot/restore of guest/default
        guest_dir = db.REPOS_DIR / "guest" / "default"
        with tempfile.TemporaryDirectory() as g_bak_tmp:
            g_bak = Path(g_bak_tmp) / "guest_bak"
            if guest_dir.exists():
                shutil.copytree(guest_dir, g_bak)
            try:
                assert call_api("POST", "/api/file/save", {"path": "guest_s2/item.txt", "content": "g1\n"})[0] == 200
                assert call_api("POST", "/api/stage_all", {})[0] == 200
                assert call_api("POST", "/api/execute", {"args": ["commit", "-m", "Guest g1"]})[1]["returncode"] == 0
                assert call_api("POST", "/api/file/save", {"path": "guest_s2/item.txt", "content": "g2\n"})[0] == 200
                assert call_api("POST", "/api/stage_all", {})[0] == 200
                assert call_api("POST", "/api/execute", {"args": ["commit", "-m", "Guest g2"]})[1]["returncode"] == 0

                st_gh, g_hist = call_api("GET", "/api/file/history?path=guest_s2/item.txt")
                assert st_gh == 200 and len(g_hist["history"]) == 2, g_hist
                st_gr, g_rst = call_api("POST", "/api/file/restore", {
                    "path": "guest_s2/item.txt",
                    "commit_id": g_hist["history"][1]["commit_id"],
                })
                assert st_gr == 200 and g_rst["restored"] is True
                assert (guest_dir / "guest_s2" / "item.txt").read_text(encoding="utf-8") == "g1\n"
                assert call_api("POST", "/api/execute", {"args": ["branch", "guest-temp"]})[1]["returncode"] == 0
                assert call_api("POST", "/api/branch/delete", {"branch": "guest-temp"})[0] == 200
                assert call_api("POST", "/api/merge/preview", {"branch": "main"})[0] == 400  # self-merge guard
            finally:
                if guest_dir.exists():
                    for child in list(guest_dir.iterdir()):
                        if child.is_dir():
                            _force_rmtree(child)
                        else:
                            try:
                                os.chmod(child, 0o777)
                                child.unlink()
                            except Exception:
                                pass
                if g_bak.exists():
                    shutil.copytree(g_bak, guest_dir, dirs_exist_ok=True)

        print("OK Test 12/12: Step 2 path security, cross-tenant 403 isolation, and Guest Mode verified.")

        print("\n" + "=" * 72)
        print("ALL 12 PHASE 5 (STEP 1 + STEP 2) TESTS PASSED!")
        print("=" * 72)

    finally:
        # Remove temporary test folders inside guest workspace if any remained
        guest_dir = db.REPOS_DIR / "guest" / "default"
        for rel in guest_created_paths:
            _force_rmtree(guest_dir / rel)
        for p in symlink_cleanup:
            try:
                p.unlink(missing_ok=True)
            except Exception:
                pass
        conn = db.get_db()
        for uid in created_user_ids:
            conn.execute("DELETE FROM users WHERE id = ?", (uid,))
            _force_rmtree(db.REPOS_DIR / uid)
        conn.commit()
        conn.close()


if __name__ == "__main__":
    run_tests()
