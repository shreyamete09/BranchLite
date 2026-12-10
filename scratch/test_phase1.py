import io
import json
import os
import sys
import time
import base64
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR / "gui"))
import collaborate_db as db
import server
from server import BranchLiteHandler

class SimulatedRequest:
    def __init__(self, method, path, headers=None, body=None):
        self.method = method
        self.path = path
        self.headers = headers or {}
        if body is not None:
            if isinstance(body, (dict, list)):
                raw_body = json.dumps(body).encode('utf-8')
            elif isinstance(body, str):
                raw_body = body.encode('utf-8')
            else:
                raw_body = body
            self.headers['Content-Length'] = str(len(raw_body))
            self.rfile = io.BytesIO(raw_body)
        else:
            self.headers['Content-Length'] = '0'
            self.rfile = io.BytesIO(b'')
        self.wfile = io.BytesIO()
        self.status_code = 200
        self.response_headers = {}

    def send_response(self, code, message=None):
        self.status_code = code

    def send_header(self, key, value):
        self.response_headers[key] = value

    def end_headers(self):
        pass

    def send_error(self, code, message=None, explain=None):
        self.status_code = code
        err_body = json.dumps({"error": message or f"HTTP {code}"}).encode('utf-8')
        self.wfile.write(err_body)

    def get_response_json(self):
        val = self.wfile.getvalue()
        if not val:
            return {}
        try:
            return json.loads(val.decode('utf-8'))
        except Exception:
            return {"raw": val.decode('utf-8', errors='replace')}

def call_api(method, path, data=None, token=None, repo_id=None):
    headers = {'Content-Type': 'application/json'}
    if token:
        headers['Authorization'] = f'Bearer {token}'
    if repo_id:
        headers['X-Repo-Id'] = repo_id

    req = SimulatedRequest(method, path, headers, data)
    handler = BranchLiteHandler.__new__(BranchLiteHandler)
    handler.rfile = req.rfile
    handler.wfile = req.wfile
    handler.headers = req.headers
    handler.path = path
    handler.command = method
    handler.send_response = req.send_response
    handler.send_header = req.send_header
    handler.end_headers = req.end_headers
    handler.send_error = req.send_error

    if method == "GET":
        handler.do_GET()
    elif method == "POST":
        handler.do_POST()
    else:
        raise ValueError(f"Unsupported method {method}")

    return req.status_code, req.get_response_json()

