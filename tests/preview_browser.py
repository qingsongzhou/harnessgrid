"""Exercise the exact README preview server with its untouched default roster."""
import os
import re
import signal
import subprocess
import sys

from playwright.sync_api import expect, sync_playwright

with subprocess.Popen([os.environ.get("PREVIEW_PYTHON", sys.executable), "scripts/preview_card.py"],
                      env=dict(os.environ, PYTHONPATH="src"), stdout=subprocess.PIPE, text=True) as proc:
    try:
        url = proc.stdout.readline().strip()
        assert url.startswith("http://127.0.0.1:"), url
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome")
            page = browser.new_page()
            page.goto(url)
            frame = page.frame_locator("iframe")
            body = frame.locator("body")
            try:
                frame.get_by_role("button", name=re.compile("确认并开始|Confirm and start")).first.click(timeout=10000)
                expect(body).to_contain_text(re.compile("评审已完成|Review complete"), timeout=20000)
                expect(body).to_contain_text("Rescue")
                expect(body).to_contain_text(re.compile(r"2\s*/\s*3"))
                if os.environ.get("PREVIEW_SCREENSHOT"):
                    page.screenshot(path=os.environ["PREVIEW_SCREENSHOT"], full_page=True)
                print("PASS: preview completed with Rescue and 2/3 reviews")
            except Exception:
                print(body.inner_text()[:1400])
                raise
            finally:
                browser.close()
    finally:
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
