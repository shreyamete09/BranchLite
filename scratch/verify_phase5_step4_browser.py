import os
import shutil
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


def main():
    print("=" * 72)
    print("BranchLite Phase 5 Step 4: Guided Tour, Tooltips & Upload Folder Tests")
    print("=" * 72)

    guest_dir = BASE_DIR / "collab_data" / "repos" / "guest" / "default"
    g_bak_tmp = tempfile.TemporaryDirectory()
    g_bak = Path(g_bak_tmp.name) / "guest_bak"
    if guest_dir.exists():
        shutil.copytree(guest_dir, g_bak)

    tmp_upload_dir = tempfile.TemporaryDirectory()
    root_upload = Path(tmp_upload_dir.name) / "root_upload.txt"
    nested_upload = Path(tmp_upload_dir.name) / "nested_upload.txt"
    root_upload.write_text("Uploaded to root\n", encoding="utf-8")
    nested_upload.write_text("Uploaded to subfolder\n", encoding="utf-8")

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
            raise RuntimeError("Server failed to start")

        console_errors = []
        failed_reqs = []

        def on_console(msg, prefix=""):
            if msg.type in ("error", "warning") and "Tailwind" not in msg.text:
                console_errors.append(f"{prefix}{msg.text}")

        def on_response(res):
            if res.status >= 400:
                failed_reqs.append((res.status, res.url))

        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)

            # 1. Desktop (1280x800): Non-blocking Welcome Prompt, Skip persistence & 8-Step Tour
            ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            page = ctx.new_page()
            page.on("pageerror", lambda e: console_errors.append(f"[PAGEERROR] {e}"))
            page.on("console", lambda m: on_console(m, "[desktop] "))
            page.on("response", on_response)

            page.goto(f"{SERVER_URL}/workspace")
            page.wait_for_load_state("networkidle")
            page.wait_for_selector("#tour-welcome-banner:not(.hidden)")
            assert "Welcome to BranchLite! Would you like a quick tour?" in page.locator("#tour-welcome-banner").inner_text()

            # Confirm prompt is non-blocking (can interact with workspace buttons behind/around it)
            page.click("#btn-new-folder")
            page.wait_for_selector("#workspace-path-modal:not(.hidden)")
            page.click("#workspace-path-modal button:has-text('Cancel')")
            page.wait_for_selector("#workspace-path-modal", state="hidden")

            # Click Skip and verify persistence across reload
            page.click("#btn-skip-tour")
            page.wait_for_selector("#tour-welcome-banner", state="hidden")
            assert page.evaluate("() => localStorage.getItem('bl_tour_completed_v1')") == "1"
            page.reload()
            page.wait_for_load_state("networkidle")
            page.wait_for_timeout(300)
            assert page.is_hidden("#tour-welcome-banner")
            print("✓ 1. Non-blocking Welcome Tour prompt & Skip persistence verified.")

            # 2. Replay via '? Tour' button & walk all 8 steps (Previous, Next, Finish)
            page.click("#btn-launch-tour")
            page.wait_for_selector("#guided-tour-card:not(.hidden)")
            expected_titles = [
                "Dashboard",
                "Repository Creation",
                "File Explorer",
                "Staging",
                "Commits",
                "Branch Management",
                "Merging",
                "Commit History",
            ]
            for idx, expected in enumerate(expected_titles):
                assert page.locator("#tour-step-progress").inner_text() == f"Step {idx + 1} of 8"
                assert page.locator("#tour-step-title").inner_text() == expected
                if idx == 0:
                    assert page.is_disabled("#btn-tour-prev")
                else:
                    assert not page.is_disabled("#btn-tour-prev")
                if expected == "File Explorer":
                    assert not page.is_hidden("#tab-pane-explorer")
                if expected == "Staging":
                    assert not page.is_hidden("#tab-pane-staging")
                if idx < len(expected_titles) - 1:
                    page.click("#btn-tour-next")

            # Verify Previous from Step 8 -> Step 7 -> back to Step 8 -> Finish Tour
            page.click("#btn-tour-prev")
            assert page.locator("#tour-step-progress").inner_text() == "Step 7 of 8"
            assert page.locator("#tour-step-title").inner_text() == "Merging"
            page.click("#btn-tour-next")
            assert page.locator("#tour-step-progress").inner_text() == "Step 8 of 8"
            assert page.locator("#btn-tour-next").inner_text() == "Finish Tour"
            page.click("#btn-tour-next")
            page.wait_for_selector("#guided-tour-card", state="hidden")
            assert page.evaluate("() => document.querySelectorAll('.bl-tour-highlight').length") == 0
            print("✓ 2. 8-step Guided Tour walkthrough (Previous, Next, Finish, & ? Tour replay) verified.")

            # 3. Beginner tooltips & Uninitialized repo banner guidance
            for sel in [
                "#btn-init-repo",
                "#btn-stage-all",
                "#btn-commit-action",
                "#btn-create-branch",
                "#btn-checkout-branch",
                "#btn-merge-diff",
                "#btn-merge-action",
                "#btn-reset-commit",
                "#btn-reset-vcs",
                "#btn-refresh-graph",
                "#upload-target-folder",
            ]:
                title_attr = page.get_attribute(sel, "title")
                assert title_attr and len(title_attr.strip()) > 10, f"Missing tooltip on {sel}"

            assert page.is_hidden("#uninit-repo-banner")
            page.evaluate("() => renderState({ ...currentRepoState, initialized: false })")
            page.wait_for_selector("#uninit-repo-banner:not(.hidden)")
            assert "Repository Not Initialized" in page.locator("#uninit-repo-banner").inner_text()
            page.evaluate("() => fetchStatus()")
            page.wait_for_selector("#uninit-repo-banner", state="hidden")
            print("✓ 3. Beginner tooltips and uninitialized repository banner guidance verified.")

            # 4. Upload Target Folder selector (default root + nested subfolder upload)
            assert page.input_value("#upload-target-folder") == ""
            page.set_input_files("#fileUploadInput", str(root_upload))
            page.wait_for_selector("#workspace-files-list > div[data-file-path='root_upload.txt']")

            page.click("#btn-new-folder")
            page.wait_for_selector("#workspace-path-modal:not(.hidden)")
            page.fill("#path-modal-input", "uploads_sub")
            page.click("#btn-path-modal-submit")
            page.wait_for_selector("#workspace-files-list div[data-folder='uploads_sub']")
            page.wait_for_function("() => Array.from(document.getElementById('upload-target-folder').options).some(o => o.value === 'uploads_sub')")

            page.select_option("#upload-target-folder", "uploads_sub")
            page.set_input_files("#fileUploadInput", str(nested_upload))
            page.wait_for_selector("#workspace-files-list div[data-file-path='uploads_sub/nested_upload.txt']")
            print("✓ 4. Default root upload and optional nested target-folder upload verified.")

            # Confirm /login suppresses welcome banner while auth modal is open
            page.evaluate("() => localStorage.removeItem('bl_tour_completed_v1')")
            page.goto(f"{SERVER_URL}/login")
            page.wait_for_selector("#auth-modal:not(.hidden)")
            assert page.is_hidden("#tour-welcome-banner")

            # 5. Mobile (390x844): Welcome prompt + Tour card + 0px horizontal overflow
            page.set_viewport_size({"width": 390, "height": 844})
            page.goto(f"{SERVER_URL}/workspace")
            page.wait_for_load_state("networkidle")
            page.wait_for_selector("#tour-welcome-banner:not(.hidden)")
            ov_mob1 = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
            assert ov_mob1 <= 0, f"Mobile welcome horizontal overflow: {ov_mob1}px"

            page.click("#btn-start-tour")
            page.wait_for_selector("#guided-tour-card:not(.hidden)")
            ov_mob2 = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
            assert ov_mob2 <= 0, f"Mobile tour horizontal overflow: {ov_mob2}px"
            page.click("#btn-tour-skip")
            page.wait_for_selector("#guided-tour-card", state="hidden")
            print("✓ 5. Auth-modal suppression & Mobile (390x844) responsiveness with 0px overflow verified.")

            ctx.close()
            browser.close()

        assert len(console_errors) == 0, f"Console errors: {console_errors}"
        assert len(failed_reqs) == 0, f"Failed requests: {failed_reqs}"
        print("\n" + "=" * 72)
        print("ALL PHASE 5 STEP 4 BROWSER VERIFICATION CHECKS PASSED!")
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
        tmp_upload_dir.cleanup()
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
