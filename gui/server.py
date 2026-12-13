from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
import subprocess
import json
import os
import sys
import shutil
import base64
import urllib.parse
import threading
import re
import ntpath
import time
from collections import deque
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

RESERVED_REPO_NAMES = {".branchlite", ".git", ".vscode", "__pycache__", "collab_data"}
GENERATED_FILE_EXTS = {".exe", ".pyc", ".pyo"}
MAX_TEXT_EDIT_BYTES = 2 * 1024 * 1024   # 2 MB limit for inline save
MAX_UPLOAD_BYTES = 10 * 1024 * 1024     # 10 MB limit for upload
BRANCH_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
COMMIT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_DAG_VISITED = 5000


def validate_branch_name(raw_branch: str) -> str:
    """Validate flat branch name inside .branchlite/branches/ without traversal or flag injection."""
    if not isinstance(raw_branch, str):
        raise ValueError("Branch name must be a string.")
    name = raw_branch.strip()
    if not name or name in (".", "..") or name.upper() == "HEAD":
        raise ValueError("Invalid branch name.")
    if "/" in name or "\\" in name or ":" in name or "\x00" in name or name.startswith("-"):
        raise PermissionError("Unsafe characters in branch name.")
    if not BRANCH_NAME_RE.match(name):
        raise ValueError("Branch name may only contain letters, numbers, dots, underscores, and hyphens (max 64 chars).")
    return name


def validate_commit_id(raw_commit: str, allow_head: bool = False) -> str:
    """Validate commit identifier safely."""
    if not isinstance(raw_commit, str):
        raise ValueError("Commit ID must be a string.")
    cid = raw_commit.strip()
    if allow_head and cid == "HEAD":
        return "HEAD"
    if not cid or cid in (".", "..") or "/" in cid or "\\" in cid or "\x00" in cid:
        raise ValueError("Invalid commit ID.")
    if not COMMIT_ID_RE.match(cid):
        raise ValueError("Malformed commit ID.")
    return cid


def _normalize_win_perms(target: Path):
    """Clear read-only attributes on a file or subtree before Windows delete/move."""
    try:
        os.chmod(target, 0o777)
    except Exception:
        pass
    if target.is_dir():
        for p in list(target.rglob("*")):
            try:
                if not p.is_symlink():
                    os.chmod(p, 0o777)
            except Exception:
                pass


def _safe_rmtree(target: Path, attempts: int = 6, delay: float = 0.12):
    """Remove directory subtree with permission normalization and short retries for transient Windows/OneDrive locks."""
    last_err = None
    for i in range(attempts):
        if not target.exists():
            return
        _normalize_win_perms(target)
        try:
            shutil.rmtree(target)
            return
        except (PermissionError, OSError) as e:
            last_err = e
            if i < attempts - 1:
                time.sleep(delay * (i + 1))
    if target.exists() and last_err is not None:
        raise last_err


def _safe_unlink(target: Path, attempts: int = 5, delay: float = 0.1):
    """Unlink a file with permission normalization and short retries for transient Windows locks."""
    last_err = None
    for i in range(attempts):
        if not target.exists():
            return
        try:
            os.chmod(target, 0o777)
        except Exception:
            pass
        try:
            target.unlink()
            return
        except (PermissionError, OSError) as e:
            last_err = e
            if i < attempts - 1:
                time.sleep(delay * (i + 1))
    if target.exists() and last_err is not None:
        raise last_err


def _safe_rename(src: Path, dst: Path, attempts: int = 5, delay: float = 0.12):
    """Rename file or directory with short retries for transient Windows/OneDrive locks."""
    last_err = None
    for i in range(attempts):
        _normalize_win_perms(src)
        try:
            src.rename(dst)
            return
        except (PermissionError, OSError) as e:
            last_err = e
            if i < attempts - 1:
                time.sleep(delay * (i + 1))
    if last_err is not None:
        raise last_err


def fnv1a64_bytes(raw: bytes) -> str:
    """Compute exact 64-bit FNV-1a hash matching C++ Hash::fnv1a."""
    h = 14695981039346656037
    prime = 1099511628211
    mask = 0xFFFFFFFFFFFFFFFF
    for b in raw:
        h = (h ^ b) & mask
        h = (h * prime) & mask
    return f"{h:016x}"


def is_excluded_rel_parts(parts: tuple[str, ...]) -> bool:
    if not parts:
        return True
    for i, part in enumerate(parts):
        low = part.lower()
        if low in RESERVED_REPO_NAMES:
            return True
        if i == len(parts) - 1 and Path(low).suffix in GENERATED_FILE_EXTS:
            return True
    return False


