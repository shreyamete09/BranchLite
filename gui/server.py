from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
import subprocess
import json
import os
import sys
import shutil
import base64
import urllib.parse
import threading
from pathlib import Path

# Add gui directory to path so collaborate_db can be imported directly
sys.path.insert(0, str(Path(__file__).resolve().parent))
import collaborate_db as db
import demo_manager

PORT = int(os.environ.get("BRANCHLITE_PORT", 5000))
REPO_DIR = Path(__file__).resolve().parent.parent
BRANCHLITE_EXE = db.get_branchlite_exe()

# Ensure database is initialized & clean up expired demo sessions on boot
db.init_db()
demo_manager.cleanup_expired_sessions()

# Per-repository concurrency lock table
REPO_LOCKS = {}
REPO_LOCKS_GUARD = threading.Lock()

def get_repo_lock(repo_dir: Path) -> threading.Lock:
    key = str(repo_dir.resolve())
    with REPO_LOCKS_GUARD:
        if key not in REPO_LOCKS:
            REPO_LOCKS[key] = threading.Lock()
        return REPO_LOCKS[key]

# Allowed subcommands for BranchLite C++ engine execution
ALLOWED_COMMANDS = {"init", "add", "commit", "log", "branch", "checkout", "merge", "reset", "--help", "-h"}

