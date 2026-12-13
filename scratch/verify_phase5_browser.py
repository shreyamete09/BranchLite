import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent.parent
SERVER_URL = "http://127.0.0.1:5000"


def _force_rmtree(path: Path):
    if not path.exists():
        return
    for p in list(path.rglob("*")):
        try:
            os.chmod(p, 0o777)
        except Exception:
            pass
    shutil.rmtree(path, ignore_errors=True)


def cleanup_users(usernames):
    db_path = BASE_DIR / "collab_data" / "collaborate.db"
    repos_dir = BASE_DIR / "collab_data" / "repos"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys = ON")
    for uname in usernames:
        row = conn.execute("SELECT id FROM users WHERE username = ?", (uname,)).fetchone()
        if row:
            uid = row[0]
            conn.execute("DELETE FROM users WHERE id = ?", (uid,))
            _force_rmtree(repos_dir / uid)
    conn.commit()
    conn.close()


def main():
    print("=" * 72)
    print("BranchLite Phase 5 Step 3: Workspace UI & Workflow Browser Verification")
    print("=" * 72)

    ts = int(time.time() * 1000) % 100000
    alice_user = f"p5b_alice_{ts}"
    pw = "Phase5Pass!"

    guest_dir = BASE_DIR / "collab_data" / "repos" / "guest" / "default"
    g_bak_tmp = tempfile.TemporaryDirectory()
    g_bak = Path(g_bak_tmp.name) / "guest_bak"
    if guest_dir.exists():
        shutil.copytree(guest_dir, g_bak)

    srv_log_file = tempfile.NamedTemporaryFile(mode="w+", encoding="utf-8", delete=False)
    proc = subprocess.Popen(
        [sys.executable, str(BASE_DIR / "gui" / "server.py")],
        cwd=str(BASE_DIR),
        stdout=srv_log_file,
        stderr=subprocess.STDOUT,
    )

    try:
        for _ in range(30):
            if proc.poll() is not None:
                raise RuntimeError(f"Server exited prematurely with code {proc.returncode}")
            try:
                with urllib.request.urlopen(f"{SERVER_URL}/", timeout=2) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.5)
        else:
            raise RuntimeError("Server failed to start on port 5000")

        console_errors = []
        failed_reqs = []
        allow_409 = {"flag": False}

        def on_console(msg, prefix=""):
            if allow_409["flag"] and "409" in msg.text:
                return
            if msg.type in ("error", "warning") and "Tailwind" not in msg.text:
                console_errors.append(f"{prefix}{msg.text}")

        def on_response(res):
            if res.status >= 400:
                if res.status == 409 and allow_409["flag"]:
                    return
                failed_reqs.append((res.status, res.url))

        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)

            # ==============================================================
            # 1. Guest Mode Desktop (1280x800): Folder, Unsaved Guard, Nested Save, Recursive Delete
            # ==============================================================
            ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            page = ctx.new_page()
            dialog_mode = {"mode": "accept"}  # "accept" or "dismiss"
            last_dialog = {"msg": ""}

            def handle_dialog(d):
                last_dialog["msg"] = d.message
                if dialog_mode["mode"] == "dismiss":
                    d.dismiss()
                else:
                    d.accept()

            page.on("dialog", handle_dialog)
            page.on("pageerror", lambda e: console_errors.append(f"[PAGEERROR] {e}"))
            page.on("console", lambda m: on_console(m, "[desktop] "))
            page.on("response", on_response)

            page.goto(f"{SERVER_URL}/workspace")
            page.wait_for_load_state("networkidle")
            page.wait_for_function("() => document.getElementById('active-repo-name').textContent === 'guest-workspace'")

            # Create empty folder in Guest Mode
            page.click("#btn-new-folder")
            page.wait_for_selector("#workspace-path-modal:not(.hidden)")
            page.fill("#path-modal-input", "guest_docs")
            page.click("#btn-path-modal-submit")
            page.wait_for_selector("#workspace-files-list div[data-folder='guest_docs']")
            assert "Empty" in page.locator("#workspace-files-list div[data-folder='guest_docs']").inner_text()

            # Create nested file inside guest_docs + test unsaved edits guard
            page.locator("#workspace-files-list div[data-folder='guest_docs'] button:has-text('+ File')").click()
            page.wait_for_selector("#file-editor-modal:not(.hidden)")
            page.fill("#editor-file-path", "guest_docs/readme.txt")
            page.fill("#editor-file-content", "Guest nested note\n")
            page.wait_for_selector("#editor-dirty-badge:not(.hidden)")

            # Attempt to close with unsaved edits & dismiss confirm -> modal must remain open!
            dialog_mode["mode"] = "dismiss"
            page.click("#file-editor-modal button:has-text('Cancel')")
            assert "unsaved edits" in last_dialog["msg"].lower()
            assert "hidden" not in (page.get_attribute("#file-editor-modal", "class") or "")

            dialog_mode["mode"] = "accept"
            page.click("#btn-save-editor-file")
            page.wait_for_selector("#file-editor-modal", state="hidden")
            page.wait_for_selector("#workspace-files-list div[data-file-path='guest_docs/readme.txt']")
            nested_row_text = page.locator("#workspace-files-list div[data-file-path='guest_docs/readme.txt']").inner_text()
            assert "Untracked" in nested_row_text
            # Verify Share button is NOT exposed on nested paths
            assert page.locator("#workspace-files-list div[data-file-path='guest_docs/readme.txt'] button:has-text('Share')").count() == 0

            # Recursive folder delete confirmation
            page.locator("#workspace-files-list div[data-folder='guest_docs'] button[title='Delete folder']").click()
            assert "not empty" in last_dialog["msg"].lower()
            page.wait_for_function("() => !document.querySelector(\"#workspace-files-list div[data-folder='guest_docs']\")")
            print("✓ 1. Guest Mode nested folder, Empty badge, unsaved-editor guard, nested-no-Share, & recursive delete verified.")

            # ==============================================================
            # 2. Authenticated Repo: Empty vs Tracked Folders, Stage All, History, Diff, Dirty 409 & Restore
            # ==============================================================
            page.click("#tab-dashboard")
            page.wait_for_selector("#auth-modal:not(.hidden)")
            page.click("#auth-tab-register")
            page.fill("#auth-name", "Alice Phase5")
            page.fill("#auth-username", alice_user)
            page.fill("#auth-password", pw)
            page.click("#auth-submit-btn")
            page.wait_for_selector("#view-dashboard:not(.hidden)")

            page.click("#tab-repos")
            page.click("#view-repos button:has-text('New Repository')")
            page.fill("#input-repo-name", "p5-ui-repo")
            page.fill("#input-repo-desc", "Phase 5 Step 3 Workspace UI")
            page.click("#new-repo-card button:has-text('Create')")
            page.wait_for_selector("#repos-grid:has-text('p5-ui-repo')")
            page.locator("#repos-grid > div:has-text('p5-ui-repo') button:has-text('Open')").click()
            page.wait_for_selector("#view-workspace:not(.hidden)")
            page.wait_for_function("() => document.getElementById('active-repo-name').textContent === 'p5-ui-repo'")

            # Create empty_dir and nested file src/app/calc.cpp
            page.click("#btn-new-folder")
            page.fill("#path-modal-input", "empty_dir")
            page.click("#btn-path-modal-submit")
            page.wait_for_selector("#workspace-files-list div[data-folder='empty_dir']")

            page.click("#btn-new-file")
            page.fill("#editor-file-path", "src/app/calc.cpp")
            page.fill("#editor-file-content", "int calc() { return 1; }\n")
            page.click("#btn-save-editor-file")
            page.wait_for_selector("#workspace-files-list div[data-file-path='src/app/calc.cpp']")

            # Stage All Dirty -> Commit C1
            page.click("#btn-stage-all")
            page.wait_for_selector("#staged-files-list:has-text('src/app/calc.cpp')")
            page.fill("#input-commit-msg", "C1 add nested calc")
            page.click("#btn-commit-action")
            page.wait_for_selector("#commitList:has-text('C1 add nested calc')")

            # Verify Tracked vs Empty folder badges & Clean file badge
            assert "Tracked" in page.locator("#workspace-files-list div[data-folder='src/app']").inner_text()
            assert "Empty" in page.locator("#workspace-files-list div[data-folder='empty_dir']").inner_text()
            assert "Clean" in page.locator("#workspace-files-list div[data-file-path='src/app/calc.cpp']").inner_text()

            # Edit src/app/calc.cpp inline -> Modified pill -> Stage All -> Commit C2
            page.locator("#workspace-files-list div[data-file-path='src/app/calc.cpp'] button:has-text('Edit')").click()
            page.wait_for_selector("#file-editor-modal:not(.hidden)")
            page.wait_for_function("() => document.getElementById('editor-file-content').value.includes('return 1;')")
            page.fill("#editor-file-content", "int calc() { return 2; }\n")
            page.click("#btn-save-editor-file")
            page.wait_for_selector("#file-editor-modal", state="hidden")
            page.wait_for_function("() => document.querySelector(\"div[data-file-path='src/app/calc.cpp']\").innerText.includes('Modified')")

            page.click("#btn-staging-stage-all")
            page.wait_for_selector("#staged-files-list:has-text('src/app/calc.cpp')")
            page.fill("#input-commit-msg", "C2 update calc")
            page.click("#btn-commit-action")
            page.wait_for_selector("#commitList:has-text('C2 update calc')")

            # Make dirty local edit before testing History, Diff, and 409 dirty-restore guard
            page.locator("#workspace-files-list div[data-file-path='src/app/calc.cpp'] button:has-text('Edit')").click()
            page.wait_for_selector("#file-editor-modal:not(.hidden)")
            page.wait_for_function("() => document.getElementById('editor-file-content').value.includes('return 2;')")
            page.fill("#editor-file-content", "int calc() { return 999; }\n")
            page.click("#btn-save-editor-file")
            page.wait_for_selector("#file-editor-modal", state="hidden")

            # Open Per-File History modal
            page.locator("#workspace-files-list div[data-file-path='src/app/calc.cpp'] button:has-text('History')").click()
            page.wait_for_selector("#file-history-modal:not(.hidden)")
            page.wait_for_selector("#history-modal-list:has-text('C2 update calc')")
            page.wait_for_selector("#history-modal-list:has-text('C1 add nested calc')")

            # Diff vs Working from History modal
            page.locator("#history-modal-list > div:has-text('C1 add nested calc') button:has-text('Diff vs Working')").click()
            page.wait_for_selector("#diff-modal:not(.hidden)")
            page.wait_for_selector("#modal-diff-viewport:has-text('return 999')")
            page.click("#diff-modal button[onclick='closeDiffModal()']")
            page.wait_for_selector("#diff-modal", state="hidden")

            # Dirty Restore 409 guard: dismiss confirm first -> verify dirty edit untouched; accept confirm -> restored!
            allow_409["flag"] = True
            dialog_mode["mode"] = "dismiss"
            page.locator("#history-modal-list > div:has-text('C1 add nested calc') button:has-text('Restore Version')").click()
            page.wait_for_timeout(400)
            assert "local uncommitted changes" in last_dialog["msg"].lower()

            dialog_mode["mode"] = "accept"
            page.locator("#history-modal-list > div:has-text('C1 add nested calc') button:has-text('Restore Version')").click()
            page.wait_for_selector("#history-modal-alert:has-text('Restored')")
            allow_409["flag"] = False
            page.click("#file-history-modal button[onclick='closeFileHistoryModal()']")
            page.wait_for_selector("#file-history-modal", state="hidden")

            # Verify restored C1 bytes in editor, then Stage All & Commit C3
            page.locator("#workspace-files-list div[data-file-path='src/app/calc.cpp'] button:has-text('Edit')").click()
            page.wait_for_selector("#file-editor-modal:not(.hidden)")
            page.wait_for_function("() => document.getElementById('editor-file-content').value.includes('return 1;')")
            page.click("#file-editor-modal button:has-text('Cancel')")
            page.wait_for_selector("#file-editor-modal", state="hidden")

            page.click("#btn-stage-all")
            page.wait_for_selector("#staged-files-list:has-text('src/app/calc.cpp')")
            page.fill("#input-commit-msg", "C3 restore v1")
            page.click("#btn-commit-action")
            page.wait_for_selector("#commitList:has-text('C3 restore v1')")

            # Rename empty_dir -> renamed_dir, then delete renamed_dir cleanly
            page.locator("#workspace-files-list div[data-folder='empty_dir'] button[title='Rename folder']").click()
            page.wait_for_selector("#workspace-path-modal:not(.hidden)")
            page.fill("#path-modal-input", "renamed_dir")
            page.click("#btn-path-modal-submit")
            page.wait_for_selector("#workspace-files-list div[data-folder='renamed_dir']")
            page.locator("#workspace-files-list div[data-folder='renamed_dir'] button[title='Delete folder']").click()
            page.wait_for_function("() => !document.querySelector(\"#workspace-files-list div[data-folder='renamed_dir']\")")
            print("✓ 2. Empty vs Tracked folders, Stage All, History, Diff, Dirty-409 Restore, Rename & Delete verified.")

            # ==============================================================
            # 3. Branch Management, Safe Delete, & Read-Only Merge Preview Modal
            # ==============================================================
            # main must be protected (Delete disabled)
            assert page.is_disabled("#btn-delete-branch")

            # Create branch feat-ui -> commit conflict.txt
            page.fill("#input-branch-name", "feat-ui")
            page.click("#btn-create-branch")
            page.wait_for_function("() => Array.from(document.getElementById('select-checkout-branch').options).some(o => o.value === 'feat-ui')")
            page.select_option("#select-checkout-branch", "feat-ui")
            page.click("#btn-checkout-branch")
            page.wait_for_function("() => document.getElementById('branchIndicator').textContent === 'feat-ui'")

            page.click("#btn-new-file")
            page.fill("#editor-file-path", "conflict.txt")
            page.fill("#editor-file-content", "from feat-ui\n")
            page.click("#btn-save-editor-file")
            page.wait_for_selector("#file-editor-modal", state="hidden")
            page.wait_for_selector("#workspace-files-list div[data-file-path='conflict.txt']")
            page.click("#btn-stage-all")
            page.wait_for_selector("#staged-files-list:has-text('conflict.txt')")
            page.fill("#input-commit-msg", "Feat conflict file")
            page.click("#btn-commit-action")
            page.wait_for_selector("#commitList:has-text('Feat conflict file')")

            # Switch back to main -> commit divergent conflict.txt
            page.select_option("#select-checkout-branch", "main")
            page.click("#btn-checkout-branch")
            page.wait_for_function("() => document.getElementById('branchIndicator').textContent === 'main'")

            page.click("#btn-new-file")
            page.fill("#editor-file-path", "conflict.txt")
            page.fill("#editor-file-content", "from main\n")
            page.click("#btn-save-editor-file")
            page.wait_for_selector("#file-editor-modal", state="hidden")
            page.wait_for_selector("#workspace-files-list div[data-file-path='conflict.txt']")
            page.click("#btn-stage-all")
            page.wait_for_selector("#staged-files-list:has-text('conflict.txt')")
            page.fill("#input-commit-msg", "Main conflict file")
            page.click("#btn-commit-action")
            page.wait_for_selector("#commitList:has-text('Main conflict file')")

            # Unmerged branch delete check: cancel on unmerged prompt -> branch stays
            page.select_option("#select-checkout-branch", "feat-ui")
            assert not page.is_disabled("#btn-delete-branch")
            allow_409["flag"] = True
            dialog_mode["mode"] = "dismiss"
            page.click("#btn-delete-branch")  # dismisses initial delete confirm -> branch stays
            assert any(o == "feat-ui" for o in page.eval_on_selector_all("#select-checkout-branch option", "els => els.map(e => e.value)"))
            page.select_option("#select-checkout-branch", "main")
            allow_409["flag"] = False
            dialog_mode["mode"] = "accept"

            # Preview Diff banner + Read-Only Merge Preview Modal (Cancel -> no merge; Confirm -> merges cleanly)
            page.select_option("#select-merge-branch", "feat-ui")
            page.click("#btn-merge-diff")
            page.wait_for_selector("#merge-preview-banner:has-text('Conflicts Detected')")
            assert "add/add" in page.locator("#merge-preview-banner").inner_text()

            page.click("#btn-merge-action")
            page.wait_for_selector("#merge-preview-modal:not(.hidden)")
            page.wait_for_selector("#merge-preview-modal-body:has-text('Conflicts Detected')")
            commits_before_cancel = page.locator("#commitList .commit-node-wrapper").count()
            page.click("#merge-preview-modal button:has-text('Cancel')")
            page.wait_for_selector("#merge-preview-modal", state="hidden")
            assert page.locator("#commitList .commit-node-wrapper").count() == commits_before_cancel

            # Now confirm merge -> executes cleanly
            page.click("#btn-merge-action")
            page.wait_for_selector("#merge-preview-modal:not(.hidden)")
            page.click("#btn-confirm-merge-exec")
            page.wait_for_selector("#merge-preview-modal", state="hidden")
            page.wait_for_selector("#commitList:has-text(\"Merge branch 'feat-ui' into main\")")

            # Now delete merged feat-ui branch cleanly
            page.select_option("#select-checkout-branch", "feat-ui")
            page.click("#btn-delete-branch")
            page.wait_for_function("() => !Array.from(document.getElementById('select-checkout-branch').options).some(o => o.value === 'feat-ui')")
            print("✓ 3. Branch protections, read-only Merge Preview conflict warnings, Cancel vs Confirm Merge, & safe branch delete verified.")

            # ==============================================================
            # 4. Desktop & Mobile (390x844) Layout & Overflow Verification
            # ==============================================================
            ov_desktop = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
            assert ov_desktop <= 0, f"Desktop horizontal overflow detected: {ov_desktop}px"

            page.set_viewport_size({"width": 390, "height": 844})
            page.wait_for_timeout(300)
            page.wait_for_function("() => document.getElementById('mobile-active-repo-name').textContent === 'p5-ui-repo'")
            ov_mob = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
            assert ov_mob <= 0, f"Mobile horizontal overflow detected: {ov_mob}px"

            # Switch back to Staging/Files tab & open History modal on mobile -> verify 0px horizontal overflow
            page.click("#tab-btn-staging")
            page.locator("#workspace-files-list div[data-file-path='src/app/calc.cpp'] button:has-text('History')").click()
            page.wait_for_selector("#file-history-modal:not(.hidden)")
            ov_mob_modal = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
            assert ov_mob_modal <= 0, f"Mobile modal horizontal overflow: {ov_mob_modal}px"
            page.click("#file-history-modal button[onclick='closeFileHistoryModal()']")
            print("✓ 4. Desktop (1280x800) & Mobile (390x844) layout verified with 0px horizontal overflow.")

            ctx.close()
            browser.close()

        assert len(console_errors) == 0, f"Console errors: {console_errors}"
        assert len(failed_reqs) == 0, f"Unexpected failed HTTP requests: {failed_reqs}"

        print("\n" + "=" * 72)
        print("ALL PHASE 5 STEP 3 BROWSER VERIFICATION CHECKS PASSED!")
        print("=" * 72)
    except Exception:
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            pass
        try:
            srv_log_file.flush()
            srv_log_file.seek(0)
            print("SERVER LOG TAIL:\n", srv_log_file.read()[-2500:])
        except Exception:
            pass
        raise
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        try:
            srv_log_file.close()
            Path(srv_log_file.name).unlink(missing_ok=True)
        except Exception:
            pass
        cleanup_users([alice_user])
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
        g_bak_tmp.cleanup()


if __name__ == "__main__":
    main()
