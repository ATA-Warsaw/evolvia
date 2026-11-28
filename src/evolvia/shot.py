"""Take a screenshot of one game version. Runs INSIDE the Playwright container (docker --network none):

    /game   the version's files (read-only): index.html, game/, milestones.json
    /out    where thumb.png is written

Serves /game on 127.0.0.1 (loopback works without a network), opens it in headless Chromium, plays a few seconds
with the arrow keys so something is happening, and saves the game canvas.
"""

import functools
import http.server
import sys
import threading

from playwright.sync_api import sync_playwright

PORT = 8765
handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory="/game")
handler.log_message = lambda *a: None
server = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), handler)
threading.Thread(target=server.serve_forever, daemon=True).start()

with sync_playwright() as p:
    browser = p.chromium.launch(args=["--no-sandbox"])  # the container is the sandbox
    page = browser.new_page(viewport={"width": 960, "height": 640}, device_scale_factor=1)
    page.goto(f"http://127.0.0.1:{PORT}/index.html?seed=7", wait_until="load", timeout=15000)
    page.wait_for_timeout(500)
    canvas = page.locator("canvas").first
    target = canvas if canvas.count() else page
    try:
        target.click(timeout=2000)
    except Exception:  # noqa: BLE001 — some games have nothing to click; the keys still reach the page
        pass
    for key, ms in (("ArrowRight", 700), ("ArrowDown", 500), ("ArrowLeft", 600), ("ArrowUp", 400)):
        page.keyboard.down(key)
        page.wait_for_timeout(ms)
        page.keyboard.up(key)
    page.wait_for_timeout(300)
    target.screenshot(path="/out/thumb.png", timeout=5000)
    browser.close()
server.shutdown()
sys.exit(0)
