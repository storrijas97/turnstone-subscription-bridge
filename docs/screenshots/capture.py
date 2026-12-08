"""Capture the Turnstone Models > Subscriptions screenshots used in the README.

Runs in mcr.microsoft.com/playwright/python against a live console:
    docker run --rm --network host -e TS_TOKEN=ts_... -e CONSOLE=https://127.0.0.1 \
      -v "$PWD/docs/screenshots:/out" mcr.microsoft.com/playwright/python:v1.55.0-noble \
      python /out/capture.py

Account emails in the status response are replaced with a placeholder before the
page renders. The sign-in screenshots use a modified status (signed out) so the
sign-in controls are visible; nothing is changed on the server.
"""

import json
import os

from playwright.sync_api import Route, sync_playwright

CONSOLE = os.environ.get("CONSOLE", "https://127.0.0.1")
TOKEN = os.environ["TS_TOKEN"]
OUT = os.environ.get("OUT", "/out")
PLACEHOLDER = "you@example.com"


def masked_status(route: Route, signed_out: tuple[str, ...] = ()) -> None:
    resp = route.fetch()
    data = resp.json()
    for backend in ("chatgpt", "claude"):
        info = data.get(backend) or {}
        if info.get("email"):
            info["email"] = PLACEHOLDER
        if backend in signed_out:
            info["signed_in"] = False
            info["models"] = []
    route.fulfill(response=resp, body=json.dumps(data), headers={**resp.headers, "content-type": "application/json"})


def main() -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch()
        # Tall enough that the whole Subscriptions panel fits without the pane scrolling.
        ctx = browser.new_context(ignore_https_errors=True, viewport={"width": 1280, "height": 2000},
                                  device_scale_factor=2, color_scheme="dark")
        login = ctx.request.post(f"{CONSOLE}/v1/api/auth/login", data={"token": TOKEN})
        assert login.ok, login.status
        page = ctx.new_page()
        page.add_init_script("window.open = () => null;")

        def load_console() -> None:
            # The console keeps an event stream open, so wait for its scripts, not network idle.
            page.goto(f"{CONSOLE}/", wait_until="load")
            page.wait_for_function("typeof showAdmin === 'function' && typeof switchModelsSection === 'function'")
            page.wait_for_timeout(1500)

        def open_subscriptions() -> None:
            load_console()
            page.evaluate("showAdmin('models')")
            page.evaluate("switchModelsSection('models-subscriptions')")
            page.wait_for_selector("#subs-content input[type=checkbox], #subs-content button", timeout=30000)
            page.wait_for_timeout(800)

        # 1. Overview: real status and models, emails masked.
        page.route("**/v1/api/admin/subscriptions*", lambda r: masked_status(r))
        open_subscriptions()
        page.locator("#admin-models").screenshot(path=f"{OUT}/subscriptions-overview.png")

        # 2. ChatGPT sign-in in progress (paste-back box).
        page.unroute("**/v1/api/admin/subscriptions*")
        page.route("**/v1/api/admin/subscriptions*", lambda r: masked_status(r, ("chatgpt",)))
        page.route("**/v1/api/admin/subscriptions/chatgpt/login/start", lambda r: r.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"authorize_url": "https://auth.openai.com/api/accounts/authorize?...", "expires_in": 900})))
        open_subscriptions()
        page.get_by_role("button", name="Sign in with ChatGPT").click()
        page.wait_for_selector("#subs-chatgpt-redirect")
        page.fill("#subs-chatgpt-redirect", "http://127.0.0.1:1455/auth/callback?code=...&state=...&client_id=...")
        page.locator("#subs-content > div").first.screenshot(path=f"{OUT}/subscriptions-chatgpt-sign-in.png")

        # 3. Claude signed out: the terminal sign-in instructions.
        page.unroute("**/v1/api/admin/subscriptions*")
        page.route("**/v1/api/admin/subscriptions*", lambda r: masked_status(r, ("claude",)))
        open_subscriptions()
        page.locator("#subs-content > div").nth(1).screenshot(path=f"{OUT}/subscriptions-claude-signed-out.png")

        # 4. Settings > Subscriptions.
        page.unroute("**/v1/api/admin/subscriptions*")
        load_console()
        page.evaluate("showAdmin('settings')")
        section = page.locator('.settings-section[data-section="subscriptions"]')
        section.wait_for(timeout=30000)
        section.locator(".settings-section-header").click()  # sections start collapsed
        page.wait_for_timeout(500)
        section.scroll_into_view_if_needed()
        section.screenshot(path=f"{OUT}/settings-subscriptions.png")
        browser.close()
    print("ok")


if __name__ == "__main__":
    main()
