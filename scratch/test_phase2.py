import io
import json
import re
import sys
import time
from html.parser import HTMLParser
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR / "gui"))
import collaborate_db as db
from server import BranchLiteHandler


class LinkAndIdParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = set()
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        attr_dict = dict(attrs)
        if "id" in attr_dict:
            self.ids.add(attr_dict["id"])
        if tag == "a" and "href" in attr_dict:
            self.hrefs.append(attr_dict["href"])


def simulate_get(path, token=None):
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    wfile = io.BytesIO()
    status_holder = {"code": 200}
    resp_headers = {}

    handler = BranchLiteHandler.__new__(BranchLiteHandler)
    handler.rfile = io.BytesIO(b"")
    handler.wfile = wfile
    handler.headers = headers
    handler.path = path
    handler.command = "GET"
    handler.send_response = lambda code, msg=None: status_holder.__setitem__("code", code)
    handler.send_header = lambda k, v: resp_headers.__setitem__(k, v)
    handler.end_headers = lambda: None
    handler.send_error = lambda code, msg=None, exp=None: (
        status_holder.__setitem__("code", code),
        wfile.write(json.dumps({"error": msg or f"HTTP {code}"}).encode("utf-8")),
    )
    handler.do_GET()
    return status_holder["code"], resp_headers, wfile.getvalue().decode("utf-8", errors="replace")


def simulate_post(path, body_dict, token=None):
    raw = json.dumps(body_dict).encode("utf-8")
    headers = {"Content-Type": "application/json", "Content-Length": str(len(raw))}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    wfile = io.BytesIO()
    status_holder = {"code": 200}

    handler = BranchLiteHandler.__new__(BranchLiteHandler)
    handler.rfile = io.BytesIO(raw)
    handler.wfile = wfile
    handler.headers = headers
    handler.path = path
    handler.command = "POST"
    handler.send_response = lambda code, msg=None: status_holder.__setitem__("code", code)
    handler.send_header = lambda k, v: None
    handler.end_headers = lambda: None
    handler.send_error = lambda code, msg=None, exp=None: (
        status_holder.__setitem__("code", code),
        wfile.write(json.dumps({"error": msg or f"HTTP {code}"}).encode("utf-8")),
    )
    handler.do_POST()
    return status_holder["code"], json.loads(wfile.getvalue().decode("utf-8"))


def run_tests():
    print("=" * 70)
    print("BranchLite Phase 2: Public Landing Page & Routing Verification")
    print("=" * 70)

    db.init_db()

    # 1. Landing page opens without login
    code, hdrs, landing_html = simulate_get("/")
    assert code == 200, f"Expected 200 for GET /, got {code}"
    assert "text/html" in hdrs.get("Content-Type", "")
    assert "Version Control." in landing_html and "Simplified." in landing_html
    assert "Powered by a Custom C++17 Engine" in landing_html
    assert "https://github.com/shreyamete09/BranchLite" in landing_html
    assert "alice-core" not in landing_html and "bob-analytics" not in landing_html
    print("✓ Test 1: Landing page at / serves cleanly without login & leaks no private repos.")

    # 2. All internal navigation links & anchors on landing page resolve
    parser = LinkAndIdParser()
    parser.feed(landing_html)
    for href in parser.hrefs:
        if href.startswith("#"):
            target_id = href[1:]
            assert target_id in parser.ids, f"Broken anchor link #{target_id} in landing.html"
        elif href.startswith("/"):
            r_code, _, _ = simulate_get(href)
            assert r_code == 200, f"Broken internal route {href} (HTTP {r_code})"
    print(f"✓ Test 2: Verified all {len(parser.hrefs)} navigation/CTA links in landing.html.")

    # 3 & 4. Login, Signup, Workspace, and Demo routes remain accessible
    for route in ("/login", "/signup", "/register", "/workspace", "/index.html"):
        r_code, r_hdrs, body = simulate_get(route)
        assert r_code == 200, f"Route {route} failed with {r_code}"
        assert "BranchLite" in body and "auth-modal" in body, f"Route {route} did not serve studio app"
    d_code, _, d_body = simulate_get("/demo")
    assert d_code == 200 and "BranchLite Interactive Demo" in d_body, "Route /demo did not serve interactive demo"
    print("✓ Tests 3 & 4: /login, /signup, /register, /workspace, /index.html, and /demo all return HTTP 200.")

    # 5, 6, 7, 8. Existing login, signup, authenticated repositories, and API requests still work
    uname = f"p2user_{int(time.time())}"
    st, reg = simulate_post("/api/auth/register", {
        "username": uname,
        "display_name": "Phase 2 Tester",
        "password": "TestPassword123!"
    })
    assert st == 200 and reg.get("success"), f"Register failed: {reg}"
    token = reg["token"]

    st, login = simulate_post("/api/auth/login", {"username": uname, "password": "TestPassword123!"})
    assert st == 200 and login.get("success"), f"Login failed: {login}"

    st, _, me_raw = simulate_get("/api/auth/me", token=token)
    me = json.loads(me_raw)
    assert st == 200 and me.get("authenticated") is True

    st, repo_res = simulate_post("/api/collab/repo_create", {"name": "p2-repo", "description": "test"}, token=token)
    assert st == 200 and repo_res.get("success")

    st, _, repos_raw = simulate_get("/api/collab/repos", token=token)
    repos = json.loads(repos_raw)
    assert st == 200 and len(repos.get("repositories", [])) >= 1
    print("✓ Tests 5, 6, 7 & 8: Auth (register/login/me), repository creation, listing, and API endpoints verified.")

    # 9. Guest workspace still works
    st, _, guest_raw = simulate_get("/api/status")
    guest = json.loads(guest_raw)
    assert st == 200 and guest.get("initialized") is True and guest.get("repo_id") == "guest_default"
    print("✓ Test 9: Unauthenticated guest workspace (/api/status) works in isolated guest folder.")

    # 10. run_gui.bat verification
    bat_text = (BASE_DIR / "run_gui.bat").read_text(encoding="utf-8")
    assert "http://127.0.0.1:5000" in bat_text and "python gui\\server.py" in bat_text
    print("✓ Test 10: run_gui.bat verified intact (starts gui\\server.py and opens http://127.0.0.1:5000).")

    # 11. Static check for reduced-motion, responsive breakpoints, and color tokens
    assert "prefers-reduced-motion" in landing_html
    assert "mobile-menu-btn" in landing_html
    assert "#5B3CC4" in landing_html and "#FAF9FF" in landing_html and "#1E1B2E" in landing_html
    print("✓ Test 11: Responsive mobile toggle, reduced-motion support, and design palette verified.")

    print("\n" + "=" * 70)
    print("ALL PHASE 2 VERIFICATION TESTS PASSED!")
    print("=" * 70)


if __name__ == "__main__":
    run_tests()
