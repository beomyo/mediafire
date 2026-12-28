"""Detect and click human-verification checkboxes in Chrome.

Shared by the OUO resolver (parsing stage) and the MediaFire downloader:

* Cloudflare Turnstile widgets can live in a closed shadow DOM, so Selenium
  cannot locate the checkbox inside them.  We find the visible widget (or
  iframe) and click the box on its left side with real mouse events.  For an
  invisible managed challenge there is no checkbox; clicking inside the
  challenge's widget container satisfies Cloudflare's interaction check.
* MediaFire / other pages may also render a normal checkbox labelled
  "请验证您是真人".  A JavaScript ``element.click()`` is not a trusted user
  gesture and does not satisfy the challenge, so the shared clicker dispatches
  real browser mouse events via CDP (falling back to Selenium ActionChains).
"""

from __future__ import annotations

import time

from selenium import webdriver
from selenium.common.exceptions import MoveTargetOutOfBoundsException, WebDriverException
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By


# The JS fragment below is concatenated into page-state scripts executed by
# ``driver.execute_script``.  ``__readVerification`` returns a JSON-serialisable
# snapshot of the current page and marks the chosen click target with the
# ``data-mf-verify-box`` attribute so Python can scroll to it before clicking.
PAGE_VERIFICATION_JS = r"""
function __readVerification() {
    const PATTERN = /请验证您是真人|验证您是真人|verify you are human|i'?m a human/i;
    document.querySelectorAll('[data-mf-verify-box]').forEach(function (el) {
        el.removeAttribute('data-mf-verify-box');
    });
    const rectOf = function (el) {
        if (!el) return null;
        const style = window.getComputedStyle(el);
        if (style && (style.display === 'none' || style.visibility === 'hidden')) return null;
        const r = el.getBoundingClientRect();
        if (r.width < 1 || r.height < 1) return null;
        return [r.x, r.y, r.width, r.height];
    };
    const make = function (el, kind, rect, text) {
        return {
            kind: kind,
            rect: rect,
            text: (text || '').replace(/\s+/g, ' ').trim().slice(0, 60),
            tag: el.tagName,
            id: el.id || '',
            cls: (el.className || '').toString().slice(0, 60),
        };
    };

    const checkboxTarget = function (input, label, text) {
        const inputRect = rectOf(input);
        // Prefer the real checkbox when it is visible; otherwise click the
        // left edge of its label (custom checkboxes are often visually hidden).
        if (inputRect && inputRect[2] >= 8 && inputRect[3] >= 8) {
            return {obj: make(input, 'checkbox', inputRect, text), el: input};
        }
        const labelRect = rectOf(label);
        if (labelRect) return {obj: make(label, 'label', labelRect, text), el: label};
        return null;
    };

    let checkbox = null;
    let checkboxEl = null;
    let checkboxPresent = false;
    let checkboxSolved = false;
    for (const label of document.querySelectorAll('label')) {
        const text = label.innerText || label.textContent || '';
        if (!PATTERN.test(text)) continue;
        const input = label.querySelector('input[type="checkbox"]');
        if (!input) continue;
        if (input.checked) {
            checkboxSolved = true;
            continue;
        }
        checkboxPresent = true;
        const found = checkboxTarget(input, label, text);
        if (found) {
            checkbox = found.obj;
            checkboxEl = found.el;
            break;
        }
    }
    if (!checkbox) {
        for (const input of document.querySelectorAll('input[type="checkbox"]')) {
            const aria = input.getAttribute('aria-label') || input.getAttribute('title') || '';
            const id = input.id || '';
            let label = id ? document.querySelector('label[for="' + CSS.escape(id) + '"]') : null;
            const text = aria || (label ? (label.innerText || label.textContent || '') : '');
            if (!PATTERN.test(text)) continue;
            if (input.checked) {
                checkboxSolved = true;
                continue;
            }
            checkboxPresent = true;
            const found = checkboxTarget(input, label, text);
            if (found) {
                checkbox = found.obj;
                checkboxEl = found.el;
                break;
            }
        }
    }

    const text = (document.body ? document.body.innerText : '').replace(/\s+/g, ' ').slice(0, 300);
    const title = document.title || '';
    const challengeText = /just a moment|请稍候|attention required|checking your browser|正在进行安全验证|正在验证您是否是真人|verifying you are human|performing security verification/i
        .test(title + ' ' + text);

    const turn = document.querySelector('input[name="cf-turnstile-response"]');
    const turnstileToken = !!(turn && (turn.value || '').trim());
    let host = null;
    let hostEl = null;
    if (turn && !turnstileToken) {
        const widget = turn.closest ? turn.closest('.cf-turnstile') : null;
        const widgetSize = widget ? (widget.getAttribute('data-size') || '').toLowerCase() : '';
        const widgetRect = widget ? rectOf(widget) : null;
        if (widget && widgetSize !== 'invisible' && widgetRect
                && widgetRect[2] >= 60 && widgetRect[3] >= 20) {
            // Visible Turnstile widget: the checkbox sits on its left side.
            host = make(widget, 'turnstile', widgetRect, '');
            hostEl = widget;
        } else if (challengeText) {
            // Invisible managed challenge (Cloudflare / MediaFire "请稍候…"):
            // there is no visible checkbox. Click inside the widget's host
            // container with a real mouse event to satisfy the interaction.
            let el = turn.parentElement;
            while (el && el !== document.body) {
                const r = el.getBoundingClientRect();
                if (r.width > 100) {
                    const hitHeight = Math.max(r.height, 60);
                    host = make(el, 'turnstile', [r.x, r.y, r.width, hitHeight], '');
                    hostEl = el;
                    break;
                }
                el = el.parentElement;
            }
        }
    }
    let frame = null;
    let frameEl = null;
    if (!host && !turnstileToken) {
        const selectors = [
            'iframe[src*="challenges.cloudflare.com"]',
            'iframe[title*="Turnstile"]',
            'iframe[title*="Cloudflare"]',
        ];
        for (const selector of selectors) {
            for (const el of document.querySelectorAll(selector)) {
                const r = rectOf(el);
                if (r && r[2] >= 60 && r[3] >= 20) {
                    frame = make(el, 'turnstile', r, '');
                    frameEl = el;
                    break;
                }
            }
            if (frame) break;
        }
    }

    const target = checkbox || host || frame;
    const targetEl = checkboxEl || hostEl || frameEl;
    if (targetEl) targetEl.setAttribute('data-mf-verify-box', '1');

    return {
        url: location.href,
        title: title,
        text: text,
        readyState: document.readyState,
        turnstile: !!turn,
        turnstileToken: turnstileToken,
        checkboxPresent: checkboxPresent,
        checkboxSolved: checkboxSolved,
        challengeText: challengeText,
        target: target,
        host: host,
        checkbox: checkbox,
    };
}
"""


