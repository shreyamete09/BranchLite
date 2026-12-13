import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent.parent
ARTIFACT_DIR = Path(r"C:\Users\SHREYA\.gemini\antigravity\brain\284b5d41-b535-4bfb-bf52-9f414f562735")
SERVER_URL = "http://127.0.0.1:5000"


def main():
    proc = subprocess.Popen(
        [sys.executable, str(BASE_DIR / "gui" / "server.py")],
        cwd=str(BASE_DIR),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(30):
            try:
                with urllib.request.urlopen(f"{SERVER_URL}/", timeout=2) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.5)
        else:
            raise RuntimeError("Server did not start")

        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)

            # 1. Desktop Verification (1280x800)
            ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            page = ctx.new_page()
            console_errors = []
            failed_reqs = []
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            page.on("response", lambda res: failed_reqs.append((res.status, res.url)) if res.status >= 400 else None)

            page.goto(f"{SERVER_URL}/demo")
            page.wait_for_load_state("networkidle")
            page.wait_for_selector("#video-player-container:not(.hidden)")
            page.wait_for_function("() => { const v = document.getElementById('demo-tutorial-video'); return v && v.readyState >= 1 && v.duration > 500; }")

            vid_info = page.evaluate("""() => {
                const v = document.getElementById('demo-tutorial-video');
                const r = v.getBoundingClientRect();
                const tr = v.textTracks && v.textTracks.length ? v.textTracks[0] : null;
                return {
                    duration: v.duration,
                    videoWidth: v.videoWidth,
                    videoHeight: v.videoHeight,
                    controls: v.controls,
                    top: r.top,
                    bottom: r.bottom,
                    trackCount: v.textTracks ? v.textTracks.length : 0,
                    trackMode: tr ? tr.mode : null,
                    trackLang: tr ? tr.language : null,
                    scrollWidth: document.documentElement.scrollWidth,
                    innerWidth: window.innerWidth,
                };
            }""")
            print("Desktop video info:", json.dumps(vid_info, indent=2))
            assert vid_info["duration"] > 580 and vid_info["duration"] < 600
            assert vid_info["videoWidth"] == 1280 and vid_info["videoHeight"] == 720
            assert vid_info["controls"] is True
            assert vid_info["trackCount"] >= 1 and vid_info["trackMode"] == "showing"
            assert vid_info["scrollWidth"] <= vid_info["innerWidth"] + 2

            # Play / Pause verification
            page.click("#btn-video-playpause")
            page.wait_for_function("() => document.getElementById('demo-tutorial-video').currentTime > 0.2", timeout=6000)
            playing = page.evaluate("() => { const v = document.getElementById('demo-tutorial-video'); return { paused: v.paused, time: v.currentTime }; }")
            print("After Play:", playing)
            assert playing["paused"] is False and playing["time"] > 0.2

            page.click("#btn-video-playpause")
            paused = page.evaluate("() => document.getElementById('demo-tutorial-video').paused")
            assert paused is True

            # Mute / Unmute & Volume verification
            page.click("#btn-video-mute")
            assert page.evaluate("() => document.getElementById('demo-tutorial-video').muted") is True
            page.click("#btn-video-mute")
            assert page.evaluate("() => document.getElementById('demo-tutorial-video').muted") is False

            # CC toggle verification
            page.click("#btn-video-cc")
            assert page.evaluate("() => document.getElementById('demo-tutorial-video').textTracks[0].mode") == "hidden"
            page.click("#btn-video-cc")
            assert page.evaluate("() => document.getElementById('demo-tutorial-video').textTracks[0].mode") == "showing"

            # Chapter jump + caption sync verification (Chapter 5: 4:24 = 264.79s)
            ch5_btn = page.locator("#video-chapters-grid button").nth(4)
            ch5_btn.click()
            time.sleep(1.0)
            page.click("#btn-video-playpause")  # pause cleanly for screenshot & deterministic time check
            seek_state = page.evaluate("""() => {
                const v = document.getElementById('demo-tutorial-video');
                return {
                    currentTime: v.currentTime,
                    captionTime: document.getElementById('live-caption-time').textContent,
                    captionText: document.getElementById('live-caption-text').textContent,
                    statusPill: document.getElementById('video-status-pill').textContent,
                };
            }""")
            print("After Chapter 5 seek:", json.dumps(seek_state, indent=2))
            assert seek_state["currentTime"] >= 264.0
            assert "commit" in seek_state["captionText"].lower() or "staged" in seek_state["captionText"].lower()

            # Reset to 0 for clean hero screenshot
            page.locator("#video-chapters-grid button").nth(0).click()
            time.sleep(0.6)
            page.evaluate("() => document.getElementById('demo-tutorial-video').pause()")
            page.evaluate("() => window.scrollTo(0, 0)")
            time.sleep(0.3)
            ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
            desktop_shot = ARTIFACT_DIR / "demo_video_desktop.png"
            page.screenshot(path=str(desktop_shot), full_page=False)

            # Secondary Practice Mode verification (brief smoke check + delete session)
            page.click("#btn-start-practicing-hero")
            page.wait_for_selector("#demo-practice-view:not(.hidden)")
            page.wait_for_function("() => !!localStorage.getItem('bl_demo_session_id')")
            sid = page.evaluate("() => localStorage.getItem('bl_demo_session_id')")
            page.click("#btn-demo-init")
            page.wait_for_function("() => document.getElementById('branch-label').textContent !== 'Not Initialized'")
            page.click("#btn-back-to-video")
            page.wait_for_selector("#demo-landing-view:not(.hidden)")

            # Clean up created temporary demo session via API
            req = urllib.request.Request(
                f"{SERVER_URL}/api/demo/close",
                data=json.dumps({"session_id": sid}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            urllib.request.urlopen(req, timeout=5)

            # Check /, /login, /signup, /workspace for zero errors
            for route in ["/", "/login", "/signup", "/workspace"]:
                page.goto(f"{SERVER_URL}{route}")
                page.wait_for_load_state("networkidle")

            ctx.close()

            # 2. Mobile Verification (390x844)
            m_ctx = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True)
            m_page = m_ctx.new_page()
            m_page.on("console", lambda msg: console_errors.append(f"[mobile] {msg.text}") if msg.type == "error" else None)
            m_page.on("response", lambda res: failed_reqs.append((res.status, res.url)) if res.status >= 400 else None)

            m_page.goto(f"{SERVER_URL}/demo")
            m_page.wait_for_load_state("networkidle")
            m_page.wait_for_selector("#video-player-container:not(.hidden)")
            m_page.wait_for_function("() => { const v = document.getElementById('demo-tutorial-video'); return v && v.readyState >= 1 && v.duration > 500; }")
            mob_info = m_page.evaluate("""() => ({
                scrollWidth: document.documentElement.scrollWidth,
                innerWidth: window.innerWidth,
                duration: document.getElementById('demo-tutorial-video').duration,
                chaptersCount: document.querySelectorAll('#video-chapters-grid button').length
            })""")
            print("Mobile info:", json.dumps(mob_info, indent=2))
            assert mob_info["scrollWidth"] <= mob_info["innerWidth"] + 2
            assert mob_info["chaptersCount"] == 9
            mobile_shot = ARTIFACT_DIR / "demo_video_mobile.png"
            m_page.screenshot(path=str(mobile_shot), full_page=False)
            m_ctx.close()
            browser.close()

            print("Console errors:", console_errors)
            print("Failed requests:", failed_reqs)
            assert len(console_errors) == 0, f"Console errors found: {console_errors}"
            assert len(failed_reqs) == 0, f"Failed requests found: {failed_reqs}"
            print("ALL BROWSER VERIFICATION CHECKS PASSED!")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


if __name__ == "__main__":
    main()