def run_tests():
    print("=" * 70)
    print("BranchLite Phase 1: Multi-Tenant Repository Isolation Verification")
    print("=" * 70)

    db.init_db()

    # ─── TEST 1: User A creates Repository A ────────────────────────
    print("\n--- TEST 1: User A creates Repository A ---")
    st, reg_a = call_api("POST", "/api/auth/register", {
        "username": f"alice_{int(time.time())}",
        "display_name": "Alice Developer",
        "password": "Password123!"
    })
    assert st == 200 and reg_a.get("success"), f"Alice reg failed: {reg_a}"
    token_a = reg_a["token"]
    user_a = reg_a["user"]
    print(f"✓ Registered Alice ({user_a['id']})")

    st, repo_a_resp = call_api("POST", "/api/collab/repo_create", {
        "name": "alice-core",
        "description": "Alice core VCS repository"
    }, token=token_a)
    assert st == 200 and repo_a_resp.get("success"), f"Repo A creation failed: {repo_a_resp}"
    repo_a = repo_a_resp["repository"]
    repo_a_dir = BASE_DIR / "collab_data" / "repos" / user_a["id"] / repo_a["id"]
    assert repo_a_dir.exists(), f"Repo dir {repo_a_dir} does not exist"
    assert (repo_a_dir / ".branchlite").exists(), "Repo A missing .branchlite"
    assert (repo_a_dir / "README.md").exists(), "Repo A missing README.md"
    print(f"✓ TEST 1 PASSED: Repository A created at {repo_a['storage_path']}")

    # ─── TEST 2: User B creates Repository B ────────────────────────
    print("\n--- TEST 2: User B creates Repository B ---")
    st, reg_b = call_api("POST", "/api/auth/register", {
        "username": f"bob_{int(time.time())}",
        "display_name": "Bob Analyst",
        "password": "Password123!"
    })
    assert st == 200 and reg_b.get("success"), f"Bob reg failed: {reg_b}"
    token_b = reg_b["token"]
    user_b = reg_b["user"]
    print(f"✓ Registered Bob ({user_b['id']})")

    st, repo_b_resp = call_api("POST", "/api/collab/repo_create", {
        "name": "bob-analytics",
        "description": "Bob analytics workspace"
    }, token=token_b)
    assert st == 200 and repo_b_resp.get("success"), f"Repo B creation failed: {repo_b_resp}"
    repo_b = repo_b_resp["repository"]
    repo_b_dir = BASE_DIR / "collab_data" / "repos" / user_b["id"] / repo_b["id"]
    assert repo_b_dir.exists(), f"Repo dir {repo_b_dir} does not exist"
    assert repo_b_dir != repo_a_dir, "Repo directories must be completely separate!"
    print(f"✓ TEST 2 PASSED: Repository B created at {repo_b['storage_path']}")

    # ─── TEST 3: User A commits a file in Repository A ───────────────
    print("\n--- TEST 3: User A commits a file in Repository A ---")
    file_content = "int main() { return 42; }\n"
    b64_content = base64.b64encode(file_content.encode("utf-8")).decode("utf-8")

    st, up_resp = call_api("POST", "/api/upload", {
        "filename": "alice_code.cpp",
        "content_b64": b64_content,
        "repo_id": repo_a["id"]
    }, token=token_a)
    assert st == 200 and up_resp.get("success"), f"Upload failed: {up_resp}"
    assert (repo_a_dir / "alice_code.cpp").exists(), "alice_code.cpp not found on disk in Repo A"

    # Stage file using C++ engine via execute
    st, add_resp = call_api("POST", "/api/execute", {
        "args": ["add", "alice_code.cpp"],
        "repo_id": repo_a["id"]
    }, token=token_a)
    assert st == 200 and add_resp["returncode"] == 0, f"Add failed: {add_resp}"

    # Commit file using C++ engine via execute
    st, cmt_resp = call_api("POST", "/api/execute", {
        "args": ["commit", "-m", "Alice initial commit"],
        "repo_id": repo_a["id"]
    }, token=token_a)
    assert st == 200 and cmt_resp["returncode"] == 0, f"Commit failed: {cmt_resp}"
    assert len(cmt_resp["status"]["commits"]) >= 1, "No commits returned in status"
    commit_id = cmt_resp['status']['commits'][0]['id']
    print(f"✓ TEST 3 PASSED: Committed alice_code.cpp in Repo A via C++ engine. Commit: {commit_id[:7]}")

    # ─── TEST 4: User B must not see or modify User A's files ────────
    print("\n--- TEST 4: User B isolation verification ---")
    st, b_status = call_api("GET", f"/api/status?repo_id={repo_b['id']}", token=token_b)
    assert st == 200, f"Bob status failed: {b_status}"
    b_working_files = b_status.get("workingFiles", [])
    assert "alice_code.cpp" not in b_working_files, f"Isolation failure! Bob sees Alice's file: {b_working_files}"
    assert len(b_status.get("commits", [])) == 0, "Bob repository must have 0 commits!"
    assert not (repo_b_dir / "alice_code.cpp").exists(), "alice_code.cpp leaked to Bob's folder!"
    assert not (BASE_DIR / "alice_code.cpp").exists(), "alice_code.cpp leaked to project root!"
    print("✓ TEST 4 PASSED: User B has zero access/visibility to User A's repository or files.")

    # ─── TEST 5: User A switches between two of their own repositories ─
    print("\n--- TEST 5: User A switches between repositories ---")
    st, repo_a2_resp = call_api("POST", "/api/collab/repo_create", {
        "name": "alice-docs",
        "description": "Documentation repository"
    }, token=token_a)
    assert st == 200 and repo_a2_resp.get("success")
    repo_a2 = repo_a2_resp["repository"]

    # Switch to repo_a
    st, sw_a = call_api("POST", "/api/collab/repo_switch", {"repo_id": repo_a["id"]}, token=token_a)
    assert st == 200 and sw_a["repository"]["id"] == repo_a["id"]
    assert "alice_code.cpp" in sw_a["status"]["workingFiles"]

    # Switch to repo_a2
    st, sw_a2 = call_api("POST", "/api/collab/repo_switch", {"repo_id": repo_a2["id"]}, token=token_a)
    assert st == 200 and sw_a2["repository"]["id"] == repo_a2["id"]
    assert "alice_code.cpp" not in sw_a2["status"]["workingFiles"]
    print("✓ TEST 5 PASSED: User A seamlessly switches between multiple repositories with clean context isolation.")

    # ─── TEST 6: All existing C++ operations in selected repository ──
    print("\n--- TEST 6: Verify all C++ operations in Repository A ---")
    # 1. branch
    st, res = call_api("POST", "/api/execute", {"args": ["branch", "feature-test"], "repo_id": repo_a["id"]}, token=token_a)
    assert st == 200 and res["returncode"] == 0, f"Branch failed: {res}"

    # 2. checkout
    st, res = call_api("POST", "/api/execute", {"args": ["checkout", "feature-test"], "repo_id": repo_a["id"]}, token=token_a)
    assert st == 200 and res["returncode"] == 0, f"Checkout failed: {res}"
    assert res["status"]["currentBranch"] == "feature-test"

    # 3. upload new file on branch
    b64_feat = base64.b64encode(b"feature work\n").decode("utf-8")
    st, res = call_api("POST", "/api/upload", {"filename": "feature.txt", "content_b64": b64_feat, "repo_id": repo_a["id"]}, token=token_a)
    assert st == 200 and res["success"]

    # 4. add
    st, res = call_api("POST", "/api/execute", {"args": ["add", "feature.txt"], "repo_id": repo_a["id"]}, token=token_a)
    assert st == 200 and res["returncode"] == 0

    # 5. commit
    st, res = call_api("POST", "/api/execute", {"args": ["commit", "-m", "Feature commit"], "repo_id": repo_a["id"]}, token=token_a)
    assert st == 200 and res["returncode"] == 0

    # 6. checkout main
    st, res = call_api("POST", "/api/execute", {"args": ["checkout", "main"], "repo_id": repo_a["id"]}, token=token_a)
    assert st == 200 and res["returncode"] == 0

    # 7. merge
    st, res = call_api("POST", "/api/execute", {"args": ["merge", "feature-test"], "repo_id": repo_a["id"]}, token=token_a)
    assert st == 200 and res["returncode"] == 0, f"Merge failed: {res}"

    # 8. log
    st, res = call_api("POST", "/api/execute", {"args": ["log"], "repo_id": repo_a["id"]}, token=token_a)
    assert st == 200 and res["returncode"] == 0

    # 9. reset
    st, res = call_api("POST", "/api/execute", {"args": ["reset"], "repo_id": repo_a["id"]}, token=token_a)
    assert st == 200 and res["returncode"] == 0
    print("✓ TEST 6 PASSED: All 8 core C++ operations executed successfully in isolated repository.")

    # ─── TEST 7: Unauthenticated visitor cannot access private repos ──
    print("\n--- TEST 7: Unauthenticated access rejection ---")
    st, res = call_api("GET", f"/api/status?repo_id={repo_a['id']}")
    assert st in (401, 403), f"Expected 401/403 for unauthenticated status access, got {st}: {res}"

    st, res = call_api("POST", "/api/execute", {"args": ["log"], "repo_id": repo_a["id"]})
    assert st in (401, 403), f"Expected 401/403 for unauthenticated execute access, got {st}: {res}"
    print("✓ TEST 7 PASSED: Unauthenticated visitors are rejected when attempting to access private repositories.")

    # ─── TEST 8: Unauthorized user cannot guess another user's repo_id ─
    print("\n--- TEST 8: Unauthorized cross-tenant attack rejection ---")
    st, res = call_api("GET", f"/api/status?repo_id={repo_a['id']}", token=token_b)
    assert st == 403, f"Expected 403 Forbidden for cross-user status, got {st}: {res}"

    st, res = call_api("POST", "/api/execute", {"args": ["log"], "repo_id": repo_a['id']}, token=token_b)
    assert st == 403, f"Expected 403 Forbidden for cross-user execute, got {st}: {res}"
    print("✓ TEST 8 PASSED: User B cannot access or execute commands in User A's repository.")

    # ─── TEST 9: Original local launch script / guest still works ──────
    print("\n--- TEST 9: Local launch script / guest backward compatibility ---")
    st, res = call_api("GET", "/api/status")
    assert st == 200, f"Guest status failed: {st}: {res}"
    assert res.get("initialized") is True
    assert res.get("repo_id") == "guest_default"
    guest_path = BASE_DIR / "collab_data" / "repos" / "guest" / "default"
    assert guest_path.exists(), "Guest path does not exist"
    assert (guest_path / ".branchlite").exists(), "Guest .branchlite does not exist"
    print("✓ TEST 9 PASSED: Local guest fallback initializes isolated guest sandbox and works without error.")

    # ─── EXTRA: Path Traversal Security Test ─────────────────────────
    print("\n--- Extra: Path Traversal Protection Check ---")
    st, res = call_api("GET", "/api/status?repo_id=../../secret", token=token_a)
    assert st in (400, 403, 404), f"Path traversal should be rejected, got {st}"
    print("✓ Path traversal protection verified.")

    print("\n" + "=" * 70)
    print("🎉 ALL 9 VERIFICATION TESTS PASSED SUCCESSFULLY!")
    print("=" * 70)
    return True

if __name__ == "__main__":
    success = run_tests()
    sys.exit(0 if success else 1)
