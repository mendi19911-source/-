"""Browser layer: Playwright session the agent drives through tools.

Safety:
- Credentials are filled by code from env vars; the model never sees them,
  and they are redacted from captured network traffic.
- Clicks on elements that look like write/destructive actions need human
  confirmation in the terminal unless ALLOW_WRITES=true.
- JS confirm()/prompt() dialogs are dismissed (= "Cancel") by default.
"""

from __future__ import annotations

import base64
import json
import re
import sys
import time
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

RISKY_RE = re.compile(
    r"(מחק|מחיקה|הסר|בטל|ביטול|שמור|שמירה|אשר|אישור|שלח|עדכן|עדכון|הוסף|צור|הפק|חייב|חיוב|תשלום|"
    r"סגור עסקה|התנתק|יציאה|"
    r"delete|remove|cancel|save|submit|confirm|update|create|add|issue|charge|pay|refund|logout|sign out)",
    re.IGNORECASE,
)

SNAPSHOT_JS = r"""
(maxText) => {
  const vis = el => {
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const clean = t => (t || '').replace(/\s+/g, ' ').trim();
  document.querySelectorAll('[data-agent-ref]').forEach(e => e.removeAttribute('data-agent-ref'));
  const sel = 'a[href], button, input, select, textarea, [role=button], [role=link], [role=tab], [role=menuitem], [onclick], summary, label[for]';
  const items = [];
  let i = 0;
  for (const el of document.querySelectorAll(sel)) {
    if (!vis(el) || el.tagName === 'LABEL') continue;
    if (el.type === 'hidden') continue;
    const ref = String(++i);
    el.setAttribute('data-agent-ref', ref);
    let label = clean(el.getAttribute('aria-label') || el.innerText || el.value || el.placeholder || el.title || el.name || el.id);
    if (el.id) {
      const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (l) label = clean(l.innerText) + (label ? ` | ${label}` : '');
    }
    const it = { ref, tag: el.tagName.toLowerCase(), label: label.slice(0, 80) };
    if (el.type) it.type = el.type;
    if (el.name) it.name = el.name;
    if (el.required) it.required = true;
    if (el.disabled) it.disabled = true;
    if (el.tagName === 'A') it.href = el.getAttribute('href');
    if (el.tagName === 'SELECT') it.options = [...el.options].slice(0, 25).map(o => clean(o.text));
    if (['INPUT','TEXTAREA'].includes(el.tagName) && el.type !== 'password' && el.value) it.value = el.value.slice(0, 40);
    items.push(it);
    if (items.length >= 250) break;
  }
  const tables = [...document.querySelectorAll('table')].filter(vis).slice(0, 6).map(t => {
    const head = t.querySelector('thead tr') || t.querySelector('tr');
    const headers = head ? [...head.children].map(h => clean(h.innerText)).slice(0, 30) : [];
    const rows = [...t.querySelectorAll('tbody tr')].slice(0, 3).map(r => [...r.children].map(c => clean(c.innerText).slice(0, 40)));
    return { headers, sample_rows: rows, row_count: t.querySelectorAll('tbody tr').length };
  });
  const headings = [...document.querySelectorAll('h1,h2,h3,h4,legend,.title,.page-title')].filter(vis).map(h => clean(h.innerText)).filter(Boolean).slice(0, 30);
  const text = clean(document.body ? document.body.innerText : '').slice(0, maxText);
  const frames = [...document.querySelectorAll('iframe')].map(f => f.src).filter(Boolean);
  return { url: location.href, title: document.title, headings, tables, interactive: items, text, iframes: frames };
}
"""


