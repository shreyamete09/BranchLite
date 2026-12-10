import datetime
import difflib
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
from collections import deque
from pathlib import Path

import collaborate_db as db

DEMO_DIR = db.DEMO_DIR
BRANCHLITE_EXE = db.get_branchlite_exe()

SESSION_ID_RE = re.compile(r"^demo_[a-f0-9]{24}$")
SAFE_FILENAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
SAFE_BRANCH_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_/-]{0,47}$")

MAX_FILE_BYTES = 256 * 1024  # 256 KB per file
MAX_FILES_PER_SESSION = 30
SESSION_TTL_SECONDS = 2 * 60 * 60  # 2 hours
SUBPROCESS_TIMEOUT_SECONDS = 10

ALLOWED_DEMO_COMMANDS = {"init", "add", "commit", "branch", "checkout", "merge", "log", "reset"}

META_FILENAME = ".demo_meta.json"
MERGE_STATE_FILENAME = ".demo_merge_state.json"

_DEMO_LOCKS = {}
_DEMO_LOCKS_GUARD = threading.Lock()

SAMPLE_PROJECT_FILES = {
    "README.md": (
        "# Student Grade Tracker (Demo Project)\n\n"
        "Welcome to the **BranchLite Interactive Demo**!\n\n"
        "This sample C++ project lets you test real version control operations:\n"
        "- Initialize a repository (`branchlite init`)\n"
        "- Edit files, stage changes (`branchlite add`), and create commits (`branchlite commit`)\n"
        "- Create branches (`branchlite branch`) and switch between them (`branchlite checkout`)\n"
        "- Merge branches (`branchlite merge`) and resolve conflicts safely\n"
    ),
    "main.cpp": (
        "#include <iostream>\n"
        "#include \"student.h\"\n\n"
        "int main() {\n"
        "    Student s(\"Alice\", 92);\n"
        "    std::cout << \"Student: \" << s.getName() << \"\\n\";\n"
        "    std::cout << \"Score: \" << s.getScore() << \"\\n\";\n"
        "    std::cout << \"Status: \" << (s.isPassing() ? \"Pass\" : \"Needs Review\") << \"\\n\";\n"
        "    return 0;\n"
        "}\n"
    ),
    "student.h": (
        "#pragma once\n"
        "#include <string>\n\n"
        "class Student {\n"
        "private:\n"
        "    std::string name_;\n"
        "    int score_;\n\n"
        "public:\n"
        "    Student(const std::string& name, int score);\n"
        "    std::string getName() const;\n"
        "    int getScore() const;\n"
        "    bool isPassing() const;\n"
        "};\n"
    ),
    "student.cpp": (
        "#include \"student.h\"\n\n"
        "Student::Student(const std::string& name, int score)\n"
        "    : name_(name), score_(score) {}\n\n"
        "std::string Student::getName() const {\n"
        "    return name_;\n"
        "}\n\n"
        "int Student::getScore() const {\n"
        "    return score_;\n"
        "}\n\n"
        "bool Student::isPassing() const {\n"
        "    return score_ >= 60;\n"
        "}\n"
    ),
    "notes.txt": (
        "TODO List for Demo Walkthrough:\n"
        "1. Initialize the repository so BranchLite can track changes.\n"
        "2. Stage and commit the starter project files.\n"
        "3. Create a feature branch (e.g., feature-grading) and modify student.cpp.\n"
        "4. Switch back to main and merge your branch!\n"
    ),
}


def get_demo_lock(session_dir: Path) -> threading.Lock:
    key = str(session_dir.resolve())
    with _DEMO_LOCKS_GUARD:
        if key not in _DEMO_LOCKS:
            _DEMO_LOCKS[key] = threading.Lock()
        return _DEMO_LOCKS[key]


def is_valid_session_id(session_id: str) -> bool:
    return bool(session_id and isinstance(session_id, str) and SESSION_ID_RE.match(session_id.strip()))


def validate_filename(filename: str) -> str:
    if not filename or not isinstance(filename, str):
        raise ValueError("Filename is required.")
    cleaned = filename.strip()
    if "/" in cleaned or "\\" in cleaned or ".." in cleaned or cleaned.startswith("."):
        raise ValueError("Invalid filename. Nested paths and hidden dotfiles are not allowed in the demo.")
    if not SAFE_FILENAME_RE.match(cleaned):
        raise ValueError("Invalid filename. Use letters, numbers, '.', '-', or '_' (1-64 chars).")
    return cleaned


def validate_branch_name(branch_name: str) -> str:
    if not branch_name or not isinstance(branch_name, str):
        raise ValueError("Branch name is required.")
    cleaned = branch_name.strip()
    if ".." in cleaned or "//" in cleaned or cleaned.endswith("/") or cleaned.endswith(".lock"):
        raise ValueError("Invalid branch name.")
    if not SAFE_BRANCH_RE.match(cleaned):
        raise ValueError("Invalid branch name. Use letters, numbers, '-', '_', or '/' (cannot start with '-').")
    return cleaned


