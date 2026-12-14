import base64
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent.parent
ARTIFACT_DIR = Path(r"C:\Users\SHREYA\.gemini\antigravity\brain\284b5d41-b535-4bfb-bf52-9f414f562735")
SERVER_URL = "http://127.0.0.1:5000"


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
            udir = repos_dir / uid
            if udir.exists():
                for p in list(udir.rglob("*")):
                    try:
                        os.chmod(p, 0o777)
                    except Exception:
                        pass
                shutil.rmtree(udir, ignore_errors=True)
    conn.commit()
    conn.close()


def main():
    ts = int(time.time() * 1000) % 100000
    alice_user = f"p4b_alice_{ts}"
    bob_user = f"p4b_bob_{ts}"
    pw1 = "AlicePass1!"
    pw2 = "AliceNewPass2!"

    proc = subprocess.Popen(
        [sys.executable, str(BASE_DIR / "gui" / "server.py")],
        cwd=str(BASE_DIR),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(30):
            if proc.poll() is not None:
                raise RuntimeError(f"Server exited prematurely with code {proc.returncode} (port 5000 may already be in use)")
            try:
                with urllib.request.urlopen(f"{SERVER_URL}/", timeout=2) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.5)
        else:
            raise RuntimeError("Server failed to start")

        tmp_dir = BASE_DIR / "scratch" / "p4_tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        (tmp_dir / "alice.cpp").write_text("// Alice repo-alpha\nint main() { return 1; }\n", encoding="utf-8")
        (tmp_dir / "beta.txt").write_text("Beta repo notes\n", encoding="utf-8")

        console_errors = []
        failed_reqs = []
        allow_expected_http_errors = {"flag": False}

        def record_console(msg, prefix=""):
            if allow_expected_http_errors["flag"] and "Failed to load resource" in msg.text:
                return
            if msg.type in ("error", "warning") and "Tailwind" not in msg.text:
                console_errors.append(f"{prefix}{msg.text}")

        def record_response(res):
            if res.status >= 400 and not allow_expected_http_errors["flag"]:
                failed_reqs.append((res.status, res.url))

        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)

            # 1. Guest Mode & Auth Modal Guard
            ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            page = ctx.new_page()
            page.on("dialog", lambda d: d.accept())
            page.on("pageerror", lambda e: console_errors.append(f"PAGEERROR: {e}"))
            page.on("console", lambda m: record_console(m))
            page.on("response", lambda r: record_response(r))

            page.goto(f"{SERVER_URL}/workspace")
            page.wait_for_load_state("networkidle")
            page.wait_for_function("() => document.getElementById('active-repo-name').textContent === 'guest-workspace'")
            print("✓ 1. Guest Mode active on /workspace without login.")

            # Clicking Dashboard while guest opens Auth modal
            page.click("#tab-dashboard")
            page.wait_for_selector("#auth-modal:not(.hidden)")

            # Register Alice via Signup UI
            page.click("#auth-tab-register")
            page.fill("#auth-name", "Alice Rivera")
            page.fill("#auth-username", alice_user)
            page.fill("#auth-password", pw1)
            page.click("#auth-submit-btn")
            page.wait_for_selector("#view-dashboard:not(.hidden)")
            page.wait_for_function("() => document.getElementById('dash-welcome-title').textContent.includes('Alice Rivera')")
            print("✓ 2. Registration landed directly on Personalized Dashboard for Alice Rivera.")

            # Create two repositories in My Repositories
            page.click("#tab-repos")
            page.wait_for_selector("#view-repos:not(.hidden)")

            page.click("#view-repos button:has-text('New Repository')")
            page.fill("#input-repo-name", "repo-alpha")
            page.fill("#input-repo-desc", "Primary alpha workspace")
            page.click("#new-repo-card button:has-text('Create')")
            page.wait_for_selector("#repos-grid:has-text('repo-alpha')")

            page.click("#view-repos button:has-text('New Repository')")
            page.fill("#input-repo-name", "repo-beta")
            page.fill("#input-repo-desc", "Secondary beta workspace")
            page.click("#new-repo-card button:has-text('Create')")
            page.wait_for_selector("#repos-grid:has-text('repo-beta')")

            # Open repo-alpha in Workspace and commit alice.cpp
            page.locator("#repos-grid > div:has-text('repo-alpha') button:has-text('Open')").click()
            page.wait_for_selector("#view-workspace:not(.hidden)")
            page.wait_for_function("() => document.getElementById('active-repo-name').textContent === 'repo-alpha'")

            page.set_input_files("#fileUploadInput", str(tmp_dir / "alice.cpp"))
            page.wait_for_selector("#workspace-files-list:has-text('alice.cpp')")
            page.locator("#workspace-files-list > div:has-text('alice.cpp') button:has-text('+ Stage')").click()
            page.wait_for_selector("#staged-files-list:has-text('alice.cpp')")
            page.fill("#input-commit-msg", "Commit in alpha")
            page.click("#btn-commit-action")
            page.wait_for_selector("#commitList:has-text('Commit in alpha')")

            # Switch to repo-beta -> verify isolation, create branch & commit beta.txt
            page.click("#tab-repos")
            page.wait_for_selector("#repos-grid:has-text('repo-beta')")
            page.locator("#repos-grid > div:has-text('repo-beta') button:has-text('Open')").click()
            page.wait_for_selector("#view-workspace:not(.hidden)")
            page.wait_for_function("() => document.getElementById('active-repo-name').textContent === 'repo-beta'")
            assert "alice.cpp" not in page.locator("#workspace-files-list").inner_text()
            assert "Commit in alpha" not in page.locator("#commitList").inner_text()

            page.fill("#input-branch-name", "feature-beta")
            page.click("#btn-create-branch")
            page.wait_for_function("() => Array.from(document.getElementById('select-checkout-branch').options).some(o => o.value === 'feature-beta')")
            page.set_input_files("#fileUploadInput", str(tmp_dir / "beta.txt"))
            page.wait_for_selector("#workspace-files-list:has-text('beta.txt')")
            page.locator("#workspace-files-list > div:has-text('beta.txt') button:has-text('+ Stage')").click()
            page.wait_for_selector("#staged-files-list:has-text('beta.txt')")
            page.fill("#input-commit-msg", "Commit in beta")
            page.click("#btn-commit-action")
            page.wait_for_selector("#commitList:has-text('Commit in beta')")

            # Switch back to repo-alpha -> verify alpha files/commits retained
            page.click("#tab-repos")
            page.locator("#repos-grid > div:has-text('repo-alpha') button:has-text('Open')").click()
            page.wait_for_function("() => document.getElementById('active-repo-name').textContent === 'repo-alpha'")
            page.wait_for_selector("#commitList:has-text('Commit in alpha')")
            assert "Commit in beta" not in page.locator("#commitList").inner_text()
            print("✓ 3. Authenticated workspace VCS & multi-repository switching verified.")

            # Check Personalized Dashboard stats & activity
            page.click("#tab-dashboard")
            page.wait_for_selector("#view-dashboard:not(.hidden)")
            page.wait_for_function("() => Number(document.getElementById('dash-stat-repos').textContent) >= 2")
            dash_text = page.locator("#view-dashboard").inner_text()
            assert "Commit in alpha" in dash_text and "Commit in beta" in dash_text
            assert "feature-beta" in dash_text
            ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(ARTIFACT_DIR / "phase4_dashboard_desktop.png"))
            print("✓ 4. Dashboard aggregates owned repos, commits, branches, and activity.")

            # Delete repo-beta from My Repositories
            page.click("#tab-repos")
            page.locator("#repos-grid > div:has-text('repo-beta') button:has-text('Delete')").click()
            page.wait_for_function("() => !document.getElementById('repos-grid').innerText.includes('repo-beta')")
            print("✓ 5. Repository deletion UI verified.")

            # Profile Settings & Password Change
            page.click("#tab-profile")
            page.wait_for_selector("#view-profile:not(.hidden)")
            page.fill("#profile-edit-name", "Alice Updated")
            page.click("#profile-color-swatches button[data-color='#5B3CC4']")
            page.click("#btn-save-profile")
            page.wait_for_selector("#profile-settings-alert:not(.hidden)")
            page.wait_for_function("() => document.getElementById('user-nav-status').innerText.includes('Alice Updated')")

            # Test 6b: Password mismatch validation + Enter-key submit on Profile
            page.fill("#profile-curr-password", pw1)
            page.fill("#profile-new-password", pw2)
            page.fill("#profile-confirm-password", "MismatchPass!")
            page.press("#profile-confirm-password", "Enter")
            page.wait_for_selector("#password-settings-alert:not(.hidden)")
            assert "do not match" in page.locator("#password-settings-alert").inner_text().lower()

            page.fill("#profile-curr-password", pw1)
            page.fill("#profile-new-password", pw2)
            page.fill("#profile-confirm-password", pw2)
            page.press("#profile-confirm-password", "Enter")
            page.wait_for_selector("#password-settings-alert:not(.hidden)")
            page.wait_for_function("() => document.getElementById('password-settings-alert').innerText.toLowerCase().includes('successfully')")
            assert "successfully" in page.locator("#password-settings-alert").inner_text().lower()
            page.screenshot(path=str(ARTIFACT_DIR / "phase4_profile_desktop.png"))
            print("✓ 6. Profile Settings, mismatch check, Enter-key & Password Change verified.")

            # Test 7: Mobile Dashboard + Mobile Active Repository Bar & 1-click Branch Jump
            page.set_viewport_size({"width": 390, "height": 844})
            page.click("#tab-dashboard")
            page.wait_for_selector("#view-dashboard:not(.hidden)")
            page.wait_for_function("() => document.getElementById('dash-branches-list').innerText.includes('Open')")
            time.sleep(0.3)
            mob_sw = page.evaluate("() => ({ sw: document.documentElement.scrollWidth, iw: window.innerWidth })")
            assert mob_sw["sw"] <= mob_sw["iw"] + 2, f"Mobile Dashboard horizontal overflow: {mob_sw}"
            page.screenshot(path=str(ARTIFACT_DIR / "phase4_dashboard_mobile.png"))

            # Click Open on an Active Branch card from Dashboard -> opens Workspace + shows Mobile Active Repo Bar!
            page.locator("#dash-branches-list button:has-text('Open')").first.click()
            page.wait_for_selector("#view-workspace:not(.hidden)")
            page.wait_for_selector("#mobile-active-repo-bar")
            mob_repo_visible = page.locator("#mobile-active-repo-bar").is_visible()
            assert mob_repo_visible is True
            mob_ws_sw = page.evaluate("() => ({ sw: document.documentElement.scrollWidth, iw: window.innerWidth })")
            assert mob_ws_sw["sw"] <= mob_ws_sw["iw"] + 2, f"Mobile Workspace horizontal overflow: {mob_ws_sw}"
            page.click("#mobile-switch-repo-btn")
            page.wait_for_selector("#view-repos:not(.hidden)")
            page.set_viewport_size({"width": 1280, "height": 800})
            print("✓ 7. Mobile Dashboard, Branch Jump, Mobile Repo Bar & 0px overflow verified.")

            # Logout & Re-login with NEW password
            page.locator("button[title='Log Out']").click()
            page.wait_for_selector("#view-workspace:not(.hidden)")
            page.wait_for_function("() => document.getElementById('active-repo-name').textContent === 'guest-workspace'")
            assert "Commit in alpha" not in page.locator("#commitList").inner_text()

            page.click("#user-nav-status button")
            page.wait_for_selector("#auth-modal:not(.hidden)")
            page.fill("#auth-username", alice_user)
            page.fill("#auth-password", pw2)
            page.click("#auth-submit-btn")
            page.wait_for_selector("#view-dashboard:not(.hidden)")
            page.wait_for_function("() => document.getElementById('dash-welcome-title').textContent.includes('Alice Updated')")
            print("✓ 8. Logout cleared workspace and re-login with new password succeeded.")

            # 9. User B setup & cross-tenant browser isolation
            ctx_b = browser.new_context(viewport={"width": 1280, "height": 800})
            page_b = ctx_b.new_page()
            page_b.on("pageerror", lambda e: console_errors.append(f"[B PAGEERROR] {e}"))
            page_b.on("console", lambda m: record_console(m, "[B] "))
            page_b.on("response", lambda r: record_response(r))

            page_b.goto(f"{SERVER_URL}/signup")
            page_b.wait_for_selector("#auth-modal:not(.hidden)")
            page_b.fill("#auth-name", "Bob Vance")
            page_b.fill("#auth-username", bob_user)
            page_b.fill("#auth-password", "BobPass1!")
            page_b.click("#auth-submit-btn")
            page_b.wait_for_selector("#view-dashboard:not(.hidden)")
            bob_dash = page_b.locator("#view-dashboard").inner_text()
            assert "repo-alpha" not in bob_dash and "Commit in alpha" not in bob_dash and "Alice" not in bob_dash
            bob_ls = page_b.evaluate("() => ({ tok: localStorage.getItem('bl_collab_token'), repo: localStorage.getItem('bl_active_repo_id') })")
            assert bob_ls["tok"] and bob_ls["repo"]
            print("✓ 9. User B cross-tenant browser isolation verified.")

            # 10. Security: Spoofed localStorage.bl_active_repo_id -> 403 triggers safe recovery WITHOUT logging out Alice!
            allow_expected_http_errors["flag"] = True
            page.evaluate("(r) => localStorage.setItem('bl_active_repo_id', r)", bob_ls["repo"])
            page.evaluate("() => { activeRepoId = localStorage.getItem('bl_active_repo_id'); }")
            page.click("#tab-workspace")
            page.evaluate("() => fetchStatus()")
            page.wait_for_function("(bRepo) => localStorage.getItem('bl_active_repo_id') !== bRepo", arg=bob_ls["repo"])
            # Alice must STILL be logged in!
            assert page.evaluate("() => !!collabUser && !!localStorage.getItem('bl_collab_token')") is True
            assert "Bob Vance" not in page.locator("#workspace-files-list").inner_text()
            allow_expected_http_errors["flag"] = False
            print("✓ 10. HTTP 403 spoofed repo_id recovery keeps valid user authenticated and isolated.")

            # 11. Security: Revoked / expired token (401) logs out cleanly and prompts re-login!
            allow_expected_http_errors["flag"] = True
            alice_tok = page.evaluate("() => localStorage.getItem('bl_collab_token')")
            conn_t = sqlite3.connect(str(BASE_DIR / "collab_data" / "collaborate.db"))
            conn_t.execute("DELETE FROM sessions WHERE token = ?", (alice_tok,))
            conn_t.commit()
            conn_t.close()
            page.click("#tab-dashboard")
            page.wait_for_selector("#auth-modal:not(.hidden)")
            page.wait_for_function("() => !localStorage.getItem('bl_collab_token') && !localStorage.getItem('bl_active_repo_id')")
            page.wait_for_function("() => document.getElementById('active-repo-name').textContent === 'guest-workspace'")
            allow_expected_http_errors["flag"] = False
            print("✓ 11. HTTP 401 revoked/expired token cleanly clears session, reverts to Guest, and opens auth modal.")

            # Log Alice back in for authenticated collaboration test
            page.fill("#auth-username", alice_user)
            page.fill("#auth-password", pw2)
            page.click("#auth-submit-btn")
            page.wait_for_selector("#view-dashboard:not(.hidden)")

            # 12. End-to-End Authenticated Collaboration: Friend -> Upload -> Share -> Edit Commit -> Sync to Local
            page.click("#tab-friend-requests")
            page.wait_for_selector("#view-friend-requests:not(.hidden)")
            page.fill("#input-search-users", bob_user)
            page.click("#view-friend-requests button:has-text('Search')")
            page.wait_for_selector("#user-search-results button:has-text('Add Friend')")
            page.click("#user-search-results button:has-text('Add Friend')")

            page_b.click("#tab-friend-requests")
            page_b.wait_for_selector("#incoming-requests-list button:has-text('Accept')")
            page_b.click("#incoming-requests-list button:has-text('Accept')")
            page_b.click("#tab-friends")
            page_b.wait_for_selector(f"#friends-grid:has-text('{alice_user}')")

            # Alice uploads shared_calc.cpp into her authenticated repo & shares it with Bob
            (tmp_dir / "shared_calc.cpp").write_text("int add(int a, int b) { return a + b; }\n", encoding="utf-8")
            page.click("#tab-workspace")
            page.set_input_files("#fileUploadInput", str(tmp_dir / "shared_calc.cpp"))
            page.wait_for_selector("#workspace-files-list > div:has-text('shared_calc.cpp')")
            page.locator("#workspace-files-list > div:has-text('shared_calc.cpp') button:has-text('Share')").click()
            page.wait_for_selector("#share-file-modal:not(.hidden)")
            val_b = page.locator("#share-friend-select option").nth(1).get_attribute("value")
            page.select_option("#share-friend-select", val_b)
            page.select_option("#share-permission-select", "edit")
            page.click("#share-file-modal button:has-text('Grant Share Access')")
            page.wait_for_selector("#share-active-list:has-text('Can Edit')")
            page.click("#share-file-modal button[onclick='closeShareModal()']")

            # Bob edits in Shared With Me, commits, and Syncs to Local into Bob's isolated repo
            page_b.click("#tab-shared-with-me")
            page_b.wait_for_selector("#shared-with-me-grid button:has-text('Edit & Commit')")
            page_b.click("#shared-with-me-grid button:has-text('Edit & Commit')")
            page_b.wait_for_selector("#collab-editor-modal:not(.hidden)")
            page_b.fill("#collab-code-editor", "int add(int a, int b) { return a + b; }\nint sub(int a, int b) { return a - b; }\n")
            page_b.fill("#input-collab-commit-msg", "Bob added sub()")
            page_b.click("#btn-submit-collab-commit")
            page_b.wait_for_selector("#collab-history-list:has-text('Bob added sub()')")
            page_b.click("#collab-editor-modal button:has-text('Sync to Local')")
            page_b.wait_for_function("() => document.getElementById('terminal-stdout').textContent.includes('Synced')")
            page_b.click("#collab-editor-modal button[onclick='closeCollabEditor()']")

            # Confirm synced file landed strictly in Bob's isolated repo dir on disk (and NOT guest/default!)
            page_b.click("#tab-workspace")
            page_b.wait_for_selector("#workspace-files-list:has-text('shared_calc.cpp')")
            assert not (BASE_DIR / "collab_data" / "repos" / "guest" / "default" / "shared_calc.cpp").exists()
            ctx.close()
            ctx_b.close()
            print("✓ 12. Authenticated file upload, Share, remote Edit Commit & Sync to Local verified.")

            # Verify / and /demo untouched with 0 errors
            ctx_pub = browser.new_context(viewport={"width": 1280, "height": 800})
            p_pub = ctx_pub.new_page()
            p_pub.on("pageerror", lambda e: console_errors.append(f"[pub PAGEERROR] {e}"))
            p_pub.on("console", lambda m: record_console(m, "[pub] "))
            p_pub.on("response", lambda r: record_response(r))
            p_pub.goto(f"{SERVER_URL}/")
            p_pub.wait_for_load_state("networkidle")
            p_pub.goto(f"{SERVER_URL}/demo")
            p_pub.wait_for_load_state("networkidle")
            ctx_pub.close()
            browser.close()

        assert len(console_errors) == 0, f"Console errors: {console_errors}"
        assert len(failed_reqs) == 0, f"Failed HTTP requests: {failed_reqs}"
        print("\nALL 12 PHASE 4 STEP 3 BROWSER TESTS PASSED WITH 0 ERRORS!")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        cleanup_users([alice_user, bob_user])
        shutil.rmtree(BASE_DIR / "scratch" / "p4_tmp", ignore_errors=True)


if __name__ == "__main__":
    main()