class BranchLiteHandler(SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type, Authorization, X-Collab-Token, X-Repo-Id, X-Demo-Session')
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(200)
        self.end_headers()

    def send_json(self, data, status=200):
        out_bytes = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out_bytes)))
        self.end_headers()
        self.wfile.write(out_bytes)

    def read_json_body(self):
        content_length = int(self.headers.get('Content-Length', 0))
        if content_length <= 0:
            return {}
        body = self.rfile.read(content_length).decode('utf-8')
        try:
            return json.loads(body)
        except Exception:
            return {}

    def get_auth_user(self):
        token = None
        auth_header = self.headers.get('Authorization', '')
        if auth_header.startswith('Bearer '):
            token = auth_header[7:].strip()
        if not token:
            token = self.headers.get('X-Collab-Token', '').strip()
        if not token:
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if 'token' in qs:
                token = qs['token'][0].strip()
        if not token:
            return None
        return db.get_user_from_token(token)

    def get_demo_session_id(self, payload=None, qs=None) -> str:
        sid = ""
        if qs and "session_id" in qs:
            sid = qs["session_id"][0].strip()
        if not sid:
            sid = self.headers.get("X-Demo-Session", "").strip()
        if not sid and payload and isinstance(payload, dict):
            sid = str(payload.get("session_id", "")).strip()
        return sid

    def resolve_target_repo(self, payload=None, qs=None):
        """
        Determines the repository directory and metadata.
        Returns: (repo_dir: Path, repo_info: dict, user: dict or None)
        Raises: PermissionError, FileNotFoundError, ValueError
        """
        user = self.get_auth_user()

        # 1. Look for repo_id from query string, header, or payload
        repo_id = ""
        if qs and "repo_id" in qs:
            repo_id = qs["repo_id"][0].strip()
        if not repo_id:
            repo_id = self.headers.get("X-Repo-Id", "").strip()
        if not repo_id and payload and isinstance(payload, dict):
            repo_id = str(payload.get("repo_id", "")).strip()

        # Case 1: Specific repo_id was requested
        if repo_id:
            if not user:
                raise PermissionError("Authentication required to access private repositories.")
            
            repo = db.verify_repository_access(user["id"], repo_id)
            repo_dir = db.get_repo_storage_dir(repo["owner_id"], repo["id"])
            return repo_dir, repo, user

        # Case 2: Authenticated user but no repo_id provided
        if user:
            repos = db.get_user_repositories(user["id"])
            if repos:
                repo = repos[0]
                repo_dir = db.get_repo_storage_dir(repo["owner_id"], repo["id"])
                return repo_dir, repo, user
            else:
                # Auto-create primary repository for this user
                repo = db.create_repository(user["id"], "main-repo", "My primary repository")
                repo_dir = db.get_repo_storage_dir(repo["owner_id"], repo["id"])
                return repo_dir, repo, user

        # Case 3: Unauthenticated user / guest / local launch script
        # Isolate guest in dedicated guest folder rather than polluting project root
        guest_dir = (db.REPOS_DIR / "guest" / "default").resolve()
        guest_dir.mkdir(parents=True, exist_ok=True)
        vcs_dir = guest_dir / ".branchlite"
        if not vcs_dir.exists():
            exe = db.get_branchlite_exe()
            if exe.exists():
                try:
                    subprocess.run([str(exe), "init"], cwd=str(guest_dir), timeout=10, capture_output=True)
                except Exception:
                    pass
            if not vcs_dir.exists():
                (vcs_dir / "branches").mkdir(parents=True, exist_ok=True)
                (vcs_dir / "commits").mkdir(parents=True, exist_ok=True)
                (vcs_dir / "objects").mkdir(parents=True, exist_ok=True)
                (vcs_dir / "HEAD").write_text("main\n", encoding="utf-8")
                (vcs_dir / "branches" / "main").write_text("", encoding="utf-8")
                (vcs_dir / "index").write_text("", encoding="utf-8")
        readme = guest_dir / "README.md"
        if not readme.exists():
            readme.write_text("# Guest Workspace\n\nWelcome to BranchLite guest workspace.\n", encoding="utf-8")

        guest_repo = {
            "id": "guest_default",
            "owner_id": "guest",
            "name": "guest-workspace",
            "description": "Local guest workspace",
            "storage_path": "repos/guest/default"
        }
        return guest_dir, guest_repo, None

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        # ─── STATIC & STATUS ROUTES ──────────────────────────────────
        if path == "/":
            landing_path = REPO_DIR / "gui" / "landing.html"
            if not landing_path.exists():
                landing_path = REPO_DIR / "gui" / "index.html"
            if not landing_path.exists():
                self.send_error(404, "landing.html not found")
                return
            content = landing_path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return

        elif path == "/demo":
            demo_path = REPO_DIR / "gui" / "demo.html"
            if not demo_path.exists():
                self.send_error(404, "demo.html not found")
                return
            content = demo_path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return

        elif path in ("/workspace", "/studio", "/app", "/index.html", "/login", "/signup", "/register"):
            html_path = REPO_DIR / "gui" / "index.html"
            if not html_path.exists():
                self.send_error(404, "index.html not found")
                return
            content = html_path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return

        elif path == "/api/status":
            try:
                repo_dir, repo_info, user = self.resolve_target_repo(qs=qs)
                status_data = self.get_repo_status(repo_dir, repo_info)
                self.send_json(status_data)
            except PermissionError as pe:
                self.send_json({"error": str(pe)}, 403)
            except FileNotFoundError as fe:
                self.send_json({"error": str(fe)}, 404)
            except Exception as e:
                self.send_json({"error": str(e)}, 400)
            return

        elif path == "/api/collab/repo_info":
            user = self.get_auth_user()
            if not user:
                self.send_json({"error": "Unauthorized"}, 401)
                return
            repo_id = qs.get("repo_id", [""])[0]
            if not repo_id:
                self.send_json({"error": "Missing repo_id parameter"}, 400)
                return
            try:
                repo = db.verify_repository_access(user["id"], repo_id)
                repo_dir = db.get_repo_storage_dir(repo["owner_id"], repo["id"])
                status_data = self.get_repo_status(repo_dir, repo)
                self.send_json({"success": True, "repository": repo, "status": status_data})
            except PermissionError as pe:
                self.send_json({"error": str(pe)}, 403)
            except FileNotFoundError as fe:
                self.send_json({"error": str(fe)}, 404)
            except Exception as e:
                self.send_json({"error": str(e)}, 400)
            return

        # ─── COLLABORATE GET ROUTES ────────────────────────────────────
        elif path == "/api/auth/me":
            user = self.get_auth_user()
            if not user:
                self.send_json({"authenticated": False, "user": None})
            else:
                self.send_json({"authenticated": True, "user": user})
            return

        elif path == "/api/friends/search":
            user = self.get_auth_user()
            if not user:
                self.send_json({"error": "Unauthorized"}, 401)
                return
            q = qs.get("q", [""])[0]
            results = db.search_users(q, user["id"])
            self.send_json({"success": True, "users": results})
            return

        elif path == "/api/friends/list":
            user = self.get_auth_user()
            if not user:
                self.send_json({"error": "Unauthorized"}, 401)
                return
            friends = db.get_friends(user["id"])
            self.send_json({"success": True, "friends": friends})
            return

        elif path == "/api/friends/requests":
            user = self.get_auth_user()
            if not user:
                self.send_json({"error": "Unauthorized"}, 401)
                return
            reqs = db.get_friend_requests(user["id"])
            self.send_json({"success": True, "requests": reqs})
            return

        elif path == "/api/collab/my_files":
            user = self.get_auth_user()
            if not user:
                self.send_json({"error": "Unauthorized"}, 401)
                return
            files = db.get_my_files(user["id"])
            self.send_json({"success": True, "files": files})
            return

        elif path == "/api/collab/shared_with_me":
            user = self.get_auth_user()
            if not user:
                self.send_json({"error": "Unauthorized"}, 401)
                return
            files = db.get_shared_with_me(user["id"])
            self.send_json({"success": True, "files": files})
            return

        elif path == "/api/collab/shared_by_me":
            user = self.get_auth_user()
            if not user:
                self.send_json({"error": "Unauthorized"}, 401)
                return
            shares = db.get_shared_by_me(user["id"])
            self.send_json({"success": True, "shares": shares})
            return

        elif path == "/api/collab/file_detail":
            user = self.get_auth_user()
            if not user:
                self.send_json({"error": "Unauthorized"}, 401)
                return
            file_id = qs.get("file_id", [""])[0]
            if not file_id:
                self.send_json({"error": "Missing file_id"}, 400)
                return
            try:
                details = db.get_file_details(user["id"], file_id)
                self.send_json({"success": True, "file": details})
            except PermissionError as pe:
                self.send_json({"error": str(pe)}, 403)
            except Exception as e:
                self.send_json({"error": str(e)}, 400)
            return

        elif path == "/api/collab/shares":
            user = self.get_auth_user()
            if not user:
                self.send_json({"error": "Unauthorized"}, 401)
                return
            file_id = qs.get("file_id", [""])[0]
            if not file_id:
                self.send_json({"error": "Missing file_id"}, 400)
                return
            shares = db.get_file_shares(user["id"], file_id)
            self.send_json({"success": True, "shares": shares})
            return

        elif path == "/api/collab/history":
            user = self.get_auth_user()
            if not user:
                self.send_json({"error": "Unauthorized"}, 401)
                return
            file_id = qs.get("file_id", [""])[0]
            if not file_id:
                self.send_json({"error": "Missing file_id"}, 400)
                return
            try:
                commits = db.get_file_commits(user["id"], file_id)
                self.send_json({"success": True, "commits": commits})
            except PermissionError as pe:
                self.send_json({"error": str(pe)}, 403)
            except Exception as e:
                self.send_json({"error": str(e)}, 400)
            return

        elif path == "/api/collab/repos":
            user = self.get_auth_user()
            if not user:
                self.send_json({"error": "Unauthorized"}, 401)
                return
            repos = db.get_user_repositories(user["id"])
            self.send_json({"success": True, "repositories": repos})
            return

        elif path == "/api/collab/contributors":
            user = self.get_auth_user()
            if not user:
                self.send_json({"error": "Unauthorized"}, 401)
                return
            contributors = db.get_contributors_summary(user["id"])
            self.send_json({"success": True, "contributors": contributors})
            return

        elif path == "/api/notifications/list":
            user = self.get_auth_user()
            if not user:
                self.send_json({"error": "Unauthorized"}, 401)
                return
            notifs = db.get_user_notifications(user["id"])
            unread_count = sum(1 for n in notifs if not n["is_read"])
            self.send_json({"success": True, "notifications": notifs, "unread_count": unread_count})
            return

        # ─── DEMO GET ROUTES (NO LOGIN REQUIRED, ISOLATED SESSIONS) ───
        elif path == "/api/demo/session":
            sid = self.get_demo_session_id(qs=qs)
            try:
                status = demo_manager.get_demo_status(sid)
                self.send_json({"success": True, "session_id": sid, "status": status})
            except FileNotFoundError as fe:
                self.send_json({"success": False, "error": str(fe)}, 404)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/demo/files":
            sid = self.get_demo_session_id(qs=qs)
            try:
                res = demo_manager.list_demo_files(sid)
                self.send_json(res)
            except FileNotFoundError as fe:
                self.send_json({"success": False, "error": str(fe)}, 404)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/demo/file":
            sid = self.get_demo_session_id(qs=qs)
            filename = qs.get("file", [""])[0]
            source_type = qs.get("source_type", ["working"])[0]
            source_id = qs.get("source_id", [""])[0]
            try:
                res = demo_manager.read_demo_file(sid, filename, source_type, source_id)
                self.send_json(res)
            except FileNotFoundError as fe:
                self.send_json({"success": False, "error": str(fe)}, 404)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/demo/log":
            sid = self.get_demo_session_id(qs=qs)
            try:
                res = demo_manager.run_demo_cpp_command(sid, "log", [])
                self.send_json(res)
            except FileNotFoundError as fe:
                self.send_json({"success": False, "error": str(fe)}, 404)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/demo/diff":
            sid = self.get_demo_session_id(qs=qs)
            a_type = qs.get("a_type", ["commit"])[0]
            a_id = qs.get("a_id", ["HEAD"])[0]
            b_type = qs.get("b_type", ["working"])[0]
            b_id = qs.get("b_id", [""])[0]
            target_file = qs.get("file", [""])[0] or None
            try:
                res = demo_manager.compute_demo_diff(
                    sid,
                    {"type": a_type, "id": a_id},
                    {"type": b_type, "id": b_id},
                    target_file=target_file,
                )
                self.send_json(res)
            except FileNotFoundError as fe:
                self.send_json({"success": False, "error": str(fe)}, 404)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        super().do_GET()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/wipe_all":
            payload = self.read_json_body()
            try:
                repo_dir, repo_info, _ = self.resolve_target_repo(payload=payload)
            except PermissionError as pe:
                self.send_json({"error": str(pe)}, 403)
                return
            except Exception as e:
                self.send_json({"error": str(e)}, 400)
                return

            with get_repo_lock(repo_dir):
                # Deletes .branchlite and working files in this specific repository only
                vcs_dir = repo_dir / ".branchlite"
                if vcs_dir.exists():
                    shutil.rmtree(vcs_dir, ignore_errors=True)

                # Clean working files in repo_dir (keep README.md if present)
                for f in repo_dir.iterdir():
                    if f.is_file() and f.name != "README.md":
                        try:
                            f.unlink()
                        except Exception:
                            pass

                # Reinitialize empty repository structure
                (vcs_dir / "branches").mkdir(parents=True, exist_ok=True)
                (vcs_dir / "commits").mkdir(parents=True, exist_ok=True)
                (vcs_dir / "objects").mkdir(parents=True, exist_ok=True)
                (vcs_dir / "HEAD").write_text("main\n", encoding="utf-8")
                (vcs_dir / "branches" / "main").write_text("", encoding="utf-8")
                (vcs_dir / "index").write_text("", encoding="utf-8")

            response = {
                "success": True,
                "message": f"Repository '{repo_info.get('name', 'workspace')}' wiped clean and reinitialized to empty state.",
                "status": self.get_repo_status(repo_dir, repo_info)
            }
            self.send_json(response)
            return

        elif path == "/api/upload":
            payload = self.read_json_body()
            try:
                repo_dir, repo_info, _ = self.resolve_target_repo(payload=payload)
            except PermissionError as pe:
                self.send_json({"error": str(pe)}, 403)
                return
            except Exception as e:
                self.send_json({"error": str(e)}, 400)
                return

            filename = payload.get("filename", "").strip()
            content_b64 = payload.get("content_b64", "")

            safe_filename = Path(filename).name
            if not safe_filename or safe_filename in (".", "..", ".branchlite"):
                safe_filename = "uploaded_file.txt"

            target_path = (repo_dir / safe_filename).resolve()
            # Path traversal prevention
            try:
                target_path.relative_to(repo_dir.resolve())
            except ValueError:
                self.send_json({"success": False, "error": "Path traversal attempt detected."}, 400)
                return

            try:
                file_bytes = base64.b64decode(content_b64)
                with get_repo_lock(repo_dir):
                    target_path.write_bytes(file_bytes)
                response = {
                    "success": True,
                    "filename": safe_filename,
                    "message": f"Successfully uploaded {safe_filename} to repository workspace.",
                    "status": self.get_repo_status(repo_dir, repo_info)
                }
            except Exception as e:
                response = {
                    "success": False,
                    "filename": safe_filename,
                    "message": f"Upload failed: {str(e)}",
                    "status": self.get_repo_status(repo_dir, repo_info)
                }

            self.send_json(response)
            return

        elif path == "/api/unstage":
            payload = self.read_json_body()
            try:
                repo_dir, repo_info, _ = self.resolve_target_repo(payload=payload)
            except PermissionError as pe:
                self.send_json({"error": str(pe)}, 403)
                return
            except Exception as e:
                self.send_json({"error": str(e)}, 400)
                return

            filename = payload.get("filename", "").strip()
            index_file = repo_dir / ".branchlite" / "index"
            with get_repo_lock(repo_dir):
                if index_file.exists() and filename:
                    lines = index_file.read_text(encoding="utf-8").splitlines()
                    new_lines = [l for l in lines if not l.strip().endswith(" " + filename)]
                    index_file.write_text("\n".join(new_lines) + ("\n" if new_lines else ""), encoding="utf-8")
            response = {
                "success": True,
                "message": f"Unstaged {filename}",
                "status": self.get_repo_status(repo_dir, repo_info)
            }
            self.send_json(response)
            return

        elif path == "/api/snapshot":
            payload = self.read_json_body()
            try:
                repo_dir, repo_info, _ = self.resolve_target_repo(payload=payload)
            except PermissionError as pe:
                self.send_json({"error": str(pe)}, 403)
                return
            except Exception as e:
                self.send_json({"error": str(e)}, 400)
                return

            source = payload.get("source", payload)
            files = self.get_snapshot_files(source, repo_dir)
            label = self.get_source_label(source)
            response = {
                "success": True,
                "source": source,
                "label": label,
                "files": files
            }
            self.send_json(response)
            return

        elif path == "/api/file_content":
            payload = self.read_json_body()
            try:
                repo_dir, repo_info, _ = self.resolve_target_repo(payload=payload)
            except PermissionError as pe:
                self.send_json({"error": str(pe)}, 403)
                return
            except Exception as e:
                self.send_json({"error": str(e)}, 400)
                return

            filename = payload.get("file", "")
            source = payload.get("source", payload)
            content, blob_hash = self.get_file_content(source, filename, repo_dir)
            if content is not None:
                lines = content.splitlines()
                response = {
                    "success": True,
                    "filename": filename,
                    "hash": blob_hash or "",
                    "size": len(content.encode("utf-8")),
                    "lines": len(lines),
                    "content": content
                }
            else:
                response = {
                    "success": False,
                    "filename": filename,
                    "message": f"File '{filename}' not found in specified source",
                    "content": ""
                }
            self.send_json(response)
            return

        elif path == "/api/diff":
            payload = self.read_json_body()
            try:
                repo_dir, repo_info, _ = self.resolve_target_repo(payload=payload)
            except PermissionError as pe:
                self.send_json({"error": str(pe)}, 403)
                return
            except Exception as e:
                self.send_json({"error": str(e)}, 400)
                return

            sourceA = payload.get("sourceA", {"type": "commit", "id": "HEAD"})
            sourceB = payload.get("sourceB", {"type": "working", "id": ""})
            target_file = payload.get("file")
            diff_data = self.compute_diff(sourceA, sourceB, target_file, repo_dir)
            self.send_json(diff_data)
            return

        elif path == "/api/execute":
            payload = self.read_json_body()
            try:
                repo_dir, repo_info, _ = self.resolve_target_repo(payload=payload)
            except PermissionError as pe:
                self.send_json({"returncode": 1, "stdout": "", "stderr": str(pe), "error": str(pe)}, 403)
                return
            except FileNotFoundError as fe:
                self.send_json({"returncode": 1, "stdout": "", "stderr": str(fe), "error": str(fe)}, 404)
                return
            except Exception as e:
                self.send_json({"returncode": 1, "stdout": "", "stderr": str(e), "error": str(e)}, 400)
                return

            args = payload.get("args", [])
            if not args or not isinstance(args, list):
                self.send_json({
                    "returncode": 1,
                    "stdout": "",
                    "stderr": "No command arguments provided.",
                    "status": self.get_repo_status(repo_dir, repo_info)
                }, 400)
                return

            cmd_name = str(args[0]).strip()
            if cmd_name not in ALLOWED_COMMANDS:
                self.send_json({
                    "returncode": 1,
                    "stdout": "",
                    "stderr": f"Command '{cmd_name}' is not permitted.",
                    "status": self.get_repo_status(repo_dir, repo_info)
                }, 400)
                return

            cmd = [str(BRANCHLITE_EXE)] + [str(a) for a in args]
            try:
                with get_repo_lock(repo_dir):
                    proc = subprocess.run(
                        cmd,
                        cwd=str(repo_dir),
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        timeout=10
                    )
                response = {
                    "returncode": proc.returncode,
                    "stdout": proc.stdout,
                    "stderr": proc.stderr,
                    "status": self.get_repo_status(repo_dir, repo_info)
                }
            except subprocess.TimeoutExpired:
                response = {
                    "returncode": 124,
                    "stdout": "",
                    "stderr": "Command execution timed out after 10 seconds.",
                    "status": self.get_repo_status(repo_dir, repo_info)
                }
            except Exception as e:
                response = {
                    "returncode": 1,
                    "stdout": "",
                    "stderr": str(e),
                    "status": self.get_repo_status(repo_dir, repo_info)
                }

            self.send_json(response)
            return

        # ─── REPOSITORY MANAGEMENT ROUTES ─────────────────────────────
        elif path == "/api/collab/repo_create":
            user = self.get_auth_user()
            if not user:
                self.send_json({"error": "Unauthorized"}, 401)
                return
            payload = self.read_json_body()
            name = payload.get("name", "").strip()
            description = payload.get("description", "").strip()
            if not name:
                self.send_json({"success": False, "error": "Repository name is required"}, 400)
                return
            try:
                res = db.create_repository(user["id"], name, description)
                repo_dir = db.get_repo_storage_dir(user["id"], res["id"])
                status_data = self.get_repo_status(repo_dir, res)
                self.send_json({"success": True, "repository": res, "status": status_data})
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/collab/repo_delete":
            user = self.get_auth_user()
            if not user:
                self.send_json({"error": "Unauthorized"}, 401)
                return
            payload = self.read_json_body()
            repo_id = payload.get("repo_id", "").strip()
            if not repo_id:
                self.send_json({"success": False, "error": "repo_id is required."}, 400)
                return
            try:
                res = db.delete_repository(user["id"], repo_id)
                self.send_json(res)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/collab/repo_switch":
            user = self.get_auth_user()
            if not user:
                self.send_json({"error": "Unauthorized"}, 401)
                return
            payload = self.read_json_body()
            repo_id = payload.get("repo_id", "").strip()
            if not repo_id:
                self.send_json({"success": False, "error": "repo_id is required."}, 400)
                return
            try:
                repo = db.verify_repository_access(user["id"], repo_id)
                repo_dir = db.get_repo_storage_dir(repo["owner_id"], repo["id"])
                status_data = self.get_repo_status(repo_dir, repo)
                self.send_json({
                    "success": True,
                    "repository": repo,
                    "status": status_data,
                    "message": f"Switched to repository '{repo['name']}'."
                })
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        # ─── COLLABORATE POST ROUTES ───────────────────────────────────
        elif path == "/api/auth/register":
            payload = self.read_json_body()
            username = payload.get("username", "").strip()
            display_name = payload.get("display_name", "").strip()
            password = payload.get("password", "")
            try:
                user = db.register_user(username, display_name, password)
                login_info = db.login_user(username, password)
                self.send_json({"success": True, "token": login_info["token"], "user": login_info["user"]})
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/auth/login":
            payload = self.read_json_body()
            username = payload.get("username", "").strip()
            password = payload.get("password", "")
            try:
                login_info = db.login_user(username, password)
                self.send_json({"success": True, "token": login_info["token"], "user": login_info["user"]})
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/auth/logout":
            payload = self.read_json_body()
            token = payload.get("token") or self.headers.get("Authorization", "").replace("Bearer ", "").strip()
            if token:
                db.logout_user(token)
            self.send_json({"success": True, "message": "Logged out."})
            return

        elif path == "/api/friends/request":
            user = self.get_auth_user()
            if not user:
                self.send_json({"error": "Unauthorized"}, 401)
                return
            payload = self.read_json_body()
            target_user = payload.get("target_user", "").strip()
            try:
                res = db.send_friend_request(user["id"], target_user)
                self.send_json(res)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/friends/respond":
            user = self.get_auth_user()
            if not user:
                self.send_json({"error": "Unauthorized"}, 401)
                return
            payload = self.read_json_body()
            request_id = payload.get("request_id")
            action = payload.get("action", "")
            try:
                res = db.respond_friend_request(int(request_id), user["id"], action)
                self.send_json(res)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/friends/remove":
            user = self.get_auth_user()
            if not user:
                self.send_json({"error": "Unauthorized"}, 401)
                return
            payload = self.read_json_body()
            friend_id = payload.get("friend_id", "")
            try:
                res = db.remove_friend(user["id"], friend_id)
                self.send_json(res)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/collab/publish_local":
            user = self.get_auth_user()
            if not user:
                self.send_json({"error": "Unauthorized"}, 401)
                return
            payload = self.read_json_body()
            filename = Path(payload.get("filename", "")).name
            repo_id = payload.get("repo_id")
            try:
                repo_dir, repo_info, _ = self.resolve_target_repo(payload=payload)
                target_path = (repo_dir / filename).resolve()
                try:
                    target_path.relative_to(repo_dir.resolve())
                except ValueError:
                    self.send_json({"success": False, "error": "Path traversal attempt detected."}, 400)
                    return
                if not target_path.exists() or not target_path.is_file():
                    self.send_json({"success": False, "error": f"Repository file '{filename}' does not exist."}, 404)
                    return
                content = self.read_file_safe(target_path)
                res = db.publish_file(user["id"], filename, content, repo_id)
                self.send_json({"success": True, "file": res, "message": f"Published '{filename}' to BranchLite Collaborate!"})
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/collab/publish_new":
            user = self.get_auth_user()
            if not user:
                self.send_json({"error": "Unauthorized"}, 401)
                return
            payload = self.read_json_body()
            filename = payload.get("filename", "").strip()
            content = payload.get("content", "")
            repo_id = payload.get("repo_id")
            if not filename:
                self.send_json({"success": False, "error": "Filename is required"}, 400)
                return
            try:
                res = db.publish_file(user["id"], filename, content, repo_id)
                self.send_json({"success": True, "file": res, "message": f"Created '{filename}' in BranchLite Collaborate."})
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/collab/share":
            user = self.get_auth_user()
            if not user:
                self.send_json({"error": "Unauthorized"}, 401)
                return
            payload = self.read_json_body()
            file_id = payload.get("file_id")
            friend_id = payload.get("friend_id")
            permission = payload.get("permission", "view")
            try:
                res = db.share_file(user["id"], file_id, friend_id, permission)
                self.send_json(res)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/collab/revoke":
            user = self.get_auth_user()
            if not user:
                self.send_json({"error": "Unauthorized"}, 401)
                return
            payload = self.read_json_body()
            file_id = payload.get("file_id")
            shared_with_id = payload.get("shared_with_id")
            try:
                res = db.revoke_share(user["id"], file_id, shared_with_id)
                self.send_json(res)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/collab/commit":
            user = self.get_auth_user()
            if not user:
                self.send_json({"error": "Unauthorized"}, 401)
                return
            payload = self.read_json_body()
            file_id = payload.get("file_id")
            message = payload.get("message", "Collaborator commit")
            content = payload.get("content", "")
            base_blob_hash = payload.get("base_blob_hash", "")
            try:
                res = db.record_collaborative_commit(user["id"], file_id, message, content, base_blob_hash)
                self.send_json(res)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/collab/sync_to_local":
            user = self.get_auth_user()
            if not user:
                self.send_json({"error": "Unauthorized"}, 401)
                return
            payload = self.read_json_body()
            file_id = payload.get("file_id")
            try:
                repo_dir, repo_info, _ = self.resolve_target_repo(payload=payload)
                details = db.get_file_details(user["id"], file_id)
                safe_name = Path(details["filename"]).name
                dest = (repo_dir / safe_name).resolve()
                try:
                    dest.relative_to(repo_dir.resolve())
                except ValueError:
                    raise PermissionError("Path traversal attempt detected.")
                with get_repo_lock(repo_dir):
                    dest.write_text(details["content"], encoding="utf-8")
                self.send_json({
                    "success": True,
                    "filename": safe_name,
                    "message": f"Successfully synced '{safe_name}' to repository workspace.",
                    "status": self.get_repo_status(repo_dir, repo_info)
                })
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/notifications/read":
            user = self.get_auth_user()
            if not user:
                self.send_json({"error": "Unauthorized"}, 401)
                return
            payload = self.read_json_body()
            notif_id = payload.get("notif_id", -1)
            res = db.mark_notification_read(user["id"], int(notif_id))
            self.send_json(res)
            return

        # ─── DEMO POST ROUTES (NO LOGIN REQUIRED, ISOLATED SESSIONS) ──
        elif path == "/api/demo/create":
            try:
                res = demo_manager.create_demo_session()
                self.send_json({"success": True, **res})
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 500)
            return

        elif path == "/api/demo/file":
            payload = self.read_json_body()
            sid = self.get_demo_session_id(payload=payload)
            filename = payload.get("filename", "")
            content = payload.get("content", "")
            try:
                res = demo_manager.save_demo_file(sid, filename, content)
                self.send_json(res)
            except FileNotFoundError as fe:
                self.send_json({"success": False, "error": str(fe)}, 404)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/demo/file/delete":
            payload = self.read_json_body()
            sid = self.get_demo_session_id(payload=payload)
            filename = payload.get("filename", "")
            try:
                res = demo_manager.delete_demo_file(sid, filename)
                self.send_json(res)
            except FileNotFoundError as fe:
                self.send_json({"success": False, "error": str(fe)}, 404)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/demo/init":
            payload = self.read_json_body()
            sid = self.get_demo_session_id(payload=payload)
            try:
                res = demo_manager.run_demo_cpp_command(sid, "init", [])
                self.send_json(res)
            except FileNotFoundError as fe:
                self.send_json({"success": False, "error": str(fe)}, 404)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/demo/add":
            payload = self.read_json_body()
            sid = self.get_demo_session_id(payload=payload)
            files = payload.get("files")
            filename = payload.get("filename", "").strip()
            try:
                if files and isinstance(files, list):
                    safe_files = ["." if f == "." else demo_manager.validate_filename(str(f)) for f in files]
                elif filename == ".":
                    safe_files = ["."]
                elif filename:
                    safe_files = [demo_manager.validate_filename(filename)]
                else:
                    raise ValueError("Specify a filename or '.' to stage.")
                res = demo_manager.run_demo_cpp_command(sid, "add", safe_files)
                self.send_json(res)
            except FileNotFoundError as fe:
                self.send_json({"success": False, "error": str(fe)}, 404)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/demo/unstage":
            payload = self.read_json_body()
            sid = self.get_demo_session_id(payload=payload)
            filename = payload.get("filename", "")
            try:
                res = demo_manager.unstage_demo_file(sid, filename)
                self.send_json(res)
            except FileNotFoundError as fe:
                self.send_json({"success": False, "error": str(fe)}, 404)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/demo/commit":
            payload = self.read_json_body()
            sid = self.get_demo_session_id(payload=payload)
            message = str(payload.get("message", "")).strip()
            if not message:
                self.send_json({"success": False, "error": "Commit message cannot be empty."}, 400)
                return
            try:
                res = demo_manager.run_demo_cpp_command(sid, "commit", ["-m", message])
                self.send_json(res)
            except FileNotFoundError as fe:
                self.send_json({"success": False, "error": str(fe)}, 404)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/demo/branch":
            payload = self.read_json_body()
            sid = self.get_demo_session_id(payload=payload)
            branch_name = payload.get("name", "")
            try:
                safe_branch = demo_manager.validate_branch_name(branch_name)
                res = demo_manager.run_demo_cpp_command(sid, "branch", [safe_branch])
                self.send_json(res)
            except FileNotFoundError as fe:
                self.send_json({"success": False, "error": str(fe)}, 404)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/demo/checkout":
            payload = self.read_json_body()
            sid = self.get_demo_session_id(payload=payload)
            branch_name = payload.get("branch", "")
            try:
                safe_branch = demo_manager.validate_branch_name(branch_name)
                res = demo_manager.run_demo_cpp_command(sid, "checkout", [safe_branch])
                self.send_json(res)
            except FileNotFoundError as fe:
                self.send_json({"success": False, "error": str(fe)}, 404)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/demo/merge":
            payload = self.read_json_body()
            sid = self.get_demo_session_id(payload=payload)
            source_branch = payload.get("branch", "")
            try:
                res = demo_manager.merge_demo_branch(sid, source_branch)
                self.send_json(res)
            except FileNotFoundError as fe:
                self.send_json({"success": False, "error": str(fe)}, 404)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/demo/merge/resolve":
            payload = self.read_json_body()
            sid = self.get_demo_session_id(payload=payload)
            filename = payload.get("filename", "")
            strategy = payload.get("strategy", "")
            content = payload.get("content")
            try:
                res = demo_manager.resolve_demo_conflict(sid, filename, strategy, custom_content=content)
                self.send_json(res)
            except FileNotFoundError as fe:
                self.send_json({"success": False, "error": str(fe)}, 404)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/demo/merge/complete":
            payload = self.read_json_body()
            sid = self.get_demo_session_id(payload=payload)
            message = payload.get("message", "")
            try:
                res = demo_manager.complete_demo_merge(sid, message)
                self.send_json(res)
            except FileNotFoundError as fe:
                self.send_json({"success": False, "error": str(fe)}, 404)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/demo/merge/abort":
            payload = self.read_json_body()
            sid = self.get_demo_session_id(payload=payload)
            try:
                res = demo_manager.abort_demo_merge(sid)
                self.send_json(res)
            except FileNotFoundError as fe:
                self.send_json({"success": False, "error": str(fe)}, 404)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/demo/reset_commit":
            payload = self.read_json_body()
            sid = self.get_demo_session_id(payload=payload)
            try:
                res = demo_manager.run_demo_cpp_command(sid, "reset", [])
                self.send_json(res)
            except FileNotFoundError as fe:
                self.send_json({"success": False, "error": str(fe)}, 404)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/demo/reset":
            payload = self.read_json_body()
            sid = self.get_demo_session_id(payload=payload)
            try:
                res = demo_manager.reset_demo_session(sid)
                self.send_json(res)
            except FileNotFoundError as fe:
                self.send_json({"success": False, "error": str(fe)}, 404)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/demo/close":
            payload = self.read_json_body()
            sid = self.get_demo_session_id(payload=payload)
            try:
                res = demo_manager.close_demo_session(sid)
                self.send_json(res)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        self.send_error(404, "Endpoint not found")

    def get_repo_status(self, repo_dir: Path, repo_info: dict = None):
        vcs_dir = repo_dir / ".branchlite"
        if not vcs_dir.exists():
            return {
                "initialized": False,
                "currentBranch": None,
                "branches": [],
                "commits": [],
                "stagedFiles": [],
                "workingFiles": [],
                "repo_id": repo_info.get("id") if repo_info else "guest_default",
                "repo_name": repo_info.get("name") if repo_info else "workspace",
                "owner_id": repo_info.get("owner_id") if repo_info else "guest"
            }

        # Current branch from HEAD
        head_file = vcs_dir / "HEAD"
        current_branch = head_file.read_text(encoding="utf-8").strip() if head_file.exists() else "main"

        # All branches
        branches_dir = vcs_dir / "branches"
        branches = []
        if branches_dir.exists():
            for b in sorted(branches_dir.iterdir()):
                if b.is_file():
                    branches.append({
                        "name": b.name,
                        "tip": b.read_text(encoding="utf-8").strip()
                    })

        # Parse Commits
        commits_dir = vcs_dir / "commits"
        commits = []
        if commits_dir.exists():
            for c in sorted(commits_dir.iterdir(), key=os.path.getmtime, reverse=True):
                if c.is_file():
                    content = c.read_text(encoding="utf-8").splitlines()
                    commit_data = {
                        "id": c.name,
                        "parent": "-",
                        "parent2": "",
                        "time": "",
                        "message": "",
                        "files": []
                    }
                    in_files = False
                    for line in content:
                        if in_files:
                            parts = line.strip().split(" ", 1)
                            if len(parts) == 2:
                                commit_data["files"].append({"hash": parts[0], "file": parts[1]})
                        elif line.startswith("parent "):
                            commit_data["parent"] = line[7:].strip()
                        elif line.startswith("parent2 "):
                            commit_data["parent2"] = line[8:].strip()
                        elif line.startswith("time "):
                            commit_data["time"] = line[5:].strip()
                        elif line.startswith("message "):
                            commit_data["message"] = line[8:].strip()
                        elif line == "files":
                            in_files = True
                    commits.append(commit_data)

        # Staged files from index
        index_file = vcs_dir / "index"
        staged = []
        if index_file.exists():
            for line in index_file.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    parts = line.strip().split(" ", 1)
                    if len(parts) == 2:
                        staged.append({"hash": parts[0], "file": parts[1]})

        # Working directory files inside this specific repo
        ignored_names = {
            ".branchlite", ".git", ".vscode", "demo", "demo_branches", "include", "src", "gui", "ARCHITECTURE.png", ".gitignore", "collab_data"
        }
        working = []
        for f in repo_dir.iterdir():
            if f.name not in ignored_names and not f.name.endswith(".exe"):
                if f.is_file():
                    working.append(f.name)

        return {
            "initialized": True,
            "currentBranch": current_branch,
            "branches": branches,
            "commits": commits,
            "stagedFiles": staged,
            "workingFiles": sorted(working),
            "repo_id": repo_info.get("id") if repo_info else "guest_default",
            "repo_name": repo_info.get("name") if repo_info else "workspace",
            "owner_id": repo_info.get("owner_id") if repo_info else "guest"
        }

    def get_source_label(self, source):
        stype = source.get("type", "working")
        sid = source.get("id", "")
        if stype == "branch":
            return f"Branch: {sid}"
        elif stype == "commit":
            return f"Commit: {sid[:7]}"
        elif stype == "staged":
            return "Staging Area (.branchlite/index)"
        elif stype == "working":
            return "Working Directory"
        elif stype == "blob":
            return f"Blob: {sid[:8]}"
        return f"{stype} {sid}"

    def get_snapshot_files(self, source, repo_dir: Path):
        vcs_dir = repo_dir / ".branchlite"
        stype = source.get("type", "working")
        sid = source.get("id", "")

        files = []
        if stype == "blob":
            return []

        elif stype == "commit":
            commit_id = sid
            if commit_id == "HEAD":
                head_file = vcs_dir / "HEAD"
                curr_branch = head_file.read_text(encoding="utf-8").strip() if head_file.exists() else "main"
                branch_file = vcs_dir / "branches" / curr_branch
                commit_id = branch_file.read_text(encoding="utf-8").strip() if branch_file.exists() else ""
            if commit_id:
                commit_file = vcs_dir / "commits" / commit_id
                if commit_file.exists():
                    lines = commit_file.read_text(encoding="utf-8").splitlines()
                    in_files = False
                    for line in lines:
                        if in_files:
                            parts = line.strip().split(" ", 1)
                            if len(parts) == 2:
                                blob_path = vcs_dir / "objects" / parts[0]
                                sz = blob_path.stat().st_size if blob_path.exists() else 0
                                files.append({"file": parts[1], "hash": parts[0], "size": sz})
                        elif line.strip() == "files":
                            in_files = True

        elif stype == "branch":
            branch_file = vcs_dir / "branches" / sid
            if branch_file.exists():
                tip = branch_file.read_text(encoding="utf-8").strip()
                if tip:
                    return self.get_snapshot_files({"type": "commit", "id": tip}, repo_dir)

        elif stype == "staged":
            index_file = vcs_dir / "index"
            if index_file.exists():
                for line in index_file.read_text(encoding="utf-8").splitlines():
                    if line.strip():
                        parts = line.strip().split(" ", 1)
                        if len(parts) == 2:
                            blob_path = vcs_dir / "objects" / parts[0]
                            sz = blob_path.stat().st_size if blob_path.exists() else 0
                            files.append({"file": parts[1], "hash": parts[0], "size": sz})

        elif stype == "working":
            ignored_names = {".branchlite", ".git", ".vscode", "demo", "demo_branches", "include", "src", "gui", "ARCHITECTURE.png", ".gitignore", "collab_data"}
            for f in sorted(repo_dir.iterdir()):
                if f.name not in ignored_names and not f.name.endswith(".exe") and f.is_file():
                    files.append({"file": f.name, "hash": "working", "size": f.stat().st_size})

        return files

    def read_file_safe(self, path):
        raw = path.read_bytes()
        if raw.startswith(b'\xff\xfe') or raw.startswith(b'\xfe\xff'):
            try:
                return raw.decode('utf-16')
            except Exception:
                pass
        try:
            return raw.decode('utf-8')
        except Exception:
            return raw.decode('latin1', errors='replace')

    def get_file_content(self, source, filename, repo_dir: Path):
        vcs_dir = repo_dir / ".branchlite"
        stype = source.get("type", "working")
        sid = source.get("id", "")

        if stype == "blob":
            p = vcs_dir / "objects" / sid
            if p.exists():
                content = self.read_file_safe(p)
                return content, sid
            return None, None

        elif stype == "commit":
            commit_id = sid
            if commit_id == "HEAD":
                head_file = vcs_dir / "HEAD"
                curr_branch = head_file.read_text(encoding="utf-8").strip() if head_file.exists() else "main"
                branch_file = vcs_dir / "branches" / curr_branch
                commit_id = branch_file.read_text(encoding="utf-8").strip() if branch_file.exists() else ""
            if commit_id:
                commit_file = vcs_dir / "commits" / commit_id
                if commit_file.exists():
                    lines = commit_file.read_text(encoding="utf-8").splitlines()
                    in_files = False
                    for line in lines:
                        if in_files:
                            parts = line.strip().split(" ", 1)
                            if len(parts) == 2 and parts[1] == filename:
                                blob_path = vcs_dir / "objects" / parts[0]
                                if blob_path.exists():
                                    return self.read_file_safe(blob_path), parts[0]
                        elif line.strip() == "files":
                            in_files = True
            return None, None

        elif stype == "branch":
            branch_file = vcs_dir / "branches" / sid
            if branch_file.exists():
                tip = branch_file.read_text(encoding="utf-8").strip()
                if tip:
                    return self.get_file_content({"type": "commit", "id": tip}, filename, repo_dir)
            return None, None

        elif stype == "staged":
            index_file = vcs_dir / "index"
            if index_file.exists():
                for line in index_file.read_text(encoding="utf-8").splitlines():
                    parts = line.strip().split(" ", 1)
                    if len(parts) == 2 and parts[1] == filename:
                        blob_path = vcs_dir / "objects" / parts[0]
                        if blob_path.exists():
                            return self.read_file_safe(blob_path), parts[0]
            return None, None

        elif stype == "working":
            safe_name = Path(filename).name
            p = (repo_dir / safe_name).resolve()
            try:
                p.relative_to(repo_dir.resolve())
            except ValueError:
                return None, None
            if p.exists() and p.is_file():
                return self.read_file_safe(p), "working"
            return None, None

        return None, None

    def compute_diff(self, sourceA, sourceB, target_file, repo_dir: Path):
        import difflib
        filesA = {f["file"]: f["hash"] for f in self.get_snapshot_files(sourceA, repo_dir)}
        filesB = {f["file"]: f["hash"] for f in self.get_snapshot_files(sourceB, repo_dir)}

        if target_file:
            all_files = [target_file]
        else:
            all_files = sorted(set(filesA.keys()) | set(filesB.keys()))

        diff_results = []
        for filename in all_files:
            contentA, hashA = self.get_file_content(sourceA, filename, repo_dir)
            contentB, hashB = self.get_file_content(sourceB, filename, repo_dir)

            if contentA is None and contentB is None:
                continue

            if contentA is not None and contentB is not None and contentA == contentB:
                if not target_file:
                    continue

            if contentA is None:
                status = "added"
            elif contentB is None:
                status = "deleted"
            elif contentA != contentB:
                status = "modified"
            else:
                status = "unchanged"

            linesA = (contentA or "").splitlines()
            linesB = (contentB or "").splitlines()

            matcher = difflib.SequenceMatcher(None, linesA, linesB)
            chunks = []
            added_cnt = 0
            deleted_cnt = 0

            for tag, i1, i2, j1, j2 in matcher.get_opcodes():
                if tag == 'equal':
                    for idx, line in enumerate(linesA[i1:i2]):
                        chunks.append({"type": "same", "line": line, "oldNum": i1 + idx + 1, "newNum": j1 + idx + 1})
                elif tag == 'delete':
                    for idx, line in enumerate(linesA[i1:i2]):
                        deleted_cnt += 1
                        chunks.append({"type": "del", "line": line, "oldNum": i1 + idx + 1, "newNum": None})
                elif tag == 'insert':
                    for idx, line in enumerate(linesB[j1:j2]):
                        added_cnt += 1
                        chunks.append({"type": "add", "line": line, "oldNum": None, "newNum": j1 + idx + 1})
                elif tag == 'replace':
                    for idx, line in enumerate(linesA[i1:i2]):
                        deleted_cnt += 1
                        chunks.append({"type": "del", "line": line, "oldNum": i1 + idx + 1, "newNum": None})
                    for idx, line in enumerate(linesB[j1:j2]):
                        added_cnt += 1
                        chunks.append({"type": "add", "line": line, "oldNum": None, "newNum": j1 + idx + 1})

            diff_results.append({
                "filename": filename,
                "status": status,
                "stats": {"added": added_cnt, "deleted": deleted_cnt},
                "hashA": hashA or "",
                "hashB": hashB or "",
                "chunks": chunks
            })

        return {
            "success": True,
            "sourceA_label": self.get_source_label(sourceA),
            "sourceB_label": self.get_source_label(sourceB),
            "files": diff_results
        }

if __name__ == "__main__":
    os.chdir(str(REPO_DIR))
    server = ThreadingHTTPServer(("", PORT), BranchLiteHandler)
    print(f"BranchLite Multi-Tenant Server running at http://localhost:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down server.")