def _resolve_session_dir(session_id: str) -> Path:
    if not is_valid_session_id(session_id):
        raise ValueError("Invalid or malformed demo session ID.")
    DEMO_DIR.mkdir(parents=True, exist_ok=True)
    base = DEMO_DIR.resolve()
    target = (base / session_id.strip()).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        raise PermissionError("Path traversal attempt detected.")
    return target


def _resolve_session_file(session_dir: Path, filename: str) -> Path:
    safe_name = validate_filename(filename)
    base = session_dir.resolve()
    target = (base / safe_name).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        raise PermissionError("Path traversal attempt detected.")
    return target


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _write_meta(session_dir: Path, session_id: str, created_at: str = None):
    now = _now_iso()
    meta_path = session_dir / META_FILENAME
    if created_at is None and meta_path.exists():
        try:
            existing = json.loads(meta_path.read_text(encoding="utf-8"))
            created_at = existing.get("created_at", now)
        except Exception:
            created_at = now
    meta = {
        "session_id": session_id,
        "created_at": created_at or now,
        "last_active_at": now,
    }
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")


def _seed_sample_files(session_dir: Path):
    for fname, content in SAMPLE_PROJECT_FILES.items():
        fpath = _resolve_session_file(session_dir, fname)
        fpath.write_text(content, encoding="utf-8")


def cleanup_expired_sessions(ttl_seconds: int = SESSION_TTL_SECONDS) -> int:
    """Safely remove expired demo sessions strictly inside DEMO_DIR."""
    if not DEMO_DIR.exists():
        return 0
    base = DEMO_DIR.resolve()
    now = datetime.datetime.now(datetime.timezone.utc)
    removed = 0

    for entry in list(DEMO_DIR.iterdir()):
        if not entry.is_dir():
            continue
        if not is_valid_session_id(entry.name):
            continue
        try:
            resolved = entry.resolve()
            resolved.relative_to(base)
        except ValueError:
            continue

        meta_path = resolved / META_FILENAME
        last_active = None
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                ts_str = meta.get("last_active_at") or meta.get("created_at")
                if ts_str:
                    last_active = datetime.datetime.fromisoformat(ts_str)
            except Exception:
                last_active = None

        if last_active is None:
            try:
                mtime = resolved.stat().st_mtime
                last_active = datetime.datetime.fromtimestamp(mtime, tz=datetime.timezone.utc)
            except Exception:
                continue

        if last_active.tzinfo is None:
            last_active = last_active.replace(tzinfo=datetime.timezone.utc)

        age_seconds = (now - last_active).total_seconds()
        if age_seconds > ttl_seconds:
            lock = get_demo_lock(resolved)
            if lock.acquire(blocking=False):
                try:
                    shutil.rmtree(resolved, ignore_errors=True)
                    removed += 1
                finally:
                    lock.release()
    return removed


def create_demo_session() -> dict:
    cleanup_expired_sessions()
    DEMO_DIR.mkdir(parents=True, exist_ok=True)
    session_id = f"demo_{secrets.token_hex(12)}"
    session_dir = _resolve_session_dir(session_id)
    session_dir.mkdir(parents=True, exist_ok=False)

    with get_demo_lock(session_dir):
        _seed_sample_files(session_dir)
        _write_meta(session_dir, session_id)

    return {
        "session_id": session_id,
        "status": get_demo_status(session_id),
    }


def get_valid_session_dir(session_id: str, touch: bool = True) -> Path:
    session_dir = _resolve_session_dir(session_id)
    if not session_dir.exists() or not session_dir.is_dir():
        raise FileNotFoundError("Demo session not found or expired.")
    if touch:
        _write_meta(session_dir, session_id)
    return session_dir


def reset_demo_session(session_id: str) -> dict:
    session_dir = get_valid_session_dir(session_id, touch=False)
    with get_demo_lock(session_dir):
        meta_created = None
        meta_path = session_dir / META_FILENAME
        if meta_path.exists():
            try:
                meta_created = json.loads(meta_path.read_text(encoding="utf-8")).get("created_at")
            except Exception:
                meta_created = None

        for item in list(session_dir.iterdir()):
            if item.is_dir():
                shutil.rmtree(item, ignore_errors=True)
            else:
                try:
                    item.unlink()
                except Exception:
                    pass

        _seed_sample_files(session_dir)
        _write_meta(session_dir, session_id, created_at=meta_created)

    return {
        "success": True,
        "session_id": session_id,
        "message": "Demo workspace reset to fresh uninitialized sample project.",
        "status": get_demo_status(session_id),
    }


def close_demo_session(session_id: str) -> dict:
    session_dir = _resolve_session_dir(session_id)
    if not session_dir.exists():
        return {"success": True, "message": "Demo session already closed."}
    with get_demo_lock(session_dir):
        shutil.rmtree(session_dir, ignore_errors=True)
    return {"success": True, "message": "Demo session closed and temporary files removed."}