class BrowserSession:
    def __init__(self, out_dir: Path, headed: bool, allow_writes: bool,
                 username: str, password: str, executable: str | None = None):
        self.out_dir = out_dir
        self.shots_dir = out_dir / "screenshots"
        self.shots_dir.mkdir(parents=True, exist_ok=True)
        self.net_file = out_dir / "network.jsonl"
        self.allow_writes = allow_writes
        self.username = username
        self.password = password
        self.api_calls: list[dict] = []
        self.dialogs: list[str] = []
        self._pw = sync_playwright().start()
        launch = {"headless": not headed}
        if executable:
            launch["executable_path"] = executable
        self._browser = self._pw.chromium.launch(**launch)
        self._ctx = self._browser.new_context(viewport={"width": 1440, "height": 900}, locale="he-IL")
        self.page: Page = self._ctx.new_page()
        self._ctx.on("page", self._on_new_page)
        self._wire(self.page)

    # ---------- internals ----------
    def _on_new_page(self, page: Page):
        self.page = page
        self._wire(page)

    def _wire(self, page: Page):
        page.on("dialog", self._on_dialog)
        page.on("response", self._on_response)

    def _on_dialog(self, dialog):
        msg = f"[{dialog.type}] {dialog.message}"
        self.dialogs.append(msg)
        if dialog.type == "alert":
            dialog.accept()
        elif self.allow_writes and dialog.type == "confirm":
            dialog.accept()
        else:
            dialog.dismiss()

    def _redact(self, s: str | None) -> str | None:
        if not s:
            return s
        for secret in (self.password, self.username):
            if secret and len(secret) >= 4:
                s = s.replace(secret, "***")
        return s

    def _on_response(self, resp):
        try:
            req = resp.request
            if req.resource_type not in ("xhr", "fetch", "document"):
                return
            entry = {
                "i": len(self.api_calls),
                "t": time.strftime("%H:%M:%S"),
                "method": req.method,
                "url": self._redact(req.url),
                "status": resp.status,
                "type": req.resource_type,
            }
            if req.method != "GET":
                entry["request_body"] = (self._redact(req.post_data) or "")[:1500]
            ctype = resp.headers.get("content-type", "")
            entry["content_type"] = ctype.split(";")[0]
            if req.resource_type != "document" and ("json" in ctype or "xml" in ctype or "text/plain" in ctype):
                try:
                    entry["response_sample"] = self._redact(resp.text())[:2000]
                except Exception:
                    pass
            self.api_calls.append(entry)
            with self.net_file.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _settle(self):
        try:
            self.page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:
            pass

    def _confirm(self, what: str) -> bool:
        if self.allow_writes:
            return True
        if not sys.stdin.isatty():
            return False
        ans = input(f"\n⚠️  הסוכן רוצה לבצע פעולה שעלולה לשנות נתונים:\n    {what}\n    לאשר? [y/N] ").strip().lower()
        return ans in ("y", "yes", "כ", "כן")

    def _loc(self, ref: str):
        return self.page.locator(f'[data-agent-ref="{ref}"]').first

    # ---------- tools ----------
    def navigate(self, url: str) -> str:
        self.page.goto(url, wait_until="domcontentloaded", timeout=45000)
        self._settle()
        return f"Navigated. Now at {self.page.url} — title: {self.page.title()}"

    def snapshot(self, max_text: int = 6000) -> str:
        data = self.page.evaluate(SNAPSHOT_JS, max_text)
        if self.dialogs:
            data["recent_dialogs"] = self.dialogs[-5:]
        return json.dumps(data, ensure_ascii=False)

    def screenshot(self, name: str, full_page: bool = False) -> tuple[str, str]:
        safe = re.sub(r"[^\w\-א-ת]+", "_", name)[:60] or "shot"
        path = self.shots_dir / f"{int(time.time())}_{safe}.png"
        png = self.page.screenshot(path=str(path), full_page=full_page)
        return str(path.relative_to(self.out_dir)), base64.b64encode(png).decode()

    def click(self, ref: str) -> str:
        loc = self._loc(ref)
        if loc.count() == 0:
            return f"No element with ref {ref}. Take a new snapshot (refs change every snapshot)."
        label = (loc.inner_text(timeout=2000) or loc.get_attribute("value") or loc.get_attribute("aria-label") or "").strip()[:80]
        if RISKY_RE.search(label) and not self._confirm(f'לחיצה על "{label}" בדף {self.page.url}'):
            return f'BLOCKED: clicking "{label}" looks like a write/destructive action and was not approved. Do not retry; document what it would do instead.'
        before = self.page.url
        loc.click(timeout=10000)
        self._settle()
        return f'Clicked "{label}". URL: {before} -> {self.page.url}'

    def fill(self, ref: str, text: str) -> str:
        loc = self._loc(ref)
        if loc.count() == 0:
            return f"No element with ref {ref}."
        loc.fill(text, timeout=10000)
        return f"Filled ref {ref}."

    def select(self, ref: str, option: str) -> str:
        loc = self._loc(ref)
        if loc.count() == 0:
            return f"No element with ref {ref}."
        try:
            loc.select_option(label=option, timeout=5000)
        except Exception:
            loc.select_option(value=option, timeout=5000)
        self._settle()
        return f"Selected '{option}' in ref {ref}."

    def press(self, key: str) -> str:
        if key.lower() == "enter" and not self._confirm(f"לחיצת Enter (עלולה לשלוח טופס) בדף {self.page.url}"):
            return "BLOCKED: Enter was not approved. Use click on a search/filter button instead."
        self.page.keyboard.press(key)
        self._settle()
        return f"Pressed {key}. URL: {self.page.url}"

    def go_back(self) -> str:
        self.page.go_back(wait_until="domcontentloaded")
        self._settle()
        return f"Back. URL: {self.page.url}"

    def fill_credentials(self, username_ref: str, password_ref: str, submit_ref: str | None) -> str:
        if not (self.username and self.password):
            return "No credentials configured in .env (TARGET_USERNAME / TARGET_PASSWORD)."
        self._loc(username_ref).fill(self.username)
        self._loc(password_ref).fill(self.password)
        if submit_ref:
            self._loc(submit_ref).click()
        else:
            self._loc(password_ref).press("Enter")
        self._settle()
        return f"Credentials submitted. Now at {self.page.url} — title: {self.page.title()}"

    def api_log(self, since: int = 0, only_api: bool = True) -> str:
        calls = [c for c in self.api_calls[since:] if not only_api or c["type"] != "document"]
        return json.dumps({"total": len(self.api_calls), "calls": calls[-40:]}, ensure_ascii=False)

    def close(self):
        try:
            self._ctx.close()
            self._browser.close()
        finally:
            self._pw.stop()