def read_page_state(driver: webdriver.Chrome) -> dict | None:
    """Return the verification-related state of the current page."""
    try:
        return driver.execute_script(PAGE_VERIFICATION_JS + "\nreturn __readVerification();")
    except WebDriverException:
        return None


def is_cloudflare_challenge(state: dict | None) -> bool:
    """Whether the page is showing a Cloudflare / human-verification screen."""
    if not state:
        return False
    if state.get("challengeText"):
        return True
    title = (state.get("title") or "").lower()
    text = state.get("text") or ""
    if "just a moment" in title or "请稍候" in title or "attention required" in title:
        return True
    return (
        "正在进行安全验证" in text
        or "正在验证您是否是真人" in text
        or "verifying you are human" in text.lower()
    )


def verification_present(state: dict | None) -> bool:
    """Whether a verification widget/challenge is currently on the page."""
    if not state:
        return False
    return bool(
        state.get("target")
        or state.get("checkboxPresent")
        or is_cloudflare_challenge(state)
    )


def _dispatch_mouse_click(driver: webdriver.Chrome, x: int, y: int) -> None:
    """Send a real left-click at viewport coordinates (trusted browser event)."""
    common = {"x": x, "y": y, "button": "left", "clickCount": 1}
    # A tiny move + press/release delay makes the gesture look less synthetic;
    # Cloudflare's invisible Turnstile is more likely to accept it promptly.
    driver.execute_cdp_cmd(
        "Input.dispatchMouseEvent", {"type": "mouseMoved", "x": max(0, x - 3), "y": y}
    )
    time.sleep(0.05)
    driver.execute_cdp_cmd("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
    time.sleep(0.05)
    driver.execute_cdp_cmd(
        "Input.dispatchMouseEvent", {"type": "mousePressed", "buttons": 1, **common}
    )
    time.sleep(0.08)
    driver.execute_cdp_cmd(
        "Input.dispatchMouseEvent", {"type": "mouseReleased", "buttons": 0, **common}
    )


def click_verification_box(driver: webdriver.Chrome, target: dict | None) -> bool:
    """Click the checkbox described by ``target`` (returned by page-state JS)."""
    if not isinstance(target, dict):
        return False
    kind = target.get("kind") or "turnstile"
    rect = target.get("rect")

    # Scroll the marked element into the viewport and re-measure it so the
    # click coordinates are accurate even on scrolled pages.
    try:
        elements = driver.find_elements(By.CSS_SELECTOR, "[data-mf-verify-box='1']")
        if elements:
            driver.execute_script(
                "arguments[0].scrollIntoView({block: 'center', inline: 'center'});",
                elements[0],
            )
            time.sleep(0.1)
            fresh = driver.execute_script(
                "const r = arguments[0].getBoundingClientRect();"
                "return [r.x, r.y, r.width, r.height];",
                elements[0],
            )
            if fresh and fresh[2] >= 1 and (fresh[3] >= 1 or kind == "turnstile"):
                rect = [fresh[0], fresh[1], fresh[2], fresh[3] if fresh[3] >= 1 else 60]
    except WebDriverException:
        pass

    if not rect or len(rect) != 4:
        return False
    x, y, width, height = (float(value) for value in rect)
    if kind == "checkbox":
        offsets = [(width / 2, height / 2)]
    elif kind == "label":
        # The square checkbox sits at the left edge of the label, centred vertically.
        offsets = [
            (min(18, width / 2), height / 2),
            (min(26, width / 2), height / 2),
            (min(12, width / 2), height / 2),
            (min(34, width / 2), height / 2),
        ]
    else:
        # Turnstile host / iframe: the box is on the left side, vertically centred.
        offsets = [
            (30, height / 2),
            (24, height / 2),
            (36, height / 2),
            (18, height / 2),
            (42, height / 2),
        ]

    for dx, dy in offsets:
        vx = int(round(x + dx))
        vy = int(round(y + dy))
        try:
            _dispatch_mouse_click(driver, vx, vy)
            return True
        except (WebDriverException, AttributeError):
            # Fall back to WebDriver actions when CDP is unavailable.
            try:
                body = driver.find_element(By.TAG_NAME, "body")
                br = body.rect
                ox = int(round(x + dx - (br["x"] + br["width"] / 2)))
                oy = int(round(y + dy - (br["y"] + br["height"] / 2)))
                ActionChains(driver).move_to_element_with_offset(body, ox, oy).pause(0.15).click().perform()
                return True
            except (WebDriverException, MoveTargetOutOfBoundsException):
                continue
    return False
