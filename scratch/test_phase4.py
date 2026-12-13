import base64
import datetime
import io
import json
import os
import secrets
import shutil
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR / "gui"))
import collaborate_db as db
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


def run_tests():
    print("=" * 70)
    print("BranchLite Phase 4 Step 1: Auth Hardening & Dashboard API Tests")
    print("=" * 70)

    db.init_db()
    ts = int(time.time() * 1000)
    user_a = f"p4_alice_{ts % 100000}"
    user_b = f"p4_bob_{ts % 100000}"
    created_user_ids = []

    try:
        # Test 1: Registration validation & duplicate protection
        st, bad_u = call_api("POST", "/api/auth/register", {"username": "a b!", "display_name": "Bad", "password": "pass1234"})
        assert st == 400 and bad_u.get("success") is False
        st, bad_p = call_api("POST", "/api/auth/register", {"username": user_a, "display_name": "Alice", "password": "123"})
        assert st == 400 and bad_p.get("success") is False

        st, reg_a = call_api("POST", "/api/auth/register", {"username": user_a, "display_name": "Alice Phase4", "password": "InitialPass1!"})
        assert st == 200 and reg_a.get("success") is True
        tok_a = reg_a["token"]
        uid_a = reg_a["user"]["id"]
        created_user_ids.append(uid_a)

        st, dup_a = call_api("POST", "/api/auth/register", {"username": user_a, "display_name": "Dup", "password": "InitialPass1!"})
        assert st == 400 and "taken" in dup_a.get("error", "").lower()

        # Verify PBKDF2 hash & random salt in SQLite (no plaintext password stored)
        conn = db.get_db()
        urow = conn.execute("SELECT password_hash, salt FROM users WHERE id = ?", (uid_a,)).fetchone()
        conn.close()
        assert urow and len(urow["salt"]) == 32 and urow["password_hash"] != "InitialPass1!"
        assert db.verify_password("InitialPass1!", urow["salt"], urow["password_hash"]) is True
        print("✓ Test 1/8: Registration validation, PBKDF2 hashing, and uniqueness passed.")

        # Test 2: Login, /api/auth/me, wrong password rejection
        st, bad_log = call_api("POST", "/api/auth/login", {"username": user_a, "password": "WrongPassword"})
        assert st == 400 and bad_log.get("success") is False

        st, log_a = call_api("POST", "/api/auth/login", {"username": user_a, "password": "InitialPass1!"})
        assert st == 200 and log_a.get("success") is True and len(log_a["token"]) == 48
        tok_a2 = log_a["token"]

        st, me_ok = call_api("GET", "/api/auth/me", token=tok_a2)
        assert st == 200 and me_ok["authenticated"] is True and me_ok["user"]["id"] == uid_a
        print("✓ Test 2/8: Login validation and bearer token session lookup passed.")

        # Test 3: Expired-session cleanup preserves active sessions
        exp_tok = f"expired_{secrets.token_hex(16)}"
        past_iso = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=2)).isoformat()
        conn = db.get_db()
        conn.execute("INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)", (exp_tok, uid_a, past_iso, past_iso))
        conn.commit()
        conn.close()

        st, me_exp = call_api("GET", "/api/auth/me", token=exp_tok)
        assert st == 200 and me_exp["authenticated"] is False

        conn = db.get_db()
        still_there = conn.execute("SELECT 1 FROM sessions WHERE token = ?", (exp_tok,)).fetchone()
        active_still_there = conn.execute("SELECT 1 FROM sessions WHERE token = ?", (tok_a2,)).fetchone()
        conn.close()
        assert still_there is None, "Expired token should be removed on lookup"
        assert active_still_there is not None, "Active token must be preserved"
        print("✓ Test 3/8: Expired session rejection & cleanup while preserving active tokens passed.")

        # Test 4: Profile update & Password change (revokes other tokens, preserves current token)
        st, unauth_prof = call_api("POST", "/api/auth/profile", {"display_name": "Hacker"})
        assert st == 401

        st, bad_col = call_api("POST", "/api/auth/profile", {"display_name": "Alice Updated", "avatar_color": "not-a-color"}, token=tok_a2)
        assert st == 400

        st, upd_prof = call_api("POST", "/api/auth/profile", {"display_name": "Alice Updated", "avatar_color": "#5B3CC4"}, token=tok_a2)
        assert st == 200 and upd_prof["success"] is True
        assert upd_prof["user"]["display_name"] == "Alice Updated" and upd_prof["user"]["avatar_color"] == "#5B3CC4"

        st, wrong_pw = call_api("POST", "/api/auth/password", {"current_password": "BadCurrent!", "new_password": "NewStrongPass2!"}, token=tok_a2)
        assert st == 400

        st, chg_pw = call_api("POST", "/api/auth/password", {"current_password": "InitialPass1!", "new_password": "NewStrongPass2!"}, token=tok_a2)
        assert st == 200 and chg_pw["success"] is True

        # Old token tok_a should now be revoked; caller's tok_a2 should remain active
        st, me_old = call_api("GET", "/api/auth/me", token=tok_a)
        assert me_old["authenticated"] is False
        st, me_kept = call_api("GET", "/api/auth/me", token=tok_a2)
        assert me_kept["authenticated"] is True and me_kept["user"]["display_name"] == "Alice Updated"

        # Old password fails, new password works
        st, old_log = call_api("POST", "/api/auth/login", {"username": user_a, "password": "InitialPass1!"})
        assert st == 400
        st, new_log = call_api("POST", "/api/auth/login", {"username": user_a, "password": "NewStrongPass2!"})
        assert st == 200 and new_log["success"] is True
        print("✓ Test 4/8: Profile update & verified password change with session rotation passed.")

        # Test 5: Logout invalidation
        st, lo = call_api("POST", "/api/auth/logout", {}, token=new_log["token"])
        assert st == 200 and lo["success"] is True
        st, me_after_lo = call_api("GET", "/api/auth/me", token=new_log["token"])
        assert me_after_lo["authenticated"] is False
        print("✓ Test 5/8: Logout session invalidation passed.")

        # Test 6: Dashboard summary unauthenticated rejection & User A multi-repo data aggregation
        st, dash_unauth = call_api("GET", "/api/dashboard/summary")
        assert st == 401

        st, rc1 = call_api("POST", "/api/collab/repo_create", {"name": "alpha-engine", "description": "Core C++ repo"}, token=tok_a2)
        assert st == 200 and rc1["success"] is True
        repo_a1 = rc1["repository"]["id"]
        old_updated = rc1["repository"]["updated_at"]

        time.sleep(0.02)
        st, rc2 = call_api("POST", "/api/collab/repo_create", {"name": "beta-tools", "description": "Helper scripts"}, token=tok_a2)
        assert st == 200 and rc2["success"] is True
        repo_a2 = rc2["repository"]["id"]

        # Upload & commit in alpha-engine
        b64_src = base64.b64encode(b"// Alpha code\nint main() { return 0; }\n").decode("ascii")
        st, up = call_api("POST", "/api/upload", {"filename": "main.cpp", "content_b64": b64_src}, token=tok_a2, repo_id=repo_a1)
        assert st == 200 and up["success"] is True
        st, add_res = call_api("POST", "/api/execute", {"args": ["add", "main.cpp"]}, token=tok_a2, repo_id=repo_a1)
        assert add_res["returncode"] == 0
        st, com_res = call_api("POST", "/api/execute", {"args": ["commit", "-m", "Alice Alpha Commit"]}, token=tok_a2, repo_id=repo_a1)
        assert com_res["returncode"] == 0

        # Create branch in beta-tools
        st, br_res = call_api("POST", "/api/execute", {"args": ["branch", "feature-ui"]}, token=tok_a2, repo_id=repo_a2)
        assert br_res["returncode"] == 0

        # Verify repo updated_at timestamp refreshed
        refreshed_repo1 = db.get_repository(repo_a1)
        assert refreshed_repo1["updated_at"] > old_updated

        # Register User B and create secret repo & commit
        st, reg_b = call_api("POST", "/api/auth/register", {"username": user_b, "display_name": "Bob Private", "password": "BobPass1!"})
        assert st == 200 and reg_b["success"] is True
        tok_b = reg_b["token"]
        uid_b = reg_b["user"]["id"]
        created_user_ids.append(uid_b)

        st, rcb = call_api("POST", "/api/collab/repo_create", {"name": "bob-secret-repo", "description": "Private Bob repo"}, token=tok_b)
        assert st == 200 and rcb["success"] is True
        repo_b1 = rcb["repository"]["id"]
        st, _ = call_api("POST", "/api/upload", {"filename": "secret.txt", "content_b64": base64.b64encode(b"TOP SECRET BOB").decode("ascii")}, token=tok_b, repo_id=repo_b1)
        st, _ = call_api("POST", "/api/execute", {"args": ["add", "secret.txt"]}, token=tok_b, repo_id=repo_b1)
        st, _ = call_api("POST", "/api/execute", {"args": ["commit", "-m", "Bob Secret Commit"]}, token=tok_b, repo_id=repo_b1)

        # Fetch Alice dashboard summary & verify stats + strict isolation
        st, dash_a = call_api("GET", "/api/dashboard/summary", token=tok_a2)
        assert st == 200 and dash_a["success"] is True
        assert dash_a["user"]["id"] == uid_a and dash_a["user"]["display_name"] == "Alice Updated"
        assert dash_a["stats"]["total_repositories"] == 2
        assert dash_a["stats"]["total_commits"] == 1
        assert dash_a["stats"]["total_branches"] >= 3
        branch_names = {b["branch_name"] for b in dash_a["active_branches"]}
        assert "main" in branch_names and "feature-ui" in branch_names
        commit_msgs = [c["message"] for c in dash_a["recent_commits"]]
        assert "Alice Alpha Commit" in commit_msgs
        assert "Bob Secret Commit" not in commit_msgs
        repo_names = {r["name"] for r in dash_a["repositories"]}
        assert repo_names == {"alpha-engine", "beta-tools"}
        assert "bob-secret-repo" not in repo_names
        print("✓ Test 6/8: Dashboard summary aggregation & strict cross-user isolation passed.")

        # Test 7: Cross-user repository switch/info rejection
        st, sw_bad = call_api("POST", "/api/collab/repo_switch", {"repo_id": repo_b1}, token=tok_a2)
        assert st == 403 and sw_bad.get("success") is False
        st, dash_b = call_api("GET", "/api/dashboard/summary", token=tok_b)
        assert st == 200 and dash_b["stats"]["total_repositories"] == 1
        assert all(r["owner_id"] == uid_b for r in dash_b["repositories"])
        print("✓ Test 7/8: Cross-tenant dashboard & repository isolation passed.")

        # Test 8: Guest mode & /demo unaffected
        st, gst = call_api("GET", "/api/status")
        assert st == 200 and gst.get("repo_id") == "guest_default"
        st, dm = call_api("GET", "/api/demo/media_status")
        assert st == 200 and dm.get("success") is True
        print("✓ Test 8/8: Unauthenticated guest workspace and /demo routes preserved.")

        print("\n" + "=" * 70)
        print("ALL 8 PHASE 4 STEP 1 BACKEND TESTS PASSED!")
        print("=" * 70)
    finally:
        # Clean up test user records and isolated test repo directories
        conn = db.get_db()
        for uid in created_user_ids:
            conn.execute("DELETE FROM users WHERE id = ?", (uid,))
            rdir = db.REPOS_DIR / uid
            if rdir.exists():
                for p in list(rdir.rglob("*")):
                    try:
                        os.chmod(p, 0o777)
                    except Exception:
                        pass
                shutil.rmtree(rdir, ignore_errors=True)
        conn.commit()
        conn.close()


if __name__ == "__main__":
    run_tests()