def resolve_repo_relative_path(repo_dir: Path, raw_path: str, allow_trailing_slash: bool = False) -> tuple[Path, str]:
    """
    Validate and resolve a repo-relative path safely.
    Blocks path traversal, leading slashes, Windows drive/UNC syntax, symlinks,
    VCS/editor metadata directories, and generated binaries.
    """
    if not isinstance(raw_path, str):
        raise ValueError("Path must be a string.")
    raw = raw_path.strip()
    if allow_trailing_slash:
        raw = raw.rstrip("/\\")
    if not raw or "\x00" in raw:
        raise ValueError("Invalid empty or malformed path.")
    if raw.startswith("/") or raw.startswith("\\") or ntpath.splitdrive(raw)[0]:
        raise PermissionError("Absolute or drive-qualified paths are not permitted.")

    norm = raw.replace("\\", "/")
    parts = norm.split("/")
    if len(parts) > 16 or len(norm) > 240:
        raise ValueError("Path exceeds maximum allowed depth or length.")

    win_reserved = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
    for part in parts:
        if not part or part in (".", "..") or len(part) > 128 or ":" in part:
            raise PermissionError("Path traversal or invalid segment detected.")
        if any(ord(ch) < 32 for ch in part):
            raise ValueError("Control characters are not allowed in path names.")
        if part.split(".")[0].lower() in win_reserved:
            raise ValueError(f"Reserved filename '{part}' is not permitted.")

    if is_excluded_rel_parts(tuple(parts)):
        raise PermissionError("Access to protected VCS/editor metadata or generated binary paths is forbidden.")

    repo_root = repo_dir.resolve()
    cur = repo_root
    for part in parts:
        cur = cur / part
        if cur.exists() and cur.is_symlink():
            raise PermissionError("Symbolic links are not permitted.")

    resolved = cur.resolve(strict=False)
    try:
        resolved.relative_to(repo_root)
    except ValueError:
        raise PermissionError("Path traversal attempt detected.")
    if resolved == repo_root:
        raise ValueError("Path cannot refer to repository root.")

    return resolved, "/".join(parts)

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

    def get_auth_token(self):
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
        return token or None

    def get_auth_user(self):
        token = self.get_auth_token()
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

        elif path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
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

        elif path == "/api/demo/media_status":
            assets_dir = (REPO_DIR / "gui" / "demo_assets").resolve()
            video_url = None
            for candidate in ("tutorial.mp4", "tutorial.webm"):
                if (assets_dir / candidate).is_file():
                    video_url = f"/demo/assets/{candidate}"
                    break
            captions_url = "/demo/assets/tutorial.vtt" if (assets_dir / "tutorial.vtt").is_file() else None
            self.send_json({
                "success": True,
                "has_video": video_url is not None,
                "video_url": video_url,
                "captions_url": captions_url,
            })
            return

        elif path.startswith("/demo/assets/"):
            rel_name = path[len("/demo/assets/"):]
            if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$", rel_name) or ".." in rel_name:
                self.send_error(403, "Forbidden asset path")
                return
            allowed_mimes = {
                ".mp4": "video/mp4",
                ".webm": "video/webm",
                ".vtt": "text/vtt; charset=utf-8",
            }
            ext = Path(rel_name).suffix.lower()
            if ext not in allowed_mimes:
                self.send_error(403, "Unsupported demo media type")
                return
            assets_dir = (REPO_DIR / "gui" / "demo_assets").resolve()
            asset_path = (assets_dir / rel_name).resolve()
            try:
                asset_path.relative_to(assets_dir)
            except ValueError:
                self.send_error(403, "Path traversal attempt detected")
                return
            if not asset_path.exists() or not asset_path.is_file():
                self.send_error(404, "Demo media asset not found")
                return

            file_size = asset_path.stat().st_size
            mime_type = allowed_mimes[ext]
            range_hdr = self.headers.get("Range", "").strip()
            if range_hdr and range_hdr.startswith("bytes="):
                m = re.match(r"^bytes=(\d*)-(\d*)$", range_hdr)
                if not m:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{file_size}")
                    self.end_headers()
                    return
                start_s, end_s = m.group(1), m.group(2)
                if start_s == "" and end_s == "":
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{file_size}")
                    self.end_headers()
                    return
                if start_s == "":
                    suffix_len = int(end_s)
                    start = max(0, file_size - suffix_len)
                    end = file_size - 1
                else:
                    start = int(start_s)
                    end = int(end_s) if end_s else file_size - 1
                if start >= file_size or start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{file_size}")
                    self.end_headers()
                    return
                end = min(end, file_size - 1)
                chunk_len = (end - start) + 1
                with open(asset_path, "rb") as fp:
                    fp.seek(start)
                    data = fp.read(chunk_len)
                self.send_response(206)
                self.send_header("Content-Type", mime_type)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            data = asset_path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", mime_type)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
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

        elif path == "/api/file/history":
            try:
                repo_dir, repo_info, _ = self.resolve_target_repo(qs=qs)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
                return
            except FileNotFoundError as fe:
                self.send_json({"success": False, "error": str(fe)}, 404)
                return
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
                return

            raw_path = (qs.get("path", qs.get("file", [""]))[0] or "")
            scope = (qs.get("scope", ["branch"])[0] or "branch").strip().lower()
            if scope not in ("branch", "all"):
                self.send_json({"success": False, "error": "Invalid scope; expected 'branch' or 'all'."}, 400)
                return

            try:
                _, rel_path = resolve_repo_relative_path(repo_dir, raw_path)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 400)
                return
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
                return

            vcs_dir = repo_dir / ".branchlite"
            if not vcs_dir.exists():
                self.send_json({
                    "success": True,
                    "initialized": False,
                    "file": rel_path,
                    "scope": scope,
                    "currentBranch": None,
                    "history": [],
                })
                return

            current_branch, branch_tips, commit_to_branches = self._read_repo_vcs_refs(repo_dir)
            if scope == "branch":
                tip = branch_tips.get(current_branch, "")
                start_tips = [tip] if tip else []
            else:
                start_tips = []
                seen_tips = set()
                cur_tip = branch_tips.get(current_branch, "")
                if cur_tip:
                    start_tips.append(cur_tip)
                    seen_tips.add(cur_tip)
                for b_name in sorted(branch_tips.keys()):
                    t = branch_tips[b_name]
                    if t and t not in seen_tips:
                        start_tips.append(t)
                        seen_tips.add(t)

            commit_cache = {}
            def _get_commit(cid: str):
                if not cid or cid == "-":
                    return None
                if cid not in commit_cache:
                    commit_cache[cid] = self._load_commit_object(vcs_dir, cid)
                return commit_cache[cid]

            visited = set()
            collected = []
            queue = deque(start_tips)
            while queue and len(visited) < MAX_DAG_VISITED:
                cid = queue.popleft()
                if not cid or cid == "-" or cid in visited:
                    continue
                cobj = _get_commit(cid)
                if not cobj:
                    continue
                visited.add(cid)
                collected.append(cobj)
                p1 = cobj.get("parent", "-")
                p2 = cobj.get("parent2", "")
                if p1 and p1 != "-" and p1 not in visited:
                    queue.append(p1)
                if p2 and p2 != "-" and p2 not in visited:
                    queue.append(p2)

            # Sort newest first using commit file mtime
            collected.sort(key=lambda item: item.get("mtime", 0.0), reverse=True)

            history = []
            objects_dir = vcs_dir / "objects"
            for cobj in collected:
                cid = cobj["id"]
                cur_hash = cobj["files_map"].get(rel_path)
                p1_id = cobj.get("parent", "-")
                p2_id = cobj.get("parent2", "")
                p1_obj = _get_commit(p1_id) if (p1_id and p1_id != "-") else None
                p2_obj = _get_commit(p2_id) if (p2_id and p2_id != "-") else None

                is_merge = bool(p2_id and p2_id != "-")
                include_entry = False
                change_type = None
                merge_conflict_resolved = False

                if p1_obj is None and p2_obj is None:
                    if cur_hash is not None:
                        include_entry = True
                        change_type = "added"
                elif not is_merge:
                    p1_hash = p1_obj["files_map"].get(rel_path) if p1_obj else None
                    if cur_hash != p1_hash:
                        include_entry = True
                        if p1_hash is None and cur_hash is not None:
                            change_type = "added"
                        elif cur_hash is None:
                            change_type = "deleted"
                        else:
                            change_type = "modified"
                else:
                    h1 = p1_obj["files_map"].get(rel_path) if p1_obj else None
                    h2 = p2_obj["files_map"].get(rel_path) if p2_obj else None
                    if cur_hash != h1 or cur_hash != h2:
                        include_entry = True
                        if h1 is None and h2 is None and cur_hash is not None:
                            change_type = "added"
                        elif (h1 is not None or h2 is not None) and cur_hash is None:
                            change_type = "deleted"
                        else:
                            change_type = "modified"
                        if h1 is not None and h2 is not None and h1 != h2 and cur_hash not in (h1, h2):
                            merge_conflict_resolved = True

                if not include_entry:
                    continue

                blob_size = 0
                if cur_hash and COMMIT_ID_RE.match(cur_hash):
                    bpath = objects_dir / cur_hash
                    try:
                        if bpath.exists() and bpath.is_file() and not bpath.is_symlink():
                            blob_size = bpath.stat().st_size
                    except Exception:
                        blob_size = 0

                history.append({
                    "commit_id": cid,
                    "short_id": cid[:7],
                    "timestamp": cobj.get("time", ""),
                    "message": cobj.get("message", ""),
                    "parent": p1_id,
                    "parent2": p2_id,
                    "is_merge": is_merge,
                    "merge_conflict_resolved": merge_conflict_resolved,
                    "change_type": change_type,
                    "blob_hash": cur_hash or "",
                    "size": blob_size,
                    "branches": commit_to_branches.get(cid, []),
                })

            self.send_json({
                "success": True,
                "initialized": True,
                "file": rel_path,
                "scope": scope,
                "currentBranch": current_branch,
                "history": history,
            })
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

        elif path == "/api/dashboard/summary":
            user = self.get_auth_user()
            if not user:
                self.send_json({"success": False, "error": "Unauthorized"}, 401)
                return
            try:
                summary = db.get_user_dashboard_summary(user["id"])
                self.send_json({"success": True, **summary})
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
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
                repo_dir, repo_info, user = self.resolve_target_repo(payload=payload)
            except PermissionError as pe:
                self.send_json({"error": str(pe)}, 403)
                return
            except Exception as e:
                self.send_json({"error": str(e)}, 400)
                return

            with get_repo_lock(repo_dir):
                # Deletes .branchlite and working files/folders in this specific repository only
                vcs_dir = repo_dir / ".branchlite"
                if vcs_dir.exists():
                    for p in list(vcs_dir.rglob("*")):
                        try:
                            os.chmod(p, 0o777)
                        except Exception:
                            pass
                    shutil.rmtree(vcs_dir, ignore_errors=True)

                # Clean working files & subfolders in repo_dir (keep README.md if present)
                for item in list(repo_dir.iterdir()):
                    if item.name == ".branchlite":
                        continue
                    if item.is_file() and item.name != "README.md":
                        try:
                            item.unlink()
                        except Exception:
                            pass
                    elif item.is_dir():
                        for sub in list(item.rglob("*")):
                            try:
                                os.chmod(sub, 0o777)
                            except Exception:
                                pass
                        shutil.rmtree(item, ignore_errors=True)

                # Reinitialize empty repository structure
                (vcs_dir / "branches").mkdir(parents=True, exist_ok=True)
                (vcs_dir / "commits").mkdir(parents=True, exist_ok=True)
                (vcs_dir / "objects").mkdir(parents=True, exist_ok=True)
                (vcs_dir / "HEAD").write_text("main\n", encoding="utf-8")
                (vcs_dir / "branches" / "main").write_text("", encoding="utf-8")
                (vcs_dir / "index").write_text("", encoding="utf-8")

            if user and repo_info:
                db.touch_repository_updated(user["id"], repo_info["id"])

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
                repo_dir, repo_info, user = self.resolve_target_repo(payload=payload)
            except PermissionError as pe:
                self.send_json({"error": str(pe)}, 403)
                return
            except Exception as e:
                self.send_json({"error": str(e)}, 400)
                return

            raw_name = (payload.get("path") or payload.get("filename") or payload.get("file") or "").strip()
            content_b64 = payload.get("content_b64", "")

            if not raw_name:
                raw_name = "uploaded_file.txt"
            try:
                target_path, safe_rel = resolve_repo_relative_path(repo_dir, raw_name)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 400)
                return
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
                return

            try:
                clean_b64 = "".join(content_b64.split()) if isinstance(content_b64, str) else ""
                file_bytes = base64.b64decode(clean_b64, validate=True) if clean_b64 else b""
                if len(file_bytes) > MAX_UPLOAD_BYTES:
                    self.send_json({"success": False, "error": f"File exceeds {MAX_UPLOAD_BYTES // (1024 * 1024)} MB limit."}, 400)
                    return
                with get_repo_lock(repo_dir):
                    target_path.parent.mkdir(parents=True, exist_ok=True)
                    target_path.write_bytes(file_bytes)
                if user and repo_info:
                    db.touch_repository_updated(user["id"], repo_info["id"])
                response = {
                    "success": True,
                    "filename": safe_rel,
                    "path": safe_rel,
                    "message": f"Successfully uploaded {safe_rel} to repository workspace.",
                    "status": self.get_repo_status(repo_dir, repo_info)
                }
            except Exception as e:
                response = {
                    "success": False,
                    "filename": safe_rel,
                    "message": f"Upload failed: {str(e)}",
                    "status": self.get_repo_status(repo_dir, repo_info)
                }

            self.send_json(response)
            return

        elif path == "/api/unstage":
            payload = self.read_json_body()
            try:
                repo_dir, repo_info, user = self.resolve_target_repo(payload=payload)
            except PermissionError as pe:
                self.send_json({"error": str(pe)}, 403)
                return
            except Exception as e:
                self.send_json({"error": str(e)}, 400)
                return

            raw_name = (payload.get("path") or payload.get("filename") or payload.get("file") or "").strip()
            rel_target = ""
            if raw_name:
                try:
                    _, rel_target = resolve_repo_relative_path(repo_dir, raw_name)
                except Exception as e:
                    self.send_json({"success": False, "error": str(e)}, 400)
                    return
            with get_repo_lock(repo_dir):
                if rel_target:
                    self._remove_from_index(repo_dir, {rel_target})
            if user and repo_info:
                db.touch_repository_updated(user["id"], repo_info["id"])
            response = {
                "success": True,
                "message": f"Unstaged {rel_target}",
                "status": self.get_repo_status(repo_dir, repo_info)
            }
            self.send_json(response)
            return

        elif path == "/api/file/save":
            payload = self.read_json_body()
            try:
                repo_dir, repo_info, user = self.resolve_target_repo(payload=payload)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
                return
            except FileNotFoundError as fe:
                self.send_json({"success": False, "error": str(fe)}, 404)
                return
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
                return

            raw_path = (payload.get("path") or payload.get("file") or payload.get("filename") or "")
            content = payload.get("content", "")
            overwrite = payload.get("overwrite", True)
            if not isinstance(content, str):
                self.send_json({"success": False, "error": "File content must be a UTF-8 string."}, 400)
                return
            content_bytes = content.encode("utf-8")
            if len(content_bytes) > MAX_TEXT_EDIT_BYTES:
                self.send_json({"success": False, "error": "File content exceeds 2 MB limit."}, 400)
                return

            try:
                target_path, rel_path = resolve_repo_relative_path(repo_dir, raw_path)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 400)
                return
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
                return

            with get_repo_lock(repo_dir):
                if target_path.exists() and target_path.is_dir():
                    self.send_json({"success": False, "error": f"'{rel_path}' is a directory."}, 400)
                    return
                if not overwrite and target_path.exists():
                    self.send_json({"success": False, "error": f"File '{rel_path}' already exists."}, 409)
                    return
                target_path.parent.mkdir(parents=True, exist_ok=True)
                target_path.write_bytes(content_bytes)

            if user and repo_info:
                db.touch_repository_updated(user["id"], repo_info["id"])

            self.send_json({
                "success": True,
                "file": rel_path,
                "size": len(content_bytes),
                "message": f"Saved '{rel_path}' cleanly.",
                "status": self.get_repo_status(repo_dir, repo_info),
            })
            return

        elif path == "/api/file/mkdir":
            payload = self.read_json_body()
            try:
                repo_dir, repo_info, user = self.resolve_target_repo(payload=payload)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
                return
            except FileNotFoundError as fe:
                self.send_json({"success": False, "error": str(fe)}, 404)
                return
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
                return

            raw_folder = (payload.get("folder") or payload.get("path") or "")
            try:
                folder_path, rel_folder = resolve_repo_relative_path(repo_dir, raw_folder, allow_trailing_slash=True)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 400)
                return
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
                return

            with get_repo_lock(repo_dir):
                if folder_path.exists() and folder_path.is_file():
                    self.send_json({"success": False, "error": f"A file named '{rel_folder}' already exists."}, 400)
                    return
                folder_path.mkdir(parents=True, exist_ok=True)

            if user and repo_info:
                db.touch_repository_updated(user["id"], repo_info["id"])

            self.send_json({
                "success": True,
                "folder": rel_folder,
                "message": f"Folder '{rel_folder}' is ready.",
                "status": self.get_repo_status(repo_dir, repo_info),
            })
            return

        elif path == "/api/file/rename":
            payload = self.read_json_body()
            try:
                repo_dir, repo_info, user = self.resolve_target_repo(payload=payload)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
                return
            except FileNotFoundError as fe:
                self.send_json({"success": False, "error": str(fe)}, 404)
                return
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
                return

            raw_old = (payload.get("old_path") or payload.get("from") or "")
            raw_new = (payload.get("new_path") or payload.get("to") or "")
            try:
                old_abs, old_rel = resolve_repo_relative_path(repo_dir, raw_old, allow_trailing_slash=True)
                new_abs, new_rel = resolve_repo_relative_path(repo_dir, raw_new, allow_trailing_slash=True)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 400)
                return
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
                return

            if old_rel == new_rel:
                self.send_json({"success": False, "error": "Source and destination paths are identical."}, 400)
                return

            with get_repo_lock(repo_dir):
                if not old_abs.exists():
                    self.send_json({"success": False, "error": f"'{old_rel}' not found."}, 404)
                    return
                if new_abs.exists():
                    self.send_json({"success": False, "error": f"Destination '{new_rel}' already exists."}, 409)
                    return
                if old_abs.is_dir():
                    try:
                        new_abs.relative_to(old_abs)
                        self.send_json({"success": False, "error": "Cannot move a directory inside itself."}, 400)
                        return
                    except ValueError:
                        pass
                removed_index_paths = set()
                if old_abs.is_file():
                    removed_index_paths.add(old_rel)
                else:
                    prefix = old_rel + "/"
                    index_file = repo_dir / ".branchlite" / "index"
                    if index_file.exists():
                        for line in index_file.read_text(encoding="utf-8").splitlines():
                            parts = line.strip().split(" ", 1)
                            if len(parts) == 2 and parts[1].startswith(prefix):
                                removed_index_paths.add(parts[1])
                try:
                    new_abs.parent.mkdir(parents=True, exist_ok=True)
                    _safe_rename(old_abs, new_abs)
                except (PermissionError, OSError) as fs_err:
                    self.send_json({"success": False, "error": f"Failed to rename '{old_rel}': {fs_err}"}, 409)
                    return
                if removed_index_paths:
                    self._remove_from_index(repo_dir, removed_index_paths)

            if user and repo_info:
                db.touch_repository_updated(user["id"], repo_info["id"])

            self.send_json({
                "success": True,
                "old_path": old_rel,
                "new_path": new_rel,
                "message": f"Renamed '{old_rel}' to '{new_rel}'.",
                "status": self.get_repo_status(repo_dir, repo_info),
            })
            return

        elif path == "/api/file/delete":
            payload = self.read_json_body()
            try:
                repo_dir, repo_info, user = self.resolve_target_repo(payload=payload)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
                return
            except FileNotFoundError as fe:
                self.send_json({"success": False, "error": str(fe)}, 404)
                return
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
                return

            raw_path = (payload.get("path") or payload.get("file") or payload.get("filename") or payload.get("folder") or "")
            recursive = bool(payload.get("recursive", False))
            try:
                target_abs, rel_path = resolve_repo_relative_path(repo_dir, raw_path, allow_trailing_slash=True)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 400)
                return
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
                return

            with get_repo_lock(repo_dir):
                if not target_abs.exists():
                    self.send_json({"success": False, "error": f"'{rel_path}' not found."}, 404)
                    return
                if target_abs.is_file():
                    try:
                        _safe_unlink(target_abs)
                    except (PermissionError, OSError) as fs_err:
                        self.send_json({"success": False, "error": f"Failed to delete '{rel_path}': {fs_err}"}, 409)
                        return
                    self._remove_from_index(repo_dir, {rel_path})
                elif target_abs.is_dir():
                    has_children = any(target_abs.iterdir())
                    if has_children and not recursive:
                        self.send_json({"success": False, "error": f"Folder '{rel_path}' is not empty."}, 400)
                        return
                    for sub in list(target_abs.rglob("*")):
                        if sub.is_symlink():
                            self.send_json({"success": False, "error": "Symbolic links are not permitted."}, 400)
                            return
                    prefix = rel_path + "/"
                    removed_index = set()
                    index_file = repo_dir / ".branchlite" / "index"
                    if index_file.exists():
                        for line in index_file.read_text(encoding="utf-8").splitlines():
                            parts = line.strip().split(" ", 1)
                            if len(parts) == 2 and parts[1].startswith(prefix):
                                removed_index.add(parts[1])
                    try:
                        _safe_rmtree(target_abs)
                    except (PermissionError, OSError) as fs_err:
                        self.send_json({"success": False, "error": f"Failed to delete folder '{rel_path}': {fs_err}"}, 409)
                        return
                    if removed_index:
                        self._remove_from_index(repo_dir, removed_index)

            if user and repo_info:
                db.touch_repository_updated(user["id"], repo_info["id"])

            self.send_json({
                "success": True,
                "deleted": rel_path,
                "message": f"Deleted '{rel_path}' from workspace.",
                "status": self.get_repo_status(repo_dir, repo_info),
            })
            return

        elif path == "/api/stage_all":
            payload = self.read_json_body()
            try:
                repo_dir, repo_info, user = self.resolve_target_repo(payload=payload)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
                return
            except FileNotFoundError as fe:
                self.send_json({"success": False, "error": str(fe)}, 404)
                return
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
                return

            vcs_dir = repo_dir / ".branchlite"
            if not vcs_dir.exists():
                self.send_json({
                    "success": False,
                    "error": "Repository is not initialized yet. Run init first.",
                    "status": self.get_repo_status(repo_dir, repo_info),
                }, 400)
                return

            status_before = self.get_repo_status(repo_dir, repo_info)
            candidates = [
                item["file"]
                for item in status_before.get("workingFileDetails", [])
                if item.get("dirty")
            ]
            # Validate every file candidate before passing to branchlite.exe add
            safe_candidates = []
            for cand in candidates:
                try:
                    _, rel_p = resolve_repo_relative_path(repo_dir, cand)
                    safe_candidates.append(rel_p)
                except Exception:
                    continue

            if not safe_candidates:
                self.send_json({
                    "success": True,
                    "staged": [],
                    "message": "All workspace files are already staged or clean.",
                    "status": status_before,
                })
                return

            try:
                with get_repo_lock(repo_dir):
                    for idx_start in range(0, len(safe_candidates), 40):
                        batch = safe_candidates[idx_start:idx_start + 40]
                        proc = subprocess.run(
                            [str(BRANCHLITE_EXE), "add"] + batch,
                            cwd=str(repo_dir),
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            text=True,
                            timeout=10,
                        )
                        if proc.returncode != 0:
                            self.send_json({
                                "success": False,
                                "error": proc.stderr.strip() or proc.stdout.strip() or "Failed to stage files.",
                                "status": self.get_repo_status(repo_dir, repo_info),
                            }, 400)
                            return
                if user and repo_info:
                    db.touch_repository_updated(user["id"], repo_info["id"])
                self.send_json({
                    "success": True,
                    "staged": safe_candidates,
                    "message": f"Staged {len(safe_candidates)} file(s) using C++ engine.",
                    "status": self.get_repo_status(repo_dir, repo_info),
                })
            except subprocess.TimeoutExpired:
                self.send_json({"success": False, "error": "Staging timed out."}, 500)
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

        elif path == "/api/file/restore":
            payload = self.read_json_body()
            try:
                repo_dir, repo_info, user = self.resolve_target_repo(payload=payload)
            except PermissionError as pe:
                self.send_json({"success": False, "restored": False, "error": str(pe)}, 403)
                return
            except FileNotFoundError as fe:
                self.send_json({"success": False, "restored": False, "error": str(fe)}, 404)
                return
            except Exception as e:
                self.send_json({"success": False, "restored": False, "error": str(e)}, 400)
                return

            raw_path = (payload.get("path") or payload.get("file") or payload.get("filename") or "")
            raw_commit = (payload.get("commit_id") or payload.get("commit") or "HEAD")
            overwrite = bool(payload.get("overwrite", False))
            stage_requested = bool(payload.get("stage", False))

            try:
                target_path, rel_path = resolve_repo_relative_path(repo_dir, raw_path)
                cid_token = validate_commit_id(raw_commit, allow_head=True)
            except PermissionError as pe:
                self.send_json({"success": False, "restored": False, "error": str(pe)}, 400)
                return
            except Exception as e:
                self.send_json({"success": False, "restored": False, "error": str(e)}, 400)
                return

            vcs_dir = repo_dir / ".branchlite"
            if not vcs_dir.exists():
                self.send_json({"success": False, "restored": False, "error": "Repository is not initialized yet."}, 400)
                return

            with get_repo_lock(repo_dir):
                current_branch, branch_tips, _ = self._read_repo_vcs_refs(repo_dir)
                resolved_cid = branch_tips.get(current_branch, "") if cid_token == "HEAD" else cid_token
                if not resolved_cid:
                    self.send_json({"success": False, "restored": False, "error": "No commit found at HEAD."}, 404)
                    return

                commit_obj = self._load_commit_object(vcs_dir, resolved_cid)
                if not commit_obj:
                    self.send_json({"success": False, "restored": False, "error": f"Commit '{resolved_cid}' not found."}, 404)
                    return

                target_blob_hash = commit_obj["files_map"].get(rel_path)
                if not target_blob_hash:
                    self.send_json({
                        "success": False,
                        "restored": False,
                        "error": f"File '{rel_path}' did not exist in commit '{resolved_cid[:7]}'.",
                    }, 404)
                    return

                if not COMMIT_ID_RE.match(target_blob_hash):
                    self.send_json({"success": False, "restored": False, "error": "Invalid blob hash in commit."}, 400)
                    return

                objects_dir = (vcs_dir / "objects").resolve()
                blob_path = vcs_dir / "objects" / target_blob_hash
                if blob_path.is_symlink():
                    self.send_json({"success": False, "restored": False, "error": "Symbolic link object is not permitted."}, 400)
                    return
                try:
                    blob_resolved = blob_path.resolve()
                    blob_resolved.relative_to(objects_dir)
                except Exception:
                    self.send_json({"success": False, "restored": False, "error": "Invalid blob object path."}, 400)
                    return
                if not blob_resolved.exists() or not blob_resolved.is_file():
                    self.send_json({"success": False, "restored": False, "error": f"Blob object '{target_blob_hash}' missing."}, 404)
                    return

                if target_path.exists() and target_path.is_dir():
                    self.send_json({"success": False, "restored": False, "error": f"'{rel_path}' is a directory."}, 400)
                    return

                blob_bytes = blob_resolved.read_bytes()

                # Dirty-file overwrite protection against HEAD & staging index
                head_tip = branch_tips.get(current_branch, "")
                head_obj = self._load_commit_object(vcs_dir, head_tip) if head_tip else None
                head_map = head_obj["files_map"] if head_obj else {}
                staged_map = {}
                index_file = vcs_dir / "index"
                if index_file.exists():
                    for line in index_file.read_text(encoding="utf-8").splitlines():
                        parts = line.strip().split(" ", 1)
                        if len(parts) == 2:
                            staged_map[parts[1]] = parts[0]

                if target_path.exists() and target_path.is_file():
                    disk_hash = fnv1a64_bytes(target_path.read_bytes())
                    s_hash = staged_map.get(rel_path)
                    h_hash = head_map.get(rel_path)
                    if s_hash is not None:
                        w_status = "staged_modified" if disk_hash != s_hash else ("staged_new" if h_hash is None else "staged")
                        is_dirty = (disk_hash != s_hash) or (s_hash != h_hash)
                    else:
                        if h_hash is None:
                            w_status = "untracked"
                            is_dirty = True
                        elif disk_hash != h_hash:
                            w_status = "modified"
                            is_dirty = True
                        else:
                            w_status = "clean"
                            is_dirty = False

                    if is_dirty and disk_hash != target_blob_hash and not overwrite:
                        self.send_json({
                            "success": False,
                            "restored": False,
                            "conflict": "dirty_working_file",
                            "workingStatus": w_status,
                            "error": f"Working file '{rel_path}' has local changes ({w_status}). Pass overwrite=true to restore.",
                        }, 409)
                        return

                target_path.parent.mkdir(parents=True, exist_ok=True)
                target_path.write_bytes(blob_bytes)
                restored = True

                staged_ok = False
                stage_error = None
                if stage_requested:
                    try:
                        proc = subprocess.run(
                            [str(BRANCHLITE_EXE), "add", rel_path],
                            cwd=str(repo_dir),
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            text=True,
                            timeout=10,
                        )
                        if proc.returncode == 0:
                            staged_ok = True
                        else:
                            stage_error = (proc.stderr or proc.stdout or f"Stage failed with exit code {proc.returncode}").strip()
                    except subprocess.TimeoutExpired:
                        stage_error = "Staging restored file timed out after 10 seconds."
                    except Exception as se:
                        stage_error = str(se)

            if user and repo_info:
                db.touch_repository_updated(user["id"], repo_info["id"])

            self.send_json({
                "success": True,
                "restored": restored,
                "file": rel_path,
                "commit_id": resolved_cid,
                "blob_hash": target_blob_hash,
                "size": len(blob_bytes),
                "stage_requested": stage_requested,
                "staged": staged_ok,
                "stage_error": stage_error,
                "message": (
                    f"Restored '{rel_path}' from commit {resolved_cid[:7]}"
                    + (" and staged it." if staged_ok else (f" (staging failed: {stage_error})" if stage_requested and stage_error else "."))
                ),
                "status": self.get_repo_status(repo_dir, repo_info),
            })
            return

        elif path == "/api/branch/delete":
            payload = self.read_json_body()
            try:
                repo_dir, repo_info, user = self.resolve_target_repo(payload=payload)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
                return
            except FileNotFoundError as fe:
                self.send_json({"success": False, "error": str(fe)}, 404)
                return
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
                return

            raw_branch = (payload.get("branch") or payload.get("name") or "")
            force = bool(payload.get("force", False))
            try:
                safe_branch = validate_branch_name(raw_branch)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 400)
                return
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
                return

            if safe_branch == "main":
                self.send_json({"success": False, "error": "Cannot delete default branch 'main'."}, 400)
                return

            vcs_dir = repo_dir / ".branchlite"
            if not vcs_dir.exists():
                self.send_json({"success": False, "error": "Repository is not initialized yet."}, 400)
                return

            with get_repo_lock(repo_dir):
                current_branch, branch_tips, _ = self._read_repo_vcs_refs(repo_dir)
                if safe_branch == current_branch:
                    self.send_json({"success": False, "error": f"Cannot delete currently checked-out branch '{safe_branch}'."}, 400)
                    return

                branches_root = (vcs_dir / "branches").resolve()
                branch_path = vcs_dir / "branches" / safe_branch
                if branch_path.is_symlink():
                    self.send_json({"success": False, "error": "Symbolic link branch references are not permitted."}, 400)
                    return
                try:
                    resolved_branch = branch_path.resolve()
                except Exception:
                    self.send_json({"success": False, "error": "Invalid branch reference."}, 400)
                    return
                if resolved_branch.parent != branches_root:
                    self.send_json({"success": False, "error": "Branch path traversal detected."}, 400)
                    return
                if not branch_path.exists() or not branch_path.is_file():
                    self.send_json({"success": False, "error": f"Branch '{safe_branch}' does not exist."}, 404)
                    return

                target_tip = branch_path.read_text(encoding="utf-8").strip()
                head_tip = branch_tips.get(current_branch, "")
                if not target_tip or target_tip == "-":
                    is_merged = True
                elif not head_tip or head_tip == "-":
                    is_merged = False
                else:
                    head_ancestors, _ = self._collect_ancestors(vcs_dir, head_tip)
                    is_merged = (target_tip in head_ancestors)

                if not is_merged and not force:
                    self.send_json({
                        "success": False,
                        "merged": False,
                        "branch": safe_branch,
                        "error": f"Branch '{safe_branch}' has unmerged commits not in '{current_branch}'. Pass force=true to delete anyway.",
                    }, 409)
                    return

                # Unlink ONLY this branch reference; never touch commits, objects, or other branches
                branch_path.unlink()

            if user and repo_info:
                db.touch_repository_updated(user["id"], repo_info["id"])

            self.send_json({
                "success": True,
                "deleted": safe_branch,
                "was_merged": is_merged,
                "message": f"Deleted branch '{safe_branch}'.",
                "status": self.get_repo_status(repo_dir, repo_info),
            })
            return

        elif path == "/api/merge/preview":
            payload = self.read_json_body()
            try:
                repo_dir, repo_info, _ = self.resolve_target_repo(payload=payload)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
                return
            except FileNotFoundError as fe:
                self.send_json({"success": False, "error": str(fe)}, 404)
                return
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
                return

            raw_source = (payload.get("branch") or payload.get("source") or "")
            try:
                source_branch = validate_branch_name(raw_source)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 400)
                return
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
                return

            vcs_dir = repo_dir / ".branchlite"
            if not vcs_dir.exists():
                self.send_json({"success": False, "error": "Repository is not initialized yet."}, 400)
                return

            current_branch, branch_tips, _ = self._read_repo_vcs_refs(repo_dir)
            if source_branch not in branch_tips:
                self.send_json({"success": False, "error": f"Source branch '{source_branch}' does not exist."}, 404)
                return
            if source_branch == current_branch:
                self.send_json({"success": False, "error": "Cannot merge a branch into itself."}, 400)
                return

            cur_tip = branch_tips.get(current_branch, "")
            src_tip = branch_tips.get(source_branch, "")

            cur_obj = self._load_commit_object(vcs_dir, cur_tip) if (cur_tip and cur_tip != "-") else None
            src_obj = self._load_commit_object(vcs_dir, src_tip) if (src_tip and src_tip != "-") else None
            cur_map = cur_obj["files_map"] if cur_obj else {}
            src_map = src_obj["files_map"] if src_obj else {}

            staged_map = {}
            index_file = vcs_dir / "index"
            if index_file.exists():
                for line in index_file.read_text(encoding="utf-8").splitlines():
                    parts = line.strip().split(" ", 1)
                    if len(parts) == 2:
                        staged_map[parts[1]] = parts[0]

            scan = self._scan_repo_workspace(repo_dir, cur_map, staged_map)
            dirty_set = set()
            for item in scan.get("workingFileDetails", []):
                if item.get("dirty") or item.get("status") != "clean":
                    dirty_set.add(item["file"])
            for df in scan.get("deletedFiles", []):
                dirty_set.add(df)
            dirty_working_files = sorted(dirty_set)

            added_by_source = []
            modified_by_source = []
            deleted_by_source = []
            conflicting_files = []
            base_tip = ""
            resulting_files = dict(cur_map)

            if not src_tip or src_tip == "-" or cur_tip == src_tip:
                merge_status = "up_to_date"
            elif not cur_tip or cur_tip == "-":
                merge_status = "fast_forward"
                resulting_files = dict(src_map)
                added_by_source = sorted(src_map.keys())
            else:
                base_tip = self._find_common_ancestor(vcs_dir, cur_tip, src_tip)
                if base_tip == src_tip:
                    merge_status = "up_to_date"
                elif base_tip == cur_tip:
                    merge_status = "fast_forward"
                    resulting_files = dict(src_map)
                    for fname in sorted(set(cur_map.keys()) | set(src_map.keys())):
                        ch = cur_map.get(fname)
                        sh = src_map.get(fname)
                        if ch is None and sh is not None:
                            added_by_source.append(fname)
                        elif ch is not None and sh is None:
                            deleted_by_source.append(fname)
                        elif ch != sh:
                            modified_by_source.append(fname)
                else:
                    base_obj = self._load_commit_object(vcs_dir, base_tip) if base_tip else None
                    base_map = base_obj["files_map"] if base_obj else {}
                    all_files = sorted(set(base_map.keys()) | set(cur_map.keys()) | set(src_map.keys()))
                    resulting_files = {}
                    for fname in all_files:
                        bh = base_map.get(fname)
                        ch = cur_map.get(fname)
                        sh = src_map.get(fname)
                        if ch == sh:
                            if ch is not None:
                                resulting_files[fname] = ch
                        elif ch == bh:
                            if sh is not None:
                                resulting_files[fname] = sh
                                if bh is None:
                                    added_by_source.append(fname)
                                else:
                                    modified_by_source.append(fname)
                            else:
                                deleted_by_source.append(fname)
                        elif sh == bh:
                            if ch is not None:
                                resulting_files[fname] = ch
                        else:
                            if bh is None and ch is not None and sh is not None:
                                ctype = "add/add"
                            elif bh is not None and ch is None and sh is not None:
                                ctype = "delete/modify"
                            elif bh is not None and ch is not None and sh is None:
                                ctype = "modify/delete"
                            else:
                                ctype = "modify/modify"
                            conflicting_files.append({
                                "file": fname,
                                "conflictType": ctype,
                                "baseHash": bh or "",
                                "currentHash": ch or "",
                                "sourceHash": sh or "",
                            })
                            if sh is not None:
                                resulting_files[fname] = sh
                    merge_status = "conflicts_detected" if conflicting_files else "clean_merge"

            touched_by_merge = (
                set(resulting_files.keys())
                | set(added_by_source)
                | set(modified_by_source)
                | set(deleted_by_source)
                | {c["file"] for c in conflicting_files}
            )
            overwrite_risk_files = sorted(dirty_set & touched_by_merge)
            can_merge_safely = (len(conflicting_files) == 0 and len(overwrite_risk_files) == 0)

            self.send_json({
                "success": True,
                "currentBranch": current_branch,
                "sourceBranch": source_branch,
                "currentCommit": cur_tip,
                "sourceCommit": src_tip,
                "baseCommit": base_tip,
                "mergeStatus": merge_status,
                "canMergeSafely": can_merge_safely,
                "addedBySource": added_by_source,
                "modifiedBySource": modified_by_source,
                "deletedBySource": deleted_by_source,
                "conflictingFiles": conflicting_files,
                "dirtyWorkingFiles": dirty_working_files,
                "overwriteRiskFiles": overwrite_risk_files,
            })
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
            raw_target = payload.get("file")
            target_file = None
            if raw_target is not None and str(raw_target).strip() != "":
                try:
                    _, target_file = resolve_repo_relative_path(repo_dir, str(raw_target))
                except Exception as e:
                    self.send_json({"success": False, "error": str(e)}, 400)
                    return
            diff_data = self.compute_diff(sourceA, sourceB, target_file, repo_dir)
            self.send_json(diff_data)
            return

        elif path == "/api/execute":
            payload = self.read_json_body()
            try:
                repo_dir, repo_info, user = self.resolve_target_repo(payload=payload)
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

            sanitized_args = [cmd_name]
            if cmd_name == "add":
                for raw_arg in args[1:]:
                    a = str(raw_arg).strip()
                    if a == ".":
                        sanitized_args.append(".")
                    else:
                        try:
                            _, rel_arg = resolve_repo_relative_path(repo_dir, a)
                            sanitized_args.append(rel_arg)
                        except Exception as e:
                            self.send_json({
                                "returncode": 1,
                                "stdout": "",
                                "stderr": str(e),
                                "status": self.get_repo_status(repo_dir, repo_info)
                            }, 400)
                            return
            else:
                sanitized_args.extend(str(a) for a in args[1:])

            vcs_dir = repo_dir / ".branchlite"
            if cmd_name != "init" and (not vcs_dir.exists() or not vcs_dir.is_dir()):
                self.send_json({
                    "returncode": 1,
                    "stdout": "",
                    "stderr": "Repository is not initialized yet. Run init first.",
                    "status": self.get_repo_status(repo_dir, repo_info)
                }, 400)
                return

            cmd = [str(BRANCHLITE_EXE)] + sanitized_args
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
                    # Fallback when an ancestor dir (project root) has .branchlite/
                    # and C++ findRepositoryRoot() walked upward during `init`.
                    if cmd_name == "init" and not vcs_dir.exists() and "already exists" in (proc.stderr or "").lower():
                        (vcs_dir / "objects").mkdir(parents=True, exist_ok=True)
                        (vcs_dir / "commits").mkdir(parents=True, exist_ok=True)
                        (vcs_dir / "branches").mkdir(parents=True, exist_ok=True)
                        (vcs_dir / "HEAD").write_text("main\n", encoding="utf-8")
                        (vcs_dir / "branches" / "main").write_text("", encoding="utf-8")
                        (vcs_dir / "index").write_text("", encoding="utf-8")
                        if user and repo_info:
                            db.touch_repository_updated(user["id"], repo_info["id"])
                        self.send_json({
                            "returncode": 0,
                            "stdout": f"Initialized empty BranchLite repository in {vcs_dir.as_posix()}\n",
                            "stderr": "",
                            "status": self.get_repo_status(repo_dir, repo_info)
                        })
                        return
                if proc.returncode == 0 and user and repo_info:
                    db.touch_repository_updated(user["id"], repo_info["id"])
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
                db.touch_repository_updated(user["id"], repo["id"])
                repo = db.get_repository(repo["id"]) or repo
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
            token = payload.get("token") or self.get_auth_token()
            if token:
                db.logout_user(token)
            self.send_json({"success": True, "message": "Logged out."})
            return

        elif path == "/api/auth/profile":
            user = self.get_auth_user()
            if not user:
                self.send_json({"success": False, "error": "Unauthorized"}, 401)
                return
            payload = self.read_json_body()
            display_name = payload.get("display_name", "")
            avatar_color = payload.get("avatar_color")
            try:
                updated = db.update_user_profile(user["id"], display_name, avatar_color)
                self.send_json({"success": True, "user": updated, "message": "Profile updated successfully."})
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        elif path == "/api/auth/password":
            user = self.get_auth_user()
            if not user:
                self.send_json({"success": False, "error": "Unauthorized"}, 401)
                return
            payload = self.read_json_body()
            current_password = payload.get("current_password", "")
            new_password = payload.get("new_password", "")
            token = self.get_auth_token()
            try:
                res = db.change_user_password(user["id"], current_password, new_password, keep_token=token)
                self.send_json(res)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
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
                db.touch_repository_updated(user["id"], repo_info["id"])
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
                sdir = demo_manager.get_valid_session_dir(sid, touch=False)
                for p in list(sdir.rglob("*")):
                    try:
                        os.chmod(p, 0o777)
                    except Exception:
                        pass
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
                if demo_manager.is_valid_session_id(sid):
                    sdir = demo_manager._resolve_session_dir(sid)
                    if sdir.exists():
                        for p in list(sdir.rglob("*")):
                            try:
                                os.chmod(p, 0o777)
                            except Exception:
                                pass
                res = demo_manager.close_demo_session(sid)
                self.send_json(res)
            except PermissionError as pe:
                self.send_json({"success": False, "error": str(pe)}, 403)
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, 400)
            return

        self.send_error(404, "Endpoint not found")

    def _load_commit_object(self, vcs_dir: Path, commit_id: str):
        """Safely load and parse a commit object from .branchlite/commits/ (read-only)."""
        if not commit_id or commit_id == "-" or not COMMIT_ID_RE.match(commit_id):
            return None
        commits_root = (vcs_dir / "commits").resolve()
        commit_path = vcs_dir / "commits" / commit_id
        if commit_path.is_symlink():
            return None
        try:
            resolved = commit_path.resolve()
            if resolved.parent != commits_root:
                return None
        except Exception:
            return None
        if not resolved.exists() or not resolved.is_file():
            return None

        commit_data = {
            "id": commit_id,
            "parent": "-",
            "parent2": "",
            "time": "",
            "message": "",
            "files_map": {},
            "mtime": resolved.stat().st_mtime,
        }
        in_files = False
        for line in resolved.read_text(encoding="utf-8", errors="replace").splitlines():
            if in_files:
                parts = line.strip().split(" ", 1)
                if len(parts) == 2:
                    commit_data["files_map"][parts[1].replace("\\", "/")] = parts[0]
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
        return commit_data

    def _read_repo_vcs_refs(self, repo_dir: Path):
        """Read HEAD and branch reference tips safely (read-only)."""
        vcs_dir = repo_dir / ".branchlite"
        head_file = vcs_dir / "HEAD"
        current_branch = head_file.read_text(encoding="utf-8").strip() if head_file.exists() and not head_file.is_symlink() else "main"
        branch_tips = {}
        commit_to_branches = {}
        branches_dir = vcs_dir / "branches"
        if branches_dir.exists() and branches_dir.is_dir():
            for b in sorted(branches_dir.iterdir(), key=lambda item: item.name.lower()):
                if b.is_symlink() or not b.is_file():
                    continue
                tip = b.read_text(encoding="utf-8").strip()
                branch_tips[b.name] = tip
                if tip and tip != "-":
                    commit_to_branches.setdefault(tip, []).append(b.name)
        return current_branch, branch_tips, commit_to_branches

    def _collect_ancestors(self, vcs_dir: Path, start_commit_id: str, max_nodes: int = MAX_DAG_VISITED):
        """BFS ancestor collection with cycle and depth protection."""
        depths = {}
        ordered = []
        if not start_commit_id or start_commit_id == "-":
            return set(), depths
        queue = deque([(start_commit_id, 0)])
        while queue and len(depths) < max_nodes:
            cid, dist = queue.popleft()
            if not cid or cid == "-" or cid in depths:
                continue
            cobj = self._load_commit_object(vcs_dir, cid)
            if not cobj:
                continue
            depths[cid] = dist
            ordered.append(cid)
            for p_field in ("parent", "parent2"):
                pid = cobj.get(p_field, "")
                if pid and pid != "-" and pid not in depths:
                    queue.append((pid, dist + 1))
        return set(ordered), depths

    def _find_common_ancestor(self, vcs_dir: Path, commit_a: str, commit_b: str) -> str:
        """Find closest common ancestor commit ID across 2-parent DAG with cycle protection."""
        ancestors_a, _ = self._collect_ancestors(vcs_dir, commit_a)
        if not ancestors_a or not commit_b or commit_b == "-":
            return ""
        visited_b = set()
        queue = deque([commit_b])
        while queue and len(visited_b) < MAX_DAG_VISITED:
            cid = queue.popleft()
            if not cid or cid == "-" or cid in visited_b:
                continue
            if cid in ancestors_a:
                return cid
            cobj = self._load_commit_object(vcs_dir, cid)
            if not cobj:
                continue
            visited_b.add(cid)
            for p_field in ("parent", "parent2"):
                pid = cobj.get(p_field, "")
                if pid and pid != "-" and pid not in visited_b:
                    queue.append(pid)
        return ""

    def _remove_from_index(self, repo_dir: Path, rel_paths: set):
        index_file = repo_dir / ".branchlite" / "index"
        if index_file.exists() and rel_paths:
            lines = index_file.read_text(encoding="utf-8").splitlines()
            new_lines = []
            for l in lines:
                parts = l.strip().split(" ", 1)
                if len(parts) == 2 and parts[1] in rel_paths:
                    continue
                if l.strip():
                    new_lines.append(l)
            index_file.write_text("\n".join(new_lines) + ("\n" if new_lines else ""), encoding="utf-8")

    def _scan_repo_workspace(self, repo_dir: Path, head_map: dict, staged_map: dict) -> dict:
        """
        Recursively scan repo_dir safely (skipping symlinks, protected dirs, generated binaries).
        Computes per-file status against both index and HEAD and separates emptyFolders from trackedFolders.
        """
        working_files_data = {}
        disk_folders = set()
        non_empty_folders = set()

        def _walk(curr_dir: Path, rel_parts: tuple[str, ...]):
            try:
                entries = sorted(curr_dir.iterdir(), key=lambda p: p.name.lower())
            except Exception:
                return
            for entry in entries:
                if entry.is_symlink():
                    continue
                next_parts = rel_parts + (entry.name,)
                if is_excluded_rel_parts(next_parts):
                    continue
                # Also guard legacy root repo directory just in case
                if repo_dir.resolve() == REPO_DIR.resolve() and next_parts[0] in {"demo", "demo_branches", "include", "src", "gui", "ARCHITECTURE.png", ".gitignore"}:
                    continue
                rel_posix = "/".join(next_parts)
                if entry.is_dir():
                    disk_folders.add(rel_posix)
                    _walk(entry, next_parts)
                elif entry.is_file():
                    raw = entry.read_bytes()
                    working_files_data[rel_posix] = {
                        "size": len(raw),
                        "hash": fnv1a64_bytes(raw),
                    }
                    # Mark all ancestor folders as containing at least one file
                    for i in range(1, len(next_parts)):
                        non_empty_folders.add("/".join(next_parts[:i]))

        if repo_dir.exists():
            _walk(repo_dir, ())

        tracked_folders = set()
        for fpath in head_map.keys():
            parts = fpath.replace("\\", "/").split("/")
            for i in range(1, len(parts)):
                tracked_folders.add("/".join(parts[:i]))

        empty_folders = sorted(disk_folders - non_empty_folders)
        working_folders = sorted(disk_folders)
        sorted_tracked_folders = sorted(tracked_folders)

        working_files = sorted(working_files_data.keys())
        file_details = []
        file_statuses = {}
        deleted_files = []

        for f in working_files:
            info = working_files_data[f]
            w_hash = info["hash"]
            s_hash = staged_map.get(f)
            h_hash = head_map.get(f)
            is_staged = s_hash is not None
            in_head = h_hash is not None

            if is_staged:
                if w_hash != s_hash:
                    st_label = "staged_modified"
                elif not in_head:
                    st_label = "staged_new"
                else:
                    st_label = "staged"
            else:
                if not in_head:
                    st_label = "untracked"
                elif w_hash != h_hash:
                    st_label = "modified"
                else:
                    st_label = "clean"

            baseline = s_hash if is_staged else h_hash
            dirty = (w_hash != baseline)
            file_statuses[f] = st_label
            file_details.append({
                "file": f,
                "size": info["size"],
                "status": st_label,
                "staged": is_staged,
                "inHead": in_head,
                "dirty": dirty,
            })

        for f in sorted(set(head_map.keys()) | set(staged_map.keys())):
            if f not in working_files_data:
                deleted_files.append(f)
                file_statuses[f] = "deleted"

        return {
            "workingFiles": working_files,
            "workingFileDetails": file_details,
            "fileStatuses": file_statuses,
            "deletedFiles": deleted_files,
            "workingFolders": working_folders,
            "trackedFolders": sorted_tracked_folders,
            "emptyFolders": empty_folders,
        }

    def get_repo_status(self, repo_dir: Path, repo_info: dict = None):
        vcs_dir = repo_dir / ".branchlite"
        if not vcs_dir.exists():
            scan = self._scan_repo_workspace(repo_dir, {}, {})
            return {
                "initialized": False,
                "currentBranch": None,
                "branches": [],
                "commits": [],
                "stagedFiles": [],
                **scan,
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
        head_tip = ""
        if branches_dir.exists():
            for b in sorted(branches_dir.iterdir()):
                if b.is_file():
                    tip = b.read_text(encoding="utf-8").strip()
                    branches.append({"name": b.name, "tip": tip})
                    if b.name == current_branch:
                        head_tip = tip

        # Parse Commits
        commits_dir = vcs_dir / "commits"
        commits = []
        head_map = {}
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
                                if c.name == head_tip:
                                    head_map[parts[1]] = parts[0]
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
        staged_map = {}
        if index_file.exists():
            for line in index_file.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    parts = line.strip().split(" ", 1)
                    if len(parts) == 2:
                        staged.append({"hash": parts[0], "file": parts[1]})
                        staged_map[parts[1]] = parts[0]

        scan = self._scan_repo_workspace(repo_dir, head_map, staged_map)

        return {
            "initialized": True,
            "currentBranch": current_branch,
            "branches": branches,
            "commits": commits,
            "stagedFiles": staged,
            **scan,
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
            scan = self._scan_repo_workspace(repo_dir, {}, {})
            for detail in scan["workingFileDetails"]:
                files.append({"file": detail["file"], "hash": "working", "size": detail["size"]})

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
                            norm_target = filename.replace("\\", "/")
                            if len(parts) == 2 and parts[1] == norm_target:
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
            norm_target = filename.replace("\\", "/")
            if index_file.exists():
                for line in index_file.read_text(encoding="utf-8").splitlines():
                    parts = line.strip().split(" ", 1)
                    if len(parts) == 2 and parts[1] == norm_target:
                        blob_path = vcs_dir / "objects" / parts[0]
                        if blob_path.exists():
                            return self.read_file_safe(blob_path), parts[0]
            return None, None

        elif stype == "working":
            try:
                p, _ = resolve_repo_relative_path(repo_dir, filename)
            except Exception:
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