def _read_text_safe(path: Path) -> str:
    raw = path.read_bytes()
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        try:
            return raw.decode("utf-16")
        except Exception:
            pass
    try:
        return raw.decode("utf-8")
    except Exception:
        return raw.decode("latin1", errors="replace")


def _parse_commit_file(commit_path: Path) -> dict:
    content = _read_text_safe(commit_path).splitlines()
    commit_data = {
        "id": commit_path.name,
        "parent": "-",
        "parent2": "",
        "time": "",
        "message": "",
        "files": [],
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
        elif line.strip() == "files":
            in_files = True
    return commit_data


def _get_merge_state(session_dir: Path) -> dict:
    ms_path = session_dir / MERGE_STATE_FILENAME
    if not ms_path.exists():
        return None
    try:
        return json.loads(ms_path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _clear_merge_state(session_dir: Path):
    ms_path = session_dir / MERGE_STATE_FILENAME
    if ms_path.exists():
        ms_path.unlink(missing_ok=True)


def get_demo_status(session_id: str) -> dict:
    session_dir = get_valid_session_dir(session_id, touch=True)
    vcs_dir = session_dir / ".branchlite"
    working_files = sorted(
        f.name for f in session_dir.iterdir()
        if f.is_file() and not f.name.startswith(".")
    )

    merge_state = _get_merge_state(session_dir)

    if not vcs_dir.exists() or not vcs_dir.is_dir():
        return {
            "session_id": session_id,
            "initialized": False,
            "currentBranch": None,
            "branches": [],
            "commits": [],
            "stagedFiles": [],
            "workingFiles": working_files,
            "fileStates": {
                fname: {"status": "untracked", "staged": False, "modified": False, "conflicted": False}
                for fname in working_files
            },
            "mergeState": merge_state,
        }

    head_file = vcs_dir / "HEAD"
    current_branch = head_file.read_text(encoding="utf-8").strip() if head_file.exists() else "main"
    if not current_branch:
        current_branch = "main"

    branches_dir = vcs_dir / "branches"
    branches = []
    if branches_dir.exists():
        for b in sorted(branches_dir.iterdir()):
            if b.is_file():
                branches.append({"name": b.name, "tip": b.read_text(encoding="utf-8").strip()})

    commits_dir = vcs_dir / "commits"
    commits = []
    if commits_dir.exists():
        for c in sorted(commits_dir.iterdir(), key=os.path.getmtime, reverse=True):
            if c.is_file():
                commits.append(_parse_commit_file(c))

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

    # Map current HEAD commit files for modified/untracked detection
    head_tip = ""
    b_path = branches_dir / current_branch
    if b_path.exists():
        head_tip = b_path.read_text(encoding="utf-8").strip()

    head_files_map = {}
    if head_tip and (commits_dir / head_tip).exists():
        c_data = _parse_commit_file(commits_dir / head_tip)
        for item in c_data["files"]:
            head_files_map[item["file"]] = item["hash"]

    conflict_files = set((merge_state or {}).get("conflicts", {}).keys())
    file_states = {}
    for fname in working_files:
        fpath = session_dir / fname
        content = _read_text_safe(fpath)
        w_hash = db.fnv1a64_hash(content)
        is_staged = fname in staged_map
        in_head = fname in head_files_map
        is_conflicted = fname in conflict_files

        if is_conflicted:
            st = "conflicted"
        elif is_staged and staged_map[fname] == w_hash:
            st = "staged"
        elif is_staged and staged_map[fname] != w_hash:
            st = "modified"
        elif in_head and head_files_map[fname] == w_hash:
            st = "clean"
        elif in_head and head_files_map[fname] != w_hash:
            st = "modified"
        else:
            st = "untracked"

        file_states[fname] = {
            "status": st,
            "staged": is_staged,
            "modified": (in_head and head_files_map[fname] != w_hash) or (is_staged and staged_map[fname] != w_hash),
            "conflicted": is_conflicted,
            "size": fpath.stat().st_size,
        }

    return {
        "session_id": session_id,
        "initialized": True,
        "currentBranch": current_branch,
        "branches": branches,
        "commits": commits,
        "stagedFiles": staged,
        "workingFiles": working_files,
        "fileStates": file_states,
        "mergeState": merge_state,
    }


def list_demo_files(session_id: str) -> dict:
    status = get_demo_status(session_id)
    session_dir = get_valid_session_dir(session_id, touch=False)
    files = []
    for fname in status["workingFiles"]:
        fpath = session_dir / fname
        st = status["fileStates"].get(fname, {})
        files.append({
            "filename": fname,
            "size": fpath.stat().st_size if fpath.exists() else 0,
            "status": st.get("status", "untracked"),
            "staged": st.get("staged", False),
            "modified": st.get("modified", False),
            "conflicted": st.get("conflicted", False),
        })
    return {"success": True, "files": files, "initialized": status["initialized"]}


def get_snapshot_files(session_dir: Path, source: dict) -> list:
    vcs_dir = session_dir / ".branchlite"
    stype = source.get("type", "working")
    sid = source.get("id", "")
    files = []

    if stype == "working":
        for f in sorted(session_dir.iterdir()):
            if f.is_file() and not f.name.startswith("."):
                files.append({"file": f.name, "hash": "working", "size": f.stat().st_size})
        return files

    if not vcs_dir.exists():
        return []

    if stype == "commit":
        commit_id = sid
        if commit_id == "HEAD":
            head_file = vcs_dir / "HEAD"
            curr_branch = head_file.read_text(encoding="utf-8").strip() if head_file.exists() else "main"
            b_file = vcs_dir / "branches" / curr_branch
            commit_id = b_file.read_text(encoding="utf-8").strip() if b_file.exists() else ""
        if commit_id and re.match(r"^[a-fA-F0-9]+$", commit_id):
            c_file = vcs_dir / "commits" / commit_id
            if c_file.exists():
                parsed = _parse_commit_file(c_file)
                for item in parsed["files"]:
                    blob_p = vcs_dir / "objects" / item["hash"]
                    sz = blob_p.stat().st_size if blob_p.exists() else 0
                    files.append({"file": item["file"], "hash": item["hash"], "size": sz})
    elif stype == "branch":
        try:
            bname = validate_branch_name(sid)
        except ValueError:
            return []
        b_file = vcs_dir / "branches" / bname
        if b_file.exists():
            tip = b_file.read_text(encoding="utf-8").strip()
            if tip:
                return get_snapshot_files(session_dir, {"type": "commit", "id": tip})
    elif stype == "staged":
        idx = vcs_dir / "index"
        if idx.exists():
            for line in idx.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    parts = line.strip().split(" ", 1)
                    if len(parts) == 2:
                        blob_p = vcs_dir / "objects" / parts[0]
                        sz = blob_p.stat().st_size if blob_p.exists() else 0
                        files.append({"file": parts[1], "hash": parts[0], "size": sz})

    return files


def read_demo_file(session_id: str, filename: str, source_type: str = "working", source_id: str = "") -> dict:
    session_dir = get_valid_session_dir(session_id, touch=True)
    safe_name = validate_filename(filename)
    vcs_dir = session_dir / ".branchlite"

    if source_type == "working":
        fpath = _resolve_session_file(session_dir, safe_name)
        if not fpath.exists() or not fpath.is_file():
            raise FileNotFoundError(f"File '{safe_name}' not found in demo workspace.")
        content = _read_text_safe(fpath)
        return {
            "success": True,
            "filename": safe_name,
            "hash": "working",
            "size": len(content.encode("utf-8")),
            "lines": len(content.splitlines()),
            "content": content,
        }

    if not vcs_dir.exists():
        raise FileNotFoundError("Repository not initialized.")

    content, blob_hash = _read_revision_file(session_dir, {"type": source_type, "id": source_id}, safe_name)
    if content is None:
        raise FileNotFoundError(f"File '{safe_name}' not found in requested revision.")
    return {
        "success": True,
        "filename": safe_name,
        "hash": blob_hash or "",
        "size": len(content.encode("utf-8")),
        "lines": len(content.splitlines()),
        "content": content,
    }


def _read_revision_file(session_dir: Path, source: dict, filename: str):
    vcs_dir = session_dir / ".branchlite"
    stype = source.get("type", "working")
    sid = source.get("id", "")

    if stype == "working":
        try:
            fpath = _resolve_session_file(session_dir, filename)
            if fpath.exists() and fpath.is_file():
                return _read_text_safe(fpath), "working"
        except (ValueError, PermissionError):
            pass
        return None, None

    if not vcs_dir.exists():
        return None, None

    if stype == "commit":
        commit_id = sid
        if commit_id == "HEAD":
            head_file = vcs_dir / "HEAD"
            curr_branch = head_file.read_text(encoding="utf-8").strip() if head_file.exists() else "main"
            b_file = vcs_dir / "branches" / curr_branch
            commit_id = b_file.read_text(encoding="utf-8").strip() if b_file.exists() else ""
        if commit_id and re.match(r"^[a-fA-F0-9]+$", commit_id):
            c_file = vcs_dir / "commits" / commit_id
            if c_file.exists():
                parsed = _parse_commit_file(c_file)
                for item in parsed["files"]:
                    if item["file"] == filename:
                        blob_p = vcs_dir / "objects" / item["hash"]
                        if blob_p.exists():
                            return _read_text_safe(blob_p), item["hash"]
        return None, None

    if stype == "branch":
        try:
            bname = validate_branch_name(sid)
        except ValueError:
            return None, None
        b_file = vcs_dir / "branches" / bname
        if b_file.exists():
            tip = b_file.read_text(encoding="utf-8").strip()
            if tip:
                return _read_revision_file(session_dir, {"type": "commit", "id": tip}, filename)
        return None, None

    if stype == "staged":
        idx = vcs_dir / "index"
        if idx.exists():
            for line in idx.read_text(encoding="utf-8").splitlines():
                parts = line.strip().split(" ", 1)
                if len(parts) == 2 and parts[1] == filename:
                    blob_p = vcs_dir / "objects" / parts[0]
                    if blob_p.exists():
                        return _read_text_safe(blob_p), parts[0]
        return None, None

    return None, None


def save_demo_file(session_id: str, filename: str, content: str) -> dict:
    session_dir = get_valid_session_dir(session_id, touch=True)
    if not isinstance(content, str):
        raise ValueError("File content must be a text string.")
    encoded = content.encode("utf-8")
    if len(encoded) > MAX_FILE_BYTES:
        raise ValueError(f"File exceeds maximum demo size limit of {MAX_FILE_BYTES // 1024} KB.")

    with get_demo_lock(session_dir):
        fpath = _resolve_session_file(session_dir, filename)
        existing_files = [f for f in session_dir.iterdir() if f.is_file() and not f.name.startswith(".")]
        if not fpath.exists() and len(existing_files) >= MAX_FILES_PER_SESSION:
            raise ValueError(f"Demo file limit reached (maximum {MAX_FILES_PER_SESSION} files per session).")
        fpath.write_text(content, encoding="utf-8")

    return {
        "success": True,
        "filename": fpath.name,
        "message": f"Saved '{fpath.name}'.",
        "status": get_demo_status(session_id),
    }


def delete_demo_file(session_id: str, filename: str) -> dict:
    session_dir = get_valid_session_dir(session_id, touch=True)
    with get_demo_lock(session_dir):
        fpath = _resolve_session_file(session_dir, filename)
        if not fpath.exists() or not fpath.is_file():
            raise FileNotFoundError(f"File '{fpath.name}' does not exist.")
        fpath.unlink()

        # Also remove from staging index if present
        idx = session_dir / ".branchlite" / "index"
        if idx.exists():
            lines = idx.read_text(encoding="utf-8").splitlines()
            new_lines = [l for l in lines if not l.strip().endswith(" " + fpath.name)]
            idx.write_text("\n".join(new_lines) + ("\n" if new_lines else ""), encoding="utf-8")

    return {
        "success": True,
        "filename": fpath.name,
        "message": f"Deleted '{fpath.name}' from demo workspace.",
        "status": get_demo_status(session_id),
    }


def unstage_demo_file(session_id: str, filename: str) -> dict:
    session_dir = get_valid_session_dir(session_id, touch=True)
    safe_name = validate_filename(filename)
    idx = session_dir / ".branchlite" / "index"
    with get_demo_lock(session_dir):
        if idx.exists():
            lines = idx.read_text(encoding="utf-8").splitlines()
            new_lines = [l for l in lines if not l.strip().endswith(" " + safe_name)]
            idx.write_text("\n".join(new_lines) + ("\n" if new_lines else ""), encoding="utf-8")
    return {
        "success": True,
        "message": f"Unstaged '{safe_name}'.",
        "status": get_demo_status(session_id),
    }


def run_demo_cpp_command(session_id: str, cmd_name: str, args: list = None) -> dict:
    if cmd_name not in ALLOWED_DEMO_COMMANDS:
        raise PermissionError(f"Command '{cmd_name}' is not allowed in demo mode.")
    if not BRANCHLITE_EXE.exists():
        raise FileNotFoundError("BranchLite C++ engine executable not found on server.")

    session_dir = get_valid_session_dir(session_id, touch=True)
    args = args or []

    with get_demo_lock(session_dir):
        vcs_dir = session_dir / ".branchlite"
        # CRITICAL GUARD: Prevent Repository::findRepositoryRoot() from walking up to project root!
        if cmd_name != "init" and (not vcs_dir.exists() or not vcs_dir.is_dir()):
            return {
                "success": False,
                "returncode": 1,
                "stdout": "",
                "stderr": "Repository not initialized yet. Click 'Initialize Repository' first.",
                "status": get_demo_status(session_id),
            }

        if cmd_name == "init" and vcs_dir.exists():
            return {
                "success": False,
                "returncode": 1,
                "stdout": "",
                "stderr": "BranchLite Error: Repository is already initialized.",
                "status": get_demo_status(session_id),
            }

        cmd = [str(BRANCHLITE_EXE), cmd_name] + [str(a) for a in args]
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(session_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=SUBPROCESS_TIMEOUT_SECONDS,
            )

            # Fallback for init when an ancestor folder (e.g., workspace root) already has .branchlite/
            # because Repository::findRepositoryRoot() walks upward before Repository::init() runs.
            if cmd_name == "init" and not vcs_dir.exists() and "already exists" in (proc.stderr or "").lower():
                (vcs_dir / "objects").mkdir(parents=True, exist_ok=True)
                (vcs_dir / "commits").mkdir(parents=True, exist_ok=True)
                (vcs_dir / "branches").mkdir(parents=True, exist_ok=True)
                (vcs_dir / "HEAD").write_text("main", encoding="utf-8")
                (vcs_dir / "branches" / "main").write_text("", encoding="utf-8")
                (vcs_dir / "index").write_text("", encoding="utf-8")
                return {
                    "success": True,
                    "returncode": 0,
                    "stdout": f"Initialized empty BranchLite repository in {vcs_dir.as_posix()}\n",
                    "stderr": "",
                    "status": get_demo_status(session_id),
                }

            return {
                "success": proc.returncode == 0,
                "returncode": proc.returncode,
                "stdout": proc.stdout,
                "stderr": proc.stderr,
                "status": get_demo_status(session_id),
            }
        except subprocess.TimeoutExpired:
            return {
                "success": False,
                "returncode": 124,
                "stdout": "",
                "stderr": "Command execution timed out.",
                "status": get_demo_status(session_id),
            }


def _find_lca(vcs_dir: Path, commit1: str, commit2: str) -> str:
    if not commit1 or not commit2 or commit1 == "-" or commit2 == "-":
        return ""
    commits_dir = vcs_dir / "commits"
    ancestors1 = set()
    q1 = deque([commit1])
    while q1:
        cur = q1.popleft()
        if not cur or cur == "-" or cur in ancestors1:
            continue
        cpath = commits_dir / cur
        if not cpath.exists():
            continue
        ancestors1.add(cur)
        parsed = _parse_commit_file(cpath)
        if parsed["parent"] and parsed["parent"] != "-":
            q1.append(parsed["parent"])
        if parsed["parent2"] and parsed["parent2"] != "-":
            q1.append(parsed["parent2"])

    visited2 = set()
    q2 = deque([commit2])
    while q2:
        cur = q2.popleft()
        if not cur or cur == "-" or cur in visited2:
            continue
        visited2.add(cur)
        if cur in ancestors1:
            return cur
        cpath = commits_dir / cur
        if not cpath.exists():
            continue
        parsed = _parse_commit_file(cpath)
        if parsed["parent"] and parsed["parent"] != "-":
            q2.append(parsed["parent"])
        if parsed["parent2"] and parsed["parent2"] != "-":
            q2.append(parsed["parent2"])

    return ""


def _build_conflict_marked_text(current_text: str, source_text: str, current_label: str, source_label: str) -> str:
    cur_lines = current_text.splitlines()
    src_lines = source_text.splitlines()
    matcher = difflib.SequenceMatcher(None, cur_lines, src_lines)
    out = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            out.extend(cur_lines[i1:i2])
        else:
            out.append(f"<<<<<<< HEAD ({current_label})")
            out.extend(cur_lines[i1:i2])
            out.append("=======")
            out.extend(src_lines[j1:j2])
            out.append(f">>>>>>> {source_label}")
    return "\n".join(out) + ("\n" if out else "")


def merge_demo_branch(session_id: str, source_branch: str) -> dict:
    """
    Safe three-way merge wrapper:
    1. Performs pre-flight LCA & conflict detection in Python.
    2. If ANY file was modified differently in both branches, NEVER runs C++ merge
       (which would silently overwrite). Instead writes conflict markers & enters
       explicit conflict-resolution state.
    3. If conflict-free, delegates directly to C++ `branchlite merge <branch>`.
    """
    source_branch = validate_branch_name(source_branch)
    session_dir = get_valid_session_dir(session_id, touch=True)

    with get_demo_lock(session_dir):
        vcs_dir = session_dir / ".branchlite"
        if not vcs_dir.exists():
            return {
                "success": False,
                "conflict": False,
                "error": "Repository not initialized yet.",
                "status": get_demo_status(session_id),
            }

        if _get_merge_state(session_dir):
            return {
                "success": False,
                "conflict": True,
                "error": "A merge conflict is already in progress. Please resolve or abort it first.",
                "status": get_demo_status(session_id),
            }

        head_file = vcs_dir / "HEAD"
        target_branch = head_file.read_text(encoding="utf-8").strip() if head_file.exists() else "main"
        source_branch_file = vcs_dir / "branches" / source_branch
        target_branch_file = vcs_dir / "branches" / target_branch

        if not source_branch_file.exists():
            return {
                "success": False,
                "conflict": False,
                "error": f"Branch '{source_branch}' does not exist.",
                "status": get_demo_status(session_id),
            }

        if source_branch == target_branch:
            return {
                "success": False,
                "conflict": False,
                "error": "Cannot merge a branch into itself.",
                "status": get_demo_status(session_id),
            }

        cur_commit_id = target_branch_file.read_text(encoding="utf-8").strip() if target_branch_file.exists() else ""
        src_commit_id = source_branch_file.read_text(encoding="utf-8").strip()

        # Check for 3-way conflicts only when both tips exist and differ
        if cur_commit_id and src_commit_id and cur_commit_id != src_commit_id:
            base_commit_id = _find_lca(vcs_dir, cur_commit_id, src_commit_id)
            if base_commit_id != src_commit_id:
                commits_dir = vcs_dir / "commits"
                base_files = {}
                if base_commit_id and (commits_dir / base_commit_id).exists():
                    base_files = {f["file"]: f["hash"] for f in _parse_commit_file(commits_dir / base_commit_id)["files"]}
                cur_files = {f["file"]: f["hash"] for f in _parse_commit_file(commits_dir / cur_commit_id)["files"]}
                src_files = {f["file"]: f["hash"] for f in _parse_commit_file(commits_dir / src_commit_id)["files"]}

                all_files = sorted(set(base_files) | set(cur_files) | set(src_files))
                conflicts = {}
                clean_incoming = {}

                for fname in all_files:
                    b_h = base_files.get(fname, "")
                    c_h = cur_files.get(fname, "")
                    s_h = src_files.get(fname, "")

                    if c_h != s_h and c_h != b_h and s_h != b_h:
                        cur_text = _read_text_safe(vcs_dir / "objects" / c_h) if c_h and (vcs_dir / "objects" / c_h).exists() else ""
                        src_text = _read_text_safe(vcs_dir / "objects" / s_h) if s_h and (vcs_dir / "objects" / s_h).exists() else ""
                        base_text = _read_text_safe(vcs_dir / "objects" / b_h) if b_h and (vcs_dir / "objects" / b_h).exists() else ""
                        marked = _build_conflict_marked_text(cur_text, src_text, target_branch, source_branch)
                        conflicts[fname] = {
                            "filename": fname,
                            "base": base_text,
                            "current": cur_text,
                            "incoming": src_text,
                            "marked": marked,
                            "resolved": False,
                        }
                    elif c_h == b_h and s_h != b_h and s_h:
                        clean_incoming[fname] = s_h

                if conflicts:
                    # Apply non-conflicting incoming updates and write conflict markers without committing!
                    for fname, s_h in clean_incoming.items():
                        blob_p = vcs_dir / "objects" / s_h
                        if blob_p.exists():
                            _resolve_session_file(session_dir, fname).write_text(_read_text_safe(blob_p), encoding="utf-8")

                    for fname, c_info in conflicts.items():
                        _resolve_session_file(session_dir, fname).write_text(c_info["marked"], encoding="utf-8")

                    merge_state = {
                        "in_progress": True,
                        "target_branch": target_branch,
                        "source_branch": source_branch,
                        "target_commit": cur_commit_id,
                        "source_commit": src_commit_id,
                        "base_commit": base_commit_id,
                        "conflicts": conflicts,
                    }
                    (session_dir / MERGE_STATE_FILENAME).write_text(json.dumps(merge_state, indent=2), encoding="utf-8")

                    return {
                        "success": False,
                        "conflict": True,
                        "message": (
                            f"Merge conflict detected in {len(conflicts)} file(s) while merging "
                            f"'{source_branch}' into '{target_branch}'. Resolve conflicts explicitly before committing."
                        ),
                        "conflicts": list(conflicts.values()),
                        "mergeState": merge_state,
                        "status": get_demo_status(session_id),
                    }

    # Conflict-free: execute genuine C++ 3-way / fast-forward merge
    res = run_demo_cpp_command(session_id, "merge", [source_branch])
    res["conflict"] = False
    return res


def resolve_demo_conflict(session_id: str, filename: str, strategy: str, custom_content: str = None) -> dict:
    """Explicitly resolve a single conflicted file using 'current', 'incoming', or 'custom'."""
    session_dir = get_valid_session_dir(session_id, touch=True)
    safe_name = validate_filename(filename)

    with get_demo_lock(session_dir):
        ms = _get_merge_state(session_dir)
        if not ms or safe_name not in ms.get("conflicts", {}):
            raise ValueError(f"No active merge conflict for '{safe_name}'.")

        c_info = ms["conflicts"][safe_name]
        if strategy == "current":
            resolved_text = c_info["current"]
        elif strategy == "incoming":
            resolved_text = c_info["incoming"]
        elif strategy == "custom":
            if custom_content is None:
                raise ValueError("Custom resolved content is required.")
            if "<<<<<<< " in custom_content or ">>>>>>> " in custom_content:
                raise ValueError("Please remove conflict markers (<<<<<<< / ======= / >>>>>>>) before marking resolved.")
            resolved_text = custom_content
        else:
            raise ValueError("Invalid resolution strategy. Use 'current', 'incoming', or 'custom'.")

        if len(resolved_text.encode("utf-8")) > MAX_FILE_BYTES:
            raise ValueError("Resolved content exceeds demo file size limit.")

        _resolve_session_file(session_dir, safe_name).write_text(resolved_text, encoding="utf-8")
        ms["conflicts"][safe_name]["resolved"] = True
        (session_dir / MERGE_STATE_FILENAME).write_text(json.dumps(ms, indent=2), encoding="utf-8")

    # Stage resolved file with C++ engine
    add_res = run_demo_cpp_command(session_id, "add", [safe_name])
    return {
        "success": add_res["success"],
        "message": f"Resolved and staged '{safe_name}' using '{strategy}' strategy.",
        "mergeState": _get_merge_state(session_dir),
        "status": get_demo_status(session_id),
    }


def complete_demo_merge(session_id: str, commit_message: str = "") -> dict:
    """Finalize a conflict-resolved merge by staging all non-dot files and committing via C++ engine."""
    session_dir = get_valid_session_dir(session_id, touch=True)
    with get_demo_lock(session_dir):
        ms = _get_merge_state(session_dir)
        if not ms:
            raise ValueError("No merge in progress.")

        unresolved = [f for f, c in ms.get("conflicts", {}).items() if not c.get("resolved")]
        if unresolved:
            raise ValueError(f"Unresolved conflicts remain in: {', '.join(unresolved)}")

        msg = (commit_message or "").strip() or (
            f"Merge branch '{ms['source_branch']}' into {ms['target_branch']} (conflicts resolved)"
        )

    # Ensure all resolved files are staged and commit through C++ engine
    run_demo_cpp_command(session_id, "add", ["."])
    cmt_res = run_demo_cpp_command(session_id, "commit", ["-m", msg])
    if cmt_res["success"]:
        with get_demo_lock(session_dir):
            _clear_merge_state(session_dir)
        cmt_res["status"] = get_demo_status(session_id)
    return cmt_res


def abort_demo_merge(session_id: str) -> dict:
    """Abort an in-progress conflicted merge and restore HEAD working files."""
    session_dir = get_valid_session_dir(session_id, touch=True)
    with get_demo_lock(session_dir):
        ms = _get_merge_state(session_dir)
        if not ms:
            return {"success": True, "message": "No merge in progress.", "status": get_demo_status(session_id)}

        vcs_dir = session_dir / ".branchlite"
        target_commit = ms.get("target_commit", "")
        if target_commit and (vcs_dir / "commits" / target_commit).exists():
            c_data = _parse_commit_file(vcs_dir / "commits" / target_commit)
            head_files = {item["file"]: item["hash"] for item in c_data["files"]}
            # Remove files added during aborted merge & restore HEAD contents
            for f in list(session_dir.iterdir()):
                if f.is_file() and not f.name.startswith(".") and f.name not in head_files:
                    f.unlink(missing_ok=True)
            for fname, bhash in head_files.items():
                blob_p = vcs_dir / "objects" / bhash
                if blob_p.exists():
                    _resolve_session_file(session_dir, fname).write_text(_read_text_safe(blob_p), encoding="utf-8")

        _clear_merge_state(session_dir)
        idx = vcs_dir / "index"
        if idx.exists():
            idx.write_text("", encoding="utf-8")

    return {
        "success": True,
        "message": "Merge aborted and working files restored to HEAD.",
        "status": get_demo_status(session_id),
    }


def compute_demo_diff(session_id: str, sourceA: dict, sourceB: dict, target_file: str = None) -> dict:
    session_dir = get_valid_session_dir(session_id, touch=True)
    filesA = {f["file"]: f["hash"] for f in get_snapshot_files(session_dir, sourceA)}
    filesB = {f["file"]: f["hash"] for f in get_snapshot_files(session_dir, sourceB)}

    if target_file:
        safe_target = validate_filename(target_file)
        all_files = [safe_target]
    else:
        all_files = sorted(set(filesA.keys()) | set(filesB.keys()))

    diff_results = []
    for fname in all_files:
        contentA, hashA = _read_revision_file(session_dir, sourceA, fname)
        contentB, hashB = _read_revision_file(session_dir, sourceB, fname)
        if contentA is None and contentB is None:
            continue
        if contentA is not None and contentB is not None and contentA == contentB and not target_file:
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
            if tag == "equal":
                for idx, line in enumerate(linesA[i1:i2]):
                    chunks.append({"type": "same", "line": line, "oldNum": i1 + idx + 1, "newNum": j1 + idx + 1})
            elif tag == "delete":
                for idx, line in enumerate(linesA[i1:i2]):
                    deleted_cnt += 1
                    chunks.append({"type": "del", "line": line, "oldNum": i1 + idx + 1, "newNum": None})
            elif tag == "insert":
                for idx, line in enumerate(linesB[j1:j2]):
                    added_cnt += 1
                    chunks.append({"type": "add", "line": line, "oldNum": None, "newNum": j1 + idx + 1})
            elif tag == "replace":
                for idx, line in enumerate(linesA[i1:i2]):
                    deleted_cnt += 1
                    chunks.append({"type": "del", "line": line, "oldNum": i1 + idx + 1, "newNum": None})
                for idx, line in enumerate(linesB[j1:j2]):
                    added_cnt += 1
                    chunks.append({"type": "add", "line": line, "oldNum": None, "newNum": j1 + idx + 1})

        diff_results.append({
            "filename": fname,
            "status": status,
            "stats": {"added": added_cnt, "deleted": deleted_cnt},
            "hashA": hashA or "",
            "hashB": hashB or "",
            "chunks": chunks,
        })

    def _label(src):
        t = src.get("type", "working")
        sid = src.get("id", "")
        if t == "branch":
            return f"Branch: {sid}"
        if t == "commit":
            return f"Commit: {sid[:7]}"
        if t == "staged":
            return "Staging Area"
        return "Working Directory"

    return {
        "success": True,
        "sourceA_label": _label(sourceA),
        "sourceB_label": _label(sourceB),
        "files": diff_results,
    }
