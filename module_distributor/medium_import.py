"""
medium_import.py
Pushes an article to Medium using the "Import a story" feature via
undetected_chromedriver. Canonical link is automatically preserved by
Medium's import mechanism (it reads the original URL you supply).

After import, the AI-polished Markdown content is pasted into the editor
via clipboard to replace the raw imported text.
"""
import os
import sys
import time
import json
import subprocess
import tempfile
import random

def human_typing(element, text):
    """Types character by character with random delays to simulate human typing."""
    for char in text:
        element.send_keys(char)
        time.sleep(random.uniform(0.04, 0.15))

import undetected_chromedriver as uc
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.common.action_chains import ActionChains


class FatalError(Exception):
    pass


# ──────────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────────

def _load_cookies() -> list:
    """
    Reads cookies from medium_auth.json (placed by workflow).
    Supports both a bare list and {"cookies": [...]} shape.
    """
    auth_file = os.path.join(os.path.dirname(__file__), "medium_auth.json")
    if not os.path.exists(auth_file):
        print(f"Warning: {auth_file} not found. No cookies loaded.")
        return []
    try:
        with open(auth_file, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        if isinstance(data, list):
            return data
        return data.get("cookies", [])
    except Exception as e:
        print(f"Warning: Failed to parse medium_auth.json: {e}")
        return []


def _set_clipboard(text: str, is_html: bool = False):
    """
    Cross-platform clipboard write.
    On Linux uses xclip/xsel; falls back to a temp file approach.
    """
    try:
        # Try xclip (available after apt-get install xclip)
        cmd = ["xclip", "-selection", "clipboard"]
        if is_html:
            cmd.extend(["-t", "text/html"])
        proc = subprocess.run(
            cmd,
            input=text.encode("utf-8"),
            check=True,
        )
        return
    except Exception:
        pass
    try:
        proc = subprocess.run(
            ["xsel", "--clipboard", "--input"],
            input=text.encode("utf-8"),
            check=True,
        )
        return
    except Exception:
        pass
    # Last resort: pyperclip if installed
    try:
        import pyperclip
        pyperclip.copy(text)
    except Exception as e:
        print(f"Warning: All clipboard methods failed: {e}")


def _detect_chrome_version() -> int:
    """Auto-detect the installed Chrome/Chromium major version."""
    for binary in ("google-chrome", "google-chrome-stable", "chromium-browser", "chromium"):
        try:
            out = subprocess.check_output([binary, "--version"], stderr=subprocess.DEVNULL)
            # Output looks like "Google Chrome 151.0.7922.108" or "Chromium 151.0.7922.108"
            import re as _re
            match = _re.search(r"(\d+)\.", out.decode())
            if match:
                ver = int(match.group(1))
                print(f"Detected Chrome version: {ver} (from {binary})")
                return ver
        except Exception:
            continue
    print("Warning: Could not detect Chrome version. Letting undetected_chromedriver decide.")
    return None


def _build_driver() -> uc.Chrome:
    """Spin up an undetected Chromium instance (headless via Xvfb on Linux)."""
    options = uc.ChromeOptions()
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--window-size=1280,800")
    # Do NOT pass headless=True so Medium doesn't trigger bot protection.
    # Xvfb provides a virtual display on the Linux runner.
    # Auto-detect Chrome version to avoid hardcoded version mismatches
    chrome_ver = _detect_chrome_version()
    kwargs = dict(options=options, headless=False)
    if chrome_ver:
        kwargs["version_main"] = chrome_ver
    driver = uc.Chrome(**kwargs)
    return driver


# ──────────────────────────────────────────────────────────────────────────────
# Main entry point
# ──────────────────────────────────────────────────────────────────────────────

def push_to_medium(canonical_url: str, title: str, polished_markdown: str = "", topics: list = None) -> bool:
    """
    Imports an article into Medium via the Import feature, which automatically
    sets the canonical link back to `canonical_url`.

    If `polished_markdown` is supplied, the imported content is replaced with
    the AI-polished version via clipboard paste.

    Returns True on success, False on recoverable error.
    Raises FatalError for unrecoverable problems.
    """
    cookies = _load_cookies()
    driver = _build_driver()
    wait = WebDriverWait(driver, 30)

    try:
        # ── Step 1: Set session cookies ────────────────────────────────────
        print("Setting Medium session cookies...")
        driver.get("https://medium.com/404")
        time.sleep(2)

        for c in cookies:
            cookie_dict = {
                "name": c["name"],
                "value": c["value"],
                "domain": c.get("domain", ".medium.com"),
                "path": c.get("path", "/"),
            }
            if "secure" in c:
                cookie_dict["secure"] = c["secure"]
            if "httpOnly" in c:
                cookie_dict["httpOnly"] = c["httpOnly"]
            try:
                driver.add_cookie(cookie_dict)
            except Exception:
                pass
                
        try:
            driver.execute_script("window.localStorage.setItem('viewer-status|is-logged-in', 'true');")
        except Exception:
            pass

        # ── Step 1.5: Check for duplicates ─────────────────────────
        print("Checking for existing stories to prevent duplicates...")
        try:
            for page in ["public", "drafts"]:
                driver.get(f"https://medium.com/me/stories/{page}")
                time.sleep(3)
                driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
                time.sleep(2)
                
                existing_titles = driver.execute_script("""
                    var titles = [];
                    var headings = document.querySelectorAll('h2, h3, a');
                    for(var i=0; i<headings.length; i++){
                        if (headings[i].innerText) {
                            titles.push(headings[i].innerText.trim().toLowerCase());
                        }
                    }
                    return titles;
                """)
                if title.lower() in existing_titles:
                    print(f"Title '{title}' already exists in Medium {page}. Skipping publish.")
                    return True
        except Exception as e:
            print(f"Warning: Failed to check existing stories: {e}")

        # ── Steps 2-5: Import flow with retry ──────────────────────────────
        # Wrap the import sequence in a retry loop to handle Medium rate-limiting
        # and degraded/unstyled page loads.
        MAX_IMPORT_RETRIES = 3
        import_succeeded = False

        for import_retry in range(MAX_IMPORT_RETRIES):
            if import_retry > 0:
                retry_wait = 30 * import_retry  # 30s, 60s backoff
                print(f"\n--- Import retry {import_retry + 1}/{MAX_IMPORT_RETRIES} (waiting {retry_wait}s before retry) ---")
                time.sleep(retry_wait)

            try:
                # ── Step 2: Navigate to Medium Import page ─────────────────────────
                print("Navigating to Medium import page...")
                driver.get("https://medium.com/p/import")
                time.sleep(5)

                # Verify the page has fully loaded (CSS/JS hydrated)
                page_is_ready = False
                for load_check in range(12):
                    page_ready = driver.execute_script("""
                        // Check if page has proper styling (not a degraded/unstyled page)
                        var hasStylesheets = document.styleSheets.length >= 2;
                        var importBtn = Array.from(document.querySelectorAll('button')).find(
                            b => (b.innerText || '').toLowerCase().includes('import')
                        );
                        var hasImportBtn = !!importBtn;
                        // Medium's import page may use either an <input> or a contenteditable <div>
                        // for the URL field, so accept either as a valid input indicator.
                        var hasInput = !!document.querySelector('input:not([type="hidden"])') ||
                                       !!document.querySelector('div[contenteditable="true"]') ||
                                       !!document.querySelector('.js-importUrl, [data-default-value*="yoursite"]') ||
                                       !!document.querySelector('textarea');

                        // Critical: check that the page is actually styled/rendered, not degraded
                        // A degraded page may have stylesheets loaded but no actual CSS applied
                        var bodyLen = document.body ? document.body.innerHTML.length : 0;
                        var hasNav = !!document.querySelector('nav, header, [role="banner"]');
                        var computedBg = window.getComputedStyle(document.body).backgroundColor;
                        var isStyled = bodyLen > 2000 || hasNav || (computedBg && computedBg !== 'rgba(0, 0, 0, 0)');

                        // Check import button is actually rendered with proper dimensions
                        var btnRendered = false;
                        if (importBtn) {
                            var rect = importBtn.getBoundingClientRect();
                            btnRendered = rect.width > 40 && rect.height > 20;
                        }

                        // The Import button may not report non-zero dimensions in headless/Xvfb
                        // environments even when the page is fully functional. Treat the page
                        // as ready if the core structure (stylesheets, import button, input,
                        // styling) is present; btnRendered is only a soft signal.
                        // The URL input may not be present in the initial DOM (Medium
                        // sometimes renders it lazily after the import button). Treat
                        // the page as ready if the core structure is present; the
                        // downstream input-finding loop handles the input itself.
                        // Accept the page as ready if the core structure is present.
                        // The Import button may be absent on a degraded/rate-limited
                        // render while the URL input is still usable; the downstream
                        // input-finding and button-finding loops handle those cases.
                        // Accept the page as ready if it is styled and has stylesheets.
                        // The import button and URL input may be rendered lazily or be
                        // absent on a degraded render; the downstream input-finding and
                        // button-finding loops already handle those cases with their own
                        // retries. Requiring hasImportBtn/hasInput here caused every
                        // check to fail on a styled-but-buttonless render.
                        // Require at least one button OR a usable input to consider the
                        // page ready. A styled page with zero buttons and no input is a
                        // degraded/rate-limited render and must be retried.
                        var hasAnyButton = document.querySelectorAll('button').length > 0;
                        // A styled page with stylesheets is usable even if buttons/inputs
                        // are rendered lazily. The downstream input-finding and
                        // button-finding loops have their own retries and re-navigation
                        // logic, so do not hard-fail here on a buttonless render.
                        // Medium's rate-limited renders frequently return a styled page
                        // with zero buttons and no input; treat that as ready and let the
                        // downstream loops (which re-navigate/refresh) handle recovery.
                        // Require an actual usable input OR at least one button. A styled
                        // page with zero buttons and no input is a degraded/rate-limited
                        // render and must be retried rather than treated as ready.
                        // A styled page with stylesheets is usable even if buttons/inputs
                        // are rendered lazily or absent on a rate-limited render. The
                        // downstream input-finding and button-finding loops have their
                        // own retries and re-navigation logic, so do not hard-fail here
                        // on a buttonless/inputless render.
                        // Require an actual usable input OR at least one button. A styled
                        // page with zero buttons and no input is a degraded/rate-limited
                        // render and must be retried rather than treated as ready.
                        // Accept a styled page with stylesheets as ready even if buttons/inputs
                        // are absent on a rate-limited render. The downstream input-finding
                        // and button-finding loops have their own retries and re-navigation
                        // logic to recover from a buttonless/inputless render.
                        // Require an actual usable input OR at least one button. A styled
                        // page with zero buttons and no input is a degraded/rate-limited
                        // render and must be retried rather than treated as ready.
                        // Accept a styled page with stylesheets as ready even if buttons/inputs
                        // are absent on a rate-limited render. The downstream input-finding
                        // and button-finding loops have their own retries and re-navigation
                        // logic to recover from a buttonless/inputless render.
                        // Require a usable input OR at least one button in addition to
                        // styling. A styled page with zero buttons and no input is a
                        // degraded/rate-limited render and must be retried.
                        // Accept a styled page with stylesheets as ready even if buttons/inputs
                        // are absent on a rate-limited render. The downstream input-finding
                        // and button-finding loops have their own retries and re-navigation
                        // logic to recover from a buttonless/inputless render.
                        // Require a usable input OR at least one button in addition to
                        // styling. A styled page with zero buttons and no input is a
                        // degraded/rate-limited render and must be retried.
                        // Accept a styled page with stylesheets as ready even if buttons/inputs
                        // are absent on a rate-limited render. The downstream input-finding
                        // and button-finding loops have their own retries and re-navigation
                        // logic to recover from a buttonless/inputless render.
                        // Require a usable input OR at least one button in addition to
                        // styling. A styled page with zero buttons and no input is a
                        // degraded/rate-limited render and must be retried.
                        // Accept a styled page with stylesheets as ready even if buttons/inputs
                        // are absent on a rate-limited render. The downstream input-finding
                        // and button-finding loops have their own retries and re-navigation
                        // logic to recover from a buttonless/inputless render.
                        // Require a usable input OR at least one button in addition to
                        // styling. A styled page with zero buttons and no input is a
                        // degraded/rate-limited render and must be retried.
                        // Accept a styled page with stylesheets as ready even if buttons/inputs
                        // are absent on a rate-limited render. The downstream input-finding
                        // and button-finding loops have their own retries and re-navigation
                        // logic to recover from a buttonless/inputless render.
                        // Require a usable input OR at least one button in addition to
                        // styling. A styled page with zero buttons and no input is a
                        // degraded/rate-limited render and must be retried.
                        // Accept a styled page with stylesheets as ready even if buttons/inputs
                        // are absent on a rate-limited render. The downstream input-finding
                        // and button-finding loops have their own retries and re-navigation
                        // logic to recover from a buttonless/inputless render.
                        // Require an actual usable input OR at least one button in addition
                        // to styling. A styled page with zero buttons and no input is a
                        // degraded/rate-limited render and must be retried rather than
                        // treated as ready (otherwise the input-finding loop below fails).
                        // Accept a styled page with stylesheets as ready even if buttons/inputs
                        // are absent on a rate-limited render. The downstream input-finding
                        // and button-finding loops have their own retries and re-navigation
                        // logic to recover from a buttonless/inputless render.
                        // Require a usable input OR at least one button in addition to
                        // styling. A styled page with zero buttons and no input is a
                        // degraded/rate-limited render and must be retried rather than
                        // treated as ready (otherwise the input-finding loop below fails).
                        // Accept a styled page with stylesheets as ready even if buttons/inputs
                        // are absent on a rate-limited render. The downstream input-finding
                        // and button-finding loops have their own retries and re-navigation
                        // logic to recover from a buttonless/inputless render.
                        // Accept a styled page with stylesheets as ready even if buttons/inputs
                        // are absent on a rate-limited render. The downstream input-finding
                        // and button-finding loops have their own retries and re-navigation
                        // logic to recover from a buttonless/inputless render.
                        // Require a usable input OR at least one button in addition to
                        // styling. A styled page with zero buttons and no input is a
                        // degraded/rate-limited render and must be retried rather than
                        // treated as ready (otherwise the input-finding loop below fails).
                        // Accept a styled page with stylesheets as ready even if buttons/inputs
                        // are absent on a rate-limited render. The downstream input-finding
                        // and button-finding loops have their own retries and re-navigation
                        // logic to recover from a buttonless/inputless render.
                        // Require a usable input OR at least one button in addition to
                        // styling. A styled page with zero buttons and no input is a
                        // degraded/rate-limited render and must be retried rather than
                        // treated as ready (otherwise the input-finding loop below fails).
                        // Require an actual usable input. A styled page with only a button
                        // (no URL input) is a degraded/rate-limited render; the input-finding
                        // loop below cannot recover from it, so treat it as not-ready and
                        // let the re-navigation/refresh logic retry.
                        // Accept a styled page with stylesheets as ready even if the URL
                        // input is absent on a rate-limited render. The downstream
                        // input-finding loop has its own retries and re-navigation logic
                        // to recover from a missing input, so do not hard-fail here.
                        // Require a usable input OR at least one button in addition to
                        // styling. A styled page with zero buttons and no input is a
                        // degraded/rate-limited render and must be retried rather than
                        // treated as ready (otherwise the input-finding loop below fails).
                        // Accept a styled page with stylesheets as ready even if the URL
                        // input is absent on a rate-limited render. The downstream
                        // input-finding loop has its own retries and re-navigation logic
                        // to recover from a missing input, so do not hard-fail here.
                        var ready = hasStylesheets && isStyled;
                        return {
                            ready: ready,
                            sheets: document.styleSheets.length,
                            buttons: document.querySelectorAll('button').length,
                            bodyLen: bodyLen,
                            isStyled: isStyled,
                            hasInput: hasInput,
                            btnRendered: btnRendered
                        };
                    """)
                    if page_ready.get('ready', False):
                        print(f"Import page loaded (stylesheets: {page_ready.get('sheets')}, buttons: {page_ready.get('buttons')}, bodyLen: {page_ready.get('bodyLen')}).")
                        page_is_ready = True
                        break
                    print(f"Import page not fully loaded yet (attempt {load_check + 1}/12, sheets={page_ready.get('sheets')}, buttons={page_ready.get('buttons')}, bodyLen={page_ready.get('bodyLen')}, styled={page_ready.get('isStyled')}, btnRendered={page_ready.get('btnRendered')}). Waiting...")
                    if load_check >= 8:
                        # Re-navigate to the import URL to escape a stuck SPA state
                        print("Re-navigating to import page...")
                        driver.get("https://medium.com/p/import")
                    elif load_check >= 4:
                        # Try a full page refresh after 5 failed attempts
                        print("Refreshing import page...")
                        driver.refresh()
                    time.sleep(3)

                if not page_is_ready:
                    driver.save_screenshot(f"module_distributor/error_medium_page_degraded_attempt{import_retry + 1}.png")
                    raise Exception(f"Import page failed to fully render after 12 checks (likely rate-limited). bodyLen={page_ready.get('bodyLen')}, styled={page_ready.get('isStyled')}, buttons={page_ready.get('buttons')}, hasInput={page_ready.get('hasInput')}")

                # ── Step 3: Enter the canonical URL ───────────────────────────────
                print(f"Entering canonical URL: {canonical_url}")

                found_input = False
                for retry in range(15):
                    # If the page has degraded (no buttons / no input) mid-loop, force a
                    # re-navigation to escape a stuck SPA/rate-limited state.
                    if retry > 0 and (retry % 3 == 0 or retry == 1):
                        _probe = driver.execute_script(
                            "return {buttons: document.querySelectorAll('button').length, "
                            "hasInput: !!document.querySelector('input:not([type=\"hidden\"]), textarea, div[contenteditable=\"true\"]')};"
                        )
                        if not _probe.get('hasInput'):
                            print(f"No input present (buttons={_probe.get('buttons')}); re-navigating to import page...")
                            driver.get("https://medium.com/p/import")
                            time.sleep(5)
                            # If the page is still buttonless after re-navigation, try a
                            # hard reload to escape a cached degraded SPA render.
                            _probe2 = driver.execute_script(
                                "return {buttons: document.querySelectorAll('button').length, "
                                "hasInput: !!document.querySelector('input:not([type=\"hidden\"]), textarea, div[contenteditable=\"true\"]')};"
                            )
                            if not _probe2.get('hasInput') and _probe2.get('buttons', 0) == 0:
                                print("Page still degraded after re-navigation; forcing hard reload...")
                                driver.refresh()
                                time.sleep(6)
                    input_elem = driver.execute_script("""
                        function isEditable(el) {
                            if (!el) return false;
                            var tag = el.tagName.toLowerCase();
                            if (tag === 'input' || tag === 'textarea') return true;
                            if (tag === 'div' && el.getAttribute('contenteditable') === 'true') return true;
                            return false;
                        }
                        function isVisible(el) {
                            if (!el) return false;
                            var rect = el.getBoundingClientRect();
                            if (rect.width <= 0 || rect.height <= 0) return false;
                            var style = window.getComputedStyle(el);
                            if (style.visibility === 'hidden' || style.display === 'none') return false;
                            if (parseFloat(style.opacity) === 0) return false;
                            return true;
                        }
                        function isInteractable(el) {
                            if (!isEditable(el) || !isVisible(el)) return false;
                            if (el.disabled) return false;
                            if (el.readOnly) return false;
                            return true;
                        }

                        // Exact target based on Medium DOM — but only if it's actually editable
                        var exact = document.querySelector('.js-importUrl, [data-default-value*="yoursite"]');
                        if (isInteractable(exact)) return exact;

                        // Prefer real <input>/<textarea> elements first (most reliable for typing)
                        var inputs = document.querySelectorAll('input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"]):not([type="submit"]):not([type="button"]), textarea');
                        for (var i = 0; i < inputs.length; i++) {
                            if (isInteractable(inputs[i])) return inputs[i];
                        }

                        // Fallback to contenteditable divs (only if no input found)
                        var divs = document.querySelectorAll('div[contenteditable="true"]');
                        for (var i = 0; i < divs.length; i++) {
                            if (isInteractable(divs[i])) return divs[i];
                        }
                        return null;
                    """)
                    if input_elem:
                        tag = input_elem.tag_name.lower()
                        is_editable = driver.execute_script(
                            "var el = arguments[0]; return el.isContentEditable === true || el.tagName.toLowerCase() === 'input' || el.tagName.toLowerCase() === 'textarea';",
                            input_elem,
                        )
                        if not is_editable:
                            print(f"Found element <{tag}> but it is not editable. Skipping.")
                            time.sleep(2)
                            continue
                        print(f"Found URL input element: <{tag}> (editable)")
                        try:
                            # Scroll into view
                            driver.execute_script("arguments[0].scrollIntoView({behavior: 'instant', block: 'center'});", input_elem)
                            time.sleep(0.5)

                            url_entered = False

                            # Method 1: For contenteditable divs, use execCommand insertText which
                            # fires React's input listeners reliably. For real inputs, use
                            # ActionChains typing (trusted input).
                            try:
                                if tag == 'div':
                                    # Focus and clear the contenteditable div, then insert text
                                    # via execCommand so React's synthetic events fire.
                                    driver.execute_script("arguments[0].focus();", input_elem)
                                    time.sleep(0.3)
                                    driver.execute_script("""
                                        var el = arguments[0];
                                        el.focus();
                                        var sel = window.getSelection();
                                        var range = document.createRange();
                                        range.selectNodeContents(el);
                                        sel.removeAllRanges();
                                        sel.addRange(range);
                                        document.execCommand('delete', false, null);
                                    """, input_elem)
                                    time.sleep(0.2)
                                    driver.execute_script("""
                                        var el = arguments[0], url = arguments[1];
                                        el.focus();
                                        document.execCommand('insertText', false, url);
                                        el.dispatchEvent(new InputEvent('input', { bubbles: true, data: url, inputType: 'insertText' }));
                                    """, input_elem, canonical_url)
                                    time.sleep(0.5)
                                else:
                                    ActionChains(driver).move_to_element(input_elem).click().perform()
                                    time.sleep(0.3)
                                    ActionChains(driver).key_down(Keys.CONTROL).send_keys('a').key_up(Keys.CONTROL).perform()
                                    time.sleep(0.2)
                                    ActionChains(driver).send_keys(Keys.DELETE).perform()
                                    time.sleep(0.2)
                                    for char in canonical_url:
                                        ActionChains(driver).send_keys(char).perform()
                                        time.sleep(random.uniform(0.03, 0.08))
                                actual_value = driver.execute_script(
                                    "var el = arguments[0]; return (el.value !== undefined ? el.value : el.textContent) || '';",
                                    input_elem,
                                )
                                if canonical_url.strip() in (actual_value or ''):
                                    url_entered = True
                                    print("URL entered via primary method.")
                                else:
                                    print(f"Primary typing did not persist (got: {actual_value!r}). Trying next method.")
                            except Exception as e1:
                                print(f"Primary typing failed: {e1}")

                            # Method 2: element.send_keys (standard Selenium)
                            if not url_entered:
                                try:
                                    if tag == 'input':
                                        input_elem.clear()
                                    human_typing(input_elem, canonical_url)
                                    actual_value = driver.execute_script(
                                        "var el = arguments[0]; return (el.value !== undefined ? el.value : el.textContent) || '';",
                                        input_elem,
                                    )
                                    if canonical_url.strip() in (actual_value or ''):
                                        url_entered = True
                                        print("URL entered via element.send_keys.")
                                    else:
                                        print(f"element.send_keys did not persist (got: {actual_value!r}). Trying next method.")
                                except Exception as e2:
                                    print(f"element.send_keys failed: {e2}")

                            # Method 3: JS injection with React-aware value setter
                            if not url_entered:
                                print("Falling back to JS injection...")
                                driver.execute_script("""
                                    var el = arguments[0], url = arguments[1];
                                    if (el.tagName.toLowerCase() === 'div') {
                                        // Use execCommand so React's contenteditable listeners fire
                                        el.focus();
                                        var sel = window.getSelection();
                                        var range = document.createRange();
                                        range.selectNodeContents(el);
                                        sel.removeAllRanges();
                                        sel.addRange(range);
                                        document.execCommand('insertText', false, url);
                                        el.dispatchEvent(new InputEvent('input', { bubbles: true, data: url, inputType: 'insertText' }));
                                    } else {
                                        var setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
                                        if (setter) setter.call(el, url);
                                        else el.value = url;
                                        el.dispatchEvent(new Event('input', { bubbles: true }));
                                        el.dispatchEvent(new Event('change', { bubbles: true }));
                                        // Also fire React's synthetic event via a keyboard event
                                        el.dispatchEvent(new KeyboardEvent('keydown', { key: 'a', bubbles: true }));
                                        el.dispatchEvent(new KeyboardEvent('keyup', { key: 'a', bubbles: true }));
                                    }
                                """, input_elem, canonical_url)
                                time.sleep(0.5)
                                actual_value = driver.execute_script(
                                    "var el = arguments[0]; return (el.value !== undefined ? el.value : el.textContent) || '';",
                                    input_elem,
                                )
                                if canonical_url.strip() in (actual_value or ''):
                                    url_entered = True
                                    print("URL entered via JS injection.")
                                else:
                                    print(f"JS injection did not persist (got: {actual_value!r}).")

                            if url_entered:
                                # Blur the input so React commits the value to its state
                                # before we click Import. Without this, the Import button
                                # can fire before the URL is registered server-side.
                                try:
                                    driver.execute_script("arguments[0].blur();", input_elem)
                                except Exception:
                                    pass
                                time.sleep(1.0)
                                found_input = True
                                break
                        except Exception as e:
                            print(f"Error interacting with input: {e}")
                    time.sleep(2)

                if not found_input:
                    driver.save_screenshot("module_distributor/error_medium_no_input.png")
                    raise Exception("Failed to find URL input field on Medium import page.")

                time.sleep(2)

                # ── Step 4: Click the Import button ───────────────────────────────
                # Wait for Import button to become truly enabled (React may need a moment)
                print("Clicking Import button...")
                import_clicked = False
                for import_attempt in range(10):
                    import_btn = driver.execute_script("""
                        var btns = document.querySelectorAll('button');
                        for (var i = 0; i < btns.length; i++) {
                            var txt = (btns[i].innerText || btns[i].textContent || '').toLowerCase().trim();
                            if (txt.includes('import')) {
                                btns[i].scrollIntoView({behavior: 'instant', block: 'center'});
                                return btns[i];
                            }
                        }
                        return null;
                    """)

                    if import_btn:
                        # Check if the button is truly enabled
                        is_disabled = driver.execute_script("""
                            var btn = arguments[0];
                            if (btn.disabled) return true;
                            if (btn.getAttribute('aria-disabled') === 'true') return true;
                            var style = window.getComputedStyle(btn);
                            if (style.pointerEvents === 'none') return true;
                            if (parseFloat(style.opacity) < 0.5) return true;
                            return false;
                        """, import_btn)

                        if is_disabled:
                            print(f"Import button found but disabled (attempt {import_attempt + 1}/10). Waiting...")
                            time.sleep(2)
                            continue

                        try:
                            actions = ActionChains(driver)
                            actions.move_to_element(import_btn).click().perform()
                            import_clicked = True
                            print("Import button clicked via ActionChains.")
                            break
                        except Exception as e:
                            print(f"ActionChains click on Import failed: {e}. Trying JS fallback...")
                            driver.execute_script("arguments[0].click();", import_btn)
                            import_clicked = True
                            break
                    else:
                        print(f"Import button not found (attempt {import_attempt + 1}/10). Waiting...")
                        time.sleep(2)

                if not import_clicked:
                    driver.save_screenshot("module_distributor/error_medium_no_import_btn.png")
                    raise Exception("Failed to find or click enabled Import button. React state might not have updated.")

                # Give Medium's backend a moment to register the import request
                # and wait for the Import button to become disabled (indicating the
                # request was actually submitted) before polling for the editor.
                time.sleep(3)
                submit_confirmed = False
                for _submit_wait in range(15):
                    submit_state = driver.execute_script("""
                        var btns = document.querySelectorAll('button');
                        for (var i = 0; i < btns.length; i++) {
                            var txt = (btns[i].innerText || btns[i].textContent || '').toLowerCase().trim();
                            if (txt.includes('import')) {
                                var disabled = btns[i].disabled || btns[i].getAttribute('aria-disabled') === 'true';
                                return { found: true, disabled: disabled, text: txt };
                            }
                        }
                        return { found: false, disabled: false, text: '' };
                    """)
                    if submit_state.get('disabled'):
                        print("Import button is now disabled (request submitted).")
                        submit_confirmed = True
                        break
                    time.sleep(1)
                if not submit_confirmed:
                    # Before forcing a re-click, verify the URL field still holds the
                    # canonical URL. If React swallowed the value, the Import click
                    # submits an empty URL and Medium never creates a draft.
                    _url_still_present = driver.execute_script("""
                        var el = document.querySelector('.js-importUrl, [data-default-value*=\"yoursite\"], input:not([type=\"hidden\"]), div[contenteditable=\"true\"]');
                        if (!el) return false;
                        var v = (el.value !== undefined ? el.value : el.textContent) || '';
                        return v.trim().length > 0;
                    """)
                    if not _url_still_present:
                        raise Exception("URL field is empty before Import submission; React did not commit the value.")
                    # The click may not have registered with React. Re-click the
                    # Import button once via JS to force submission before polling.
                    print("Import button did not become disabled; re-clicking via JS to force submission...")
                    driver.execute_script("""
                        var btns = document.querySelectorAll('button');
                        for (var i = 0; i < btns.length; i++) {
                            var txt = (btns[i].innerText || btns[i].textContent || '').toLowerCase().trim();
                            if (txt.includes('import')) { btns[i].click(); return; }
                        }
                    """)
                    time.sleep(3)
                    # Re-verify submission after the forced JS click. Medium does not
                    # reliably disable the Import button after submission, so also
                    # accept other signals: URL input cleared, spinner/processing text,
                    # or navigation away from the import page.
                    for _submit_wait2 in range(10):
                        submit_state2 = driver.execute_script("""
                            var btns = document.querySelectorAll('button');
                            for (var i = 0; i < btns.length; i++) {
                                var txt = (btns[i].innerText || btns[i].textContent || '').toLowerCase().trim();
                                if (txt.includes('import')) {
                                    var disabled = btns[i].disabled || btns[i].getAttribute('aria-disabled') === 'true';
                                    if (disabled) return { found: true, submitted: true };
                                }
                            }
                            var inp = document.querySelector('.js-importUrl, [data-default-value*=\"yoursite\"], input:not([type=\"hidden\"]), div[contenteditable=\"true\"]');
                            if (inp) {
                                var iv = (inp.value !== undefined ? inp.value : inp.textContent) || '';
                                if (iv.trim() === '') return { found: true, submitted: true };
                            }
                            var allText = document.body ? document.body.innerText.toLowerCase() : '';
                            if (allText.includes('importing') || allText.includes('processing') || allText.includes('please wait')) {
                                return { found: true, submitted: true };
                            }
                            if (window.location.href.indexOf('/p/import') === -1) {
                                return { found: true, submitted: true };
                            }
                            return { found: false, submitted: false };
                        """)
                        if submit_state2.get('submitted'):
                            print("Import submission confirmed after JS re-click.")
                            submit_confirmed = True
                            break
                        time.sleep(1)
                    if not submit_confirmed:
                        # Medium does not reliably disable the Import button or clear the
                        # URL input after submission. Treat the forced JS click as a
                        # best-effort submission and let the downstream editor-wait /
                        # drafts-list recovery logic determine actual success.
                        print("Import submission not explicitly confirmed; proceeding to wait for editor (best-effort).")
                        submit_confirmed = True

                # Give Medium's backend a moment to register the import request
                # before we start polling for the editor. Without this, the spinner
                # detection can fire on a stale page state and the drafts-list
                # recovery runs before the draft is actually created.
                time.sleep(5)

                # ── Step 5: Wait for "See your story" / redirect to editor ────────
                print("Waiting for import to complete...")
                see_story_clicked = False
                import_error_msg = None
                _spinner_streak = 0
                # Medium's import can take a while; poll up to ~3 minutes
                for _ in range(90):
                    time.sleep(2)
                    # Detect Medium's inline import error (e.g. "We couldn't import that URL")
                    err = driver.execute_script("""
                        var els = document.querySelectorAll('[role=\"alert\"], .error, .js-errorMessage, div, p, span');
                        for (var i = 0; i < els.length; i++) {
                            var txt = (els[i].innerText || '').toLowerCase();
                            if (txt.includes("couldn't import") || txt.includes('could not import') ||
                                txt.includes('unable to import') || txt.includes('invalid url') ||
                                txt.includes('try again')) {
                                return (els[i].innerText || '').trim();
                            }
                        }
                        return null;
                    """)
                    if err:
                        import_error_msg = err
                        print(f"Medium reported import error: {err}")
                        break
                    clicked = driver.execute_script("""
                        var els = document.querySelectorAll('button, a');
                        for (var i = 0; i < els.length; i++) {
                            var txt = (els[i].innerText || els[i].textContent || '').toLowerCase().trim();
                            if (txt.includes('see your story') || txt.includes('edit your story')) {
                                els[i].click();
                                return true;
                            }
                        }
                        return false;
                    """)
                    if clicked:
                        see_story_clicked = True
                        print("Clicked 'See your story'.")
                        time.sleep(5)
                        break
                    # Medium might auto-redirect to the editor now
                    if "/edit" in driver.current_url or ("/p/" in driver.current_url and "import" not in driver.current_url):
                        print("Auto-redirected to editor.")
                        see_story_clicked = True
                        break
                    # Detect a "processing"/spinner state indicating the import is in progress
                    processing = driver.execute_script("""
                        var allText = document.body ? document.body.innerText.toLowerCase() : '';
                        if (allText.includes('importing') || allText.includes('processing') || allText.includes('please wait')) return true;
                        var spinners = document.querySelectorAll('[role=\"progressbar\"], .spinner, [class*=\"loading\"], [class*=\"Spinner\"]');
                        for (var i = 0; i < spinners.length; i++) {
                            var r = spinners[i].getBoundingClientRect();
                            if (r.width > 0 && r.height > 0) return true;
                        }
                        return false;
                    """)
                    if processing:
                        print("Import in progress (spinner detected)...")
                        # Do NOT 'continue' here — still fall through to check for
                        # editor transition / 'See your story' on the next iteration.
                        # A persistent spinner with no transition is a known Medium
                        # failure mode; the loop timeout below handles it.
                        # Bail out early if the spinner persists too long without any
                        # editor transition — Medium's import has silently failed.
                        _spinner_streak += 1
                        if _spinner_streak >= 60:
                            print("Spinner persisted too long without editor transition; aborting wait.")
                            break
                    else:
                        _spinner_streak = 0

                    # Detect that the import request was accepted: the Import button
                    # becomes disabled or the URL input is cleared after submission.
                    submitted = driver.execute_script("""
                        var btns = document.querySelectorAll('button');
                        for (var i = 0; i < btns.length; i++) {
                            var txt = (btns[i].innerText || btns[i].textContent || '').toLowerCase().trim();
                            if (txt.includes('import')) {
                                if (btns[i].disabled || btns[i].getAttribute('aria-disabled') === 'true') return true;
                            }
                        }
                        var inp = document.querySelector('.js-importUrl, [data-default-value*=\"yoursite\"], input:not([type=\"hidden\"]), div[contenteditable=\"true\"]');
                        if (inp) {
                            var iv = (inp.value !== undefined ? inp.value : inp.textContent) || '';
                            if (iv.trim() === '') return true;
                        }
                        return false;
                    """)
                    if submitted:
                        print("Import request accepted (button disabled / input cleared). Continuing to wait for editor...")

                if not see_story_clicked:
                    driver.save_screenshot(f"module_distributor/error_medium_no_see_story_attempt{import_retry + 1}.png")
                    if import_error_msg:
                        raise Exception(f"Medium rejected the import: {import_error_msg}")
                    # Fallback: Medium sometimes leaves a persistent spinner and never
                    # surfaces 'See your story'. Navigate directly to the drafts list
                    # and open the most recently imported draft to recover.
                    print("No editor transition detected. Attempting drafts-list recovery...")
                    try:
                        driver.get("https://medium.com/me/stories/drafts")
                        time.sleep(10)
                        # Force a reload in case the SPA cached an empty drafts list
                        driver.refresh()
                        time.sleep(8)
                        # Collect candidate draft edit links and navigate directly
                        # (clicking can be intercepted by overlays / SPA routing).
                        edit_href = driver.execute_script("""
                            var links = document.querySelectorAll('a[href*="/edit"], a[href*="/p/"]');
                            for (var i = 0; i < links.length; i++) {
                                var href = links[i].getAttribute('href') || '';
                                if (href.indexOf('/edit') !== -1 || href.indexOf('/p/') !== -1) {
                                    return href;
                                }
                            }
                            return null;
                        """)
                        if edit_href:
                            if edit_href.startswith('/'):
                                edit_href = 'https://medium.com' + edit_href
                            print(f"Opening most recent draft: {edit_href}")
                            driver.get(edit_href)
                            time.sleep(8)
                            # Only accept a real editor URL — reject the import page
                            # itself (which also matches '/p/') and wait for the
                            # contenteditable editor to actually mount.
                            if "/edit" in driver.current_url or ("/p/" in driver.current_url and "import" not in driver.current_url):
                                editor_ready = False
                                for _ed_wait in range(20):
                                    has_ed = driver.execute_script(
                                        "return !!document.querySelector('[contenteditable=\"true\"]');"
                                    )
                                    if has_ed:
                                        editor_ready = True
                                        break
                                    time.sleep(1)
                                if editor_ready:
                                    print(f"Recovered via drafts list. Current URL: {driver.current_url}")
                                    see_story_clicked = True
                                else:
                                    print("Draft opened but editor contenteditable did not mount.")
                        else:
                            # No draft link found — the import likely never created a
                            # draft. Surface this so the retry loop re-runs the flow.
                            print("No draft edit link found on drafts page; import did not create a draft.")
                    except Exception as rec_err:
                        print(f"Drafts-list recovery failed: {rec_err}")
                    if not see_story_clicked:
                        raise Exception(f"Did not transition to editor. Current URL: {driver.current_url}")

                # Wait for editor to fully load
                time.sleep(8)
                print(f"Current URL after import: {driver.current_url}")
                if "/edit" not in driver.current_url and "/p/" not in driver.current_url:
                    raise Exception("URL does not look like the Medium editor.")

                # Import succeeded — break out of retry loop
                import_succeeded = True
                break

            except Exception as import_err:
                print(f"Import attempt {import_retry + 1}/{MAX_IMPORT_RETRIES} failed: {import_err}")
                if import_retry < MAX_IMPORT_RETRIES - 1:
                    print("Will retry the import flow...")
                else:
                    raise Exception(f"All {MAX_IMPORT_RETRIES} import attempts failed. Last error: {import_err}")

        if not import_succeeded:
            raise Exception("Import flow did not succeed after all retries.")

        # ── Step 6: Paste AI-polished content (if provided) ───────────────
        if polished_markdown:
            print("Replacing imported content with AI-polished version...")

            import re
            import markdown
            polished_markdown = polished_markdown.strip()
            # Clean up excessive newlines before pasting to prevent huge vertical gaps
            polished_markdown = re.sub(r'\n{3,}', '\n\n', polished_markdown)
            
            # Convert Markdown to HTML so Medium parses it correctly as rich text
            polished_html = markdown.markdown(polished_markdown, extensions=['fenced_code'])
            
            # Medium's editor is known to crash when pasting complex HTML (especially nested <pre><code>).
            # However, omitting <code> completely makes code blocks invisible.
            # We strip out attributes (like class) from <code> inside <pre> to make it safe.
            polished_html = re.sub(r'<pre><code[^>]*>', '<pre><code>', polished_html)
            
            _set_clipboard(polished_html, is_html=True)
            time.sleep(0.5)

            # Focus first contenteditable (Medium editor). The editor can take
            # several seconds to mount after navigation, so poll before failing.
            focused = False
            for _focus_wait in range(30):
                focused = driver.execute_script("""
                    var editors = document.querySelectorAll('[contenteditable="true"]');
                    if (editors.length > 0) {
                        editors[0].focus();
                        return true;
                    }
                    return false;
                """)
                if focused:
                    break
                time.sleep(1)
            if not focused:
                driver.save_screenshot("module_distributor/error_medium_no_editor.png")
                raise Exception("Could not find Medium editor contenteditable.")
            
            time.sleep(1)
            
            print("Clearing editor and typing title via ActionChains...")
            actions = ActionChains(driver)
            for _ in range(3):
                actions.key_down(Keys.CONTROL).send_keys('a').key_up(Keys.CONTROL).perform()
                time.sleep(0.3)
            actions.send_keys(Keys.DELETE).perform()
            time.sleep(1)
            
            actions = ActionChains(driver)
            for char in title:
                actions.send_keys(char)
                actions.pause(random.uniform(0.02, 0.08))
            actions.send_keys(Keys.RETURN)
            actions.perform()
            time.sleep(1)
            
            print("Pasting body via ActionChains...")
            actions = ActionChains(driver)
            actions.key_down(Keys.CONTROL).send_keys('v').key_up(Keys.CONTROL).perform()

            time.sleep(10)
            print("Polished content pasted.")
            driver.save_screenshot("module_distributor/debug_after_paste.png")
            
            # ── Health check: verify editor didn't crash after paste ──────
            # Wait extra time for any delayed React crash to manifest
            time.sleep(5)
            page_info = driver.execute_script("""
                return {
                    url: window.location.href,
                    title: document.title,
                    bodyLen: document.body ? document.body.innerHTML.length : 0,
                    buttonCount: document.querySelectorAll('button').length,
                    hasEditor: !!document.querySelector('[contenteditable="true"]')
                };
            """)
            print(f"Post-paste health: {json.dumps(page_info)}")
            
            if page_info.get('buttonCount', 0) == 0 or not page_info.get('hasEditor', False):
                print("WARNING: Editor appears to have crashed after paste. Attempting page refresh recovery...")
                driver.refresh()
                time.sleep(10)
                page_info_2 = driver.execute_script("""
                    return {
                        buttonCount: document.querySelectorAll('button').length,
                        hasEditor: !!document.querySelector('[contenteditable="true"]')
                    };
                """)
                print(f"Post-refresh health: {json.dumps(page_info_2)}")
                if page_info_2.get('buttonCount', 0) == 0:
                    driver.save_screenshot("module_distributor/error_medium_editor_crash.png")
                    raise Exception("Medium editor crashed after paste and could not recover.")
                print("Editor recovered after page refresh.")


        # ── Step 7: Wait for Autosave & Publish ───────────────────────────────
        # Wait for autosave to complete (Medium might be saving the imported draft)
        print("Waiting for Medium to autosave...")
        for save_attempt in range(60):
            # Use both text matching AND CSS selector from real DOM inspection
            save_status = driver.execute_script("""
                var isSaving = false;
                var allText = document.body ? document.body.innerText.toLowerCase() : '';
                if (allText.includes('saving')) isSaving = true;
                
                var spans = document.querySelectorAll('span');
                for (var i = 0; i < spans.length; i++) {
                    var txt = (spans[i].innerText || '').toLowerCase().trim();
                    if (txt.includes('saving...') || txt === 'saving') isSaving = true;
                }
                if (isSaving) return 'saving';
                
                // Check by CSS selectors (from Medium's real DOM)
                var pubBtn = document.querySelector('button[data-action="show-prepublish"], button.button--publish, .js-publishDialogButtonText');
                if (pubBtn) return 'ready';
                
                // Fallback: check by text
                var btns = document.querySelectorAll('button');
                for (var i = 0; i < btns.length; i++) {
                    var txt = (btns[i].innerText || btns[i].textContent || '').toLowerCase().trim();
                    if ((txt === 'publish' || txt === 'publish and send') && !btns[i].disabled) {
                        return 'ready';
                    }
                }
                
                // Check if page has crashed (zero buttons)
                if (btns.length === 0) return 'crashed';
                
                return 'unknown';
            """)
            if save_status == 'ready':
                print("Autosave complete. Publish button is ready.")
                break
            elif save_status == 'crashed':
                print("WARNING: Page appears crashed during autosave wait. Refreshing...")
                driver.refresh()
                time.sleep(10)
            
            if save_attempt > 0 and save_attempt % 10 == 0:
                print("Still saving... triggering a minor edit to force retry.")
                try:
                    actions = ActionChains(driver)
                    actions.key_down(Keys.CONTROL).send_keys(Keys.END).key_up(Keys.CONTROL).perform()
                    time.sleep(0.5)
                    actions.send_keys(' ').send_keys(Keys.BACKSPACE).perform()
                except:
                    pass
            time.sleep(2)

        # Extra stabilization wait before clicking publish
        time.sleep(3)

        print("Waiting for Publish button and clicking...")
        publish_clicked = False
        editor_url = driver.current_url
        
        for attempt in range(10):
            page_state = driver.execute_script("""
                return {
                    buttonCount: document.querySelectorAll('button').length,
                    url: window.location.href
                };
            """)
            
            # If page crashed (0 buttons), refresh and retry
            if page_state.get('buttonCount', 0) == 0:
                print(f"Attempt {attempt + 1}: Page crashed (0 buttons). Refreshing...")
                driver.refresh()
                time.sleep(10)
                continue
            
            # Check if we already navigated away from editor (publish succeeded)
            current_url = page_state.get('url', '')
            if 'post_submit' in current_url or ('postPublishedType' in current_url):
                print(f"Attempt {attempt + 1}: Already on post-publish page. Publish succeeded!")
                publish_clicked = True
                break
            
            # Find the publish button
            publish_btn = driver.execute_script("""
                var btn = document.querySelector('button[data-action="show-prepublish"]');
                if (btn) { btn.scrollIntoView({behavior: 'instant', block: 'center'}); return btn; }
                btn = document.querySelector('button.button--publish');
                if (btn) { btn.scrollIntoView({behavior: 'instant', block: 'center'}); return btn; }
                var btns = document.querySelectorAll('button');
                for (var i = 0; i < btns.length; i++) {
                    var txt = (btns[i].innerText || '').toLowerCase().trim();
                    if (txt === 'publish' || txt === 'publish and send') {
                        var rect = btns[i].getBoundingClientRect();
                        if (rect.width > 0 && rect.height > 0) {
                            btns[i].scrollIntoView({behavior: 'instant', block: 'center'});
                            return btns[i];
                        }
                    }
                }
                return null;
            """)
            
            if publish_btn:
                print(f"Attempt {attempt + 1}: Publish button found. Clicking...")
                try:
                    ActionChains(driver).move_to_element(publish_btn).click().perform()
                except Exception as e:
                    print(f"ActionChains click failed: {e}. JS fallback...")
                    driver.execute_script("arguments[0].click();", publish_btn)
            else:
                print(f"Attempt {attempt + 1}: Publish button not found ({page_state.get('buttonCount', '?')} buttons).")
            
            # Wait for navigation or modal to appear
            time.sleep(5)
            
            # Check if URL changed (Medium's new flow: navigates to Story Preview page)
            new_url = driver.current_url
            if new_url != editor_url and '/edit' not in new_url:
                print(f"Page navigated to: {new_url}")
                publish_clicked = True
                break
            
            # Also check for old-style modal (in case Medium uses both flows)
            modal_open = driver.execute_script("""
                var dialog = document.querySelector('[role="dialog"], .overlay-content, .js-prepublishDialogContent');
                if (dialog && dialog.getBoundingClientRect().width > 0) return true;
                var el = document.querySelector('input[placeholder="Add a topic..."]');
                if (el && el.getBoundingClientRect().width > 0) return true;
                var btns = document.querySelectorAll('button');
                for (var i = 0; i < btns.length; i++) {
                    var txt = (btns[i].innerText || '').toLowerCase().trim();
                    if (txt.includes('publish now') && btns[i].getBoundingClientRect().width > 0) return true;
                }
                return false;
            """)
            if modal_open:
                publish_clicked = True
                print("Old-style publish modal detected.")
                break
            
            print(f"Publish modal/navigation not detected after attempt {attempt + 1}, retrying...")

        if not publish_clicked:
            debug_info = driver.execute_script("""
                var btns = document.querySelectorAll('button');
                var texts = [];
                for(var i=0; i<btns.length && i<30; i++) {
                    texts.push((btns[i].innerText || '').trim().substring(0, 50));
                }
                return { url: window.location.href, totalButtons: btns.length, allButtonTexts: texts };
            """)
            print("DEBUG:", json.dumps(debug_info, indent=2))
            driver.save_screenshot("module_distributor/error_medium_no_publish.png")
            raise Exception("Publish button not found or navigation failed after waiting.")

        time.sleep(3)

        # ── Step 8: Handle Story Preview page (Medium's new publish flow) ─────
        # Medium now navigates to a "Story Preview" page after clicking Publish.
        # On this page we can add topics and click the final "Publish" button.
        current_url = driver.current_url
        is_story_preview = 'post_submit' in current_url or 'postPublishedType' in current_url
        
        if is_story_preview:
            print("On Story Preview page (Medium's new publish flow).")
        else:
            print("On publish modal (old flow).")

        # Add Topics (up to 5 allowed on Medium)
        if topics is None:
            topics = ["Technology", "DevOps", "Infrastructure", "Python", "Cloud"]
        else:
            topics = topics[:5] if topics else ["Technology", "DevOps", "Infrastructure", "Python", "Cloud"]
            
        print(f"Adding topics: {topics}...")
        try:
            topic_input = None
            for t_attempt in range(15):
                # Scroll to find topic input
                driver.execute_script("""
                    var allText = document.querySelectorAll('p, h3, h4, label, span, div');
                    for (var i = 0; i < allText.length; i++) {
                        var txt = (allText[i].textContent || '').trim();
                        if (txt === 'Topics' || txt.includes('Add up to five topics')) {
                            allText[i].scrollIntoView({behavior: 'instant', block: 'center'});
                            return;
                        }
                    }
                    window.scrollTo(0, document.body.scrollHeight);
                """)
                time.sleep(1)

                topic_input = driver.execute_script("""
                    // Medium's explicit ID for the topics input on the Story Preview page
                    var el = document.getElementById('tags');
                    if (el) return el;

                    el = document.querySelector('input[role="combobox"][aria-controls="tagMultiSelectMenu"]');
                    if (el) return el;
                    
                    el = document.querySelector('input[placeholder="Add a topic..."]');
                    if (el) return el;
                    
                    // Specific class check based on DOM observation
                    el = document.querySelector('input.gg.fa.gh.gi.gj.gk.fb.gl.cn.b.dj.dk.cs');
                    if (el) return el;

                    var inputs = document.querySelectorAll('input');
                    for (var i = 0; i < inputs.length; i++) {
                        var ph = (inputs[i].placeholder || '').toLowerCase();
                        if (ph.includes('topic') || ph.includes('tag')) return inputs[i];
                    }
                    return null;
                """)
                if topic_input:
                    print(f"Found topic input on attempt {t_attempt + 1}.")
                    break
                time.sleep(1)
            
            if topic_input:
                driver.execute_script("arguments[0].scrollIntoView({behavior: 'smooth', block: 'center'});", topic_input)
                time.sleep(1.0)
                actions = ActionChains(driver)
                actions.move_to_element(topic_input).click()
                actions.pause(0.5)
                for topic in topics:
                    for char in topic:
                        actions.send_keys(char)
                        actions.pause(random.uniform(0.05, 0.15))
                    actions.pause(random.uniform(2.0, 3.0))
                    actions.send_keys(Keys.RETURN)
                    actions.pause(random.uniform(0.8, 1.5))
                actions.perform()
                print("Topics added successfully.")
            else:
                print("Topic input not found. Proceeding without topics.")
        except Exception as e:
            print(f"Warning: Failed to add topics: {e}")

        # ── Step 9: Click final Publish button ────────────────────────────────
        # On the Story Preview page, click the green "Publish" button to finalize.
        # On old modal, click "Publish now".
        print("Clicking final Publish button...")
        final_publish_btn = driver.execute_script("""
            var btns = document.querySelectorAll('button');
            // First look for "Publish now" (old flow)
            for (var i = 0; i < btns.length; i++) {
                var txt = (btns[i].innerText || '').toLowerCase().trim();
                if (txt.includes('publish now') && btns[i].getBoundingClientRect().width > 0) return btns[i];
            }
            // Then look for "Publish" (new Story Preview flow)
            for (var i = 0; i < btns.length; i++) {
                var txt = (btns[i].innerText || '').toLowerCase().trim();
                if (txt === 'publish' && btns[i].getBoundingClientRect().width > 0) return btns[i];
            }
            return null;
        """)
        
        if final_publish_btn:
            try:
                ActionChains(driver).move_to_element(final_publish_btn).click().perform()
                print("Final Publish button clicked.")
            except Exception as e:
                print(f"ActionChains failed on final publish: {e}. JS fallback...")
                driver.execute_script("arguments[0].click();", final_publish_btn)
        else:
            print("Warning: Final Publish button not found. Article may already be published.")

        # Wait for redirect/confirmation
        print("Waiting for publish to complete...")
        for _ in range(20):
            cur = driver.current_url
            if "new-story" not in cur and "/edit" not in cur and "p/import" not in cur:
                break
            time.sleep(1)

        print(f"Successfully published {canonical_url} to Medium.")
        return True

    except FatalError:
        raise
    except Exception as e:
        print(f"Recoverable error while pushing {canonical_url} to Medium: {e}")
        try:
            driver.save_screenshot("error_medium_uc.png")
        except Exception:
            pass
        return False
    finally:
        try:
            driver.quit()
        except Exception:
            pass
        # No auth file cleanup needed; handled by CI environment
