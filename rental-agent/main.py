"""Rental-system analysis & rebuild agent.

Usage:
    python main.py explore   # log in, walk the system, build output/knowledge.json
    python main.py spec      # write output/spec/01_AS_IS_SPEC.md and 02_TO_BE_SPEC.md
    python main.py rebuild   # generate the new system's code in output/rebuild/
    python main.py all       # all three, in order
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

HERE = Path(__file__).resolve().parent
load_dotenv(HERE / ".env")

import llm  # noqa: E402  (reads CLAUDE_MODEL after .env is loaded)
from knowledge import NOTE_CATEGORIES, Knowledge  # noqa: E402
from prompts import (EXPLORER_SYSTEM, REBUILD_SYSTEM, SPEC_PROMPT,  # noqa: E402
                     SPEC_SYSTEM, UPGRADE_PROMPT)

OUT = HERE / "output"
SPEC_DIR = OUT / "spec"
REBUILD_DIR = OUT / "rebuild"


def env_bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


# --------------------------------------------------------------------------- tools
def T(name, description, props=None, required=None):
    return {"name": name, "description": description,
            "input_schema": {"type": "object", "properties": props or {}, "required": required or []}}


STR = {"type": "string"}
STR_LIST = {"type": "array", "items": {"type": "string"}}

BROWSER_TOOLS = [
    T("navigate", "Open a URL in the browser.", {"url": STR}, ["url"]),
    T("snapshot", "Get the current page structure: url, title, headings, tables (headers + sample rows), "
      "interactive elements with numeric refs, visible text. Refs are reassigned on every snapshot.",
      {"max_text": {"type": "integer", "description": "Max visible-text chars (default 6000)"}}),
    T("screenshot", "Take a screenshot (saved to disk and shown to you).",
      {"name": {"type": "string", "description": "Short descriptive name, e.g. 'contract-detail'"},
       "full_page": {"type": "boolean"}}, ["name"]),
    T("click", "Click an element by ref from the latest snapshot.", {"ref": STR}, ["ref"]),
    T("fill", "Type into an input by ref (for search/filter fields only - never to change data).",
      {"ref": STR, "text": STR}, ["ref", "text"]),
    T("select", "Choose an option in a <select> by ref (by visible label or value).",
      {"ref": STR, "option": STR}, ["ref", "option"]),
    T("press", "Press a keyboard key (e.g. Escape, Tab, PageDown, Enter).", {"key": STR}, ["key"]),
    T("go_back", "Browser back."),
    T("login", "Log in: the code fills the configured username/password into the given refs. You never see them.",
      {"username_ref": STR, "password_ref": STR,
       "submit_ref": {"type": "string", "description": "Ref of the login button (optional; Enter is used otherwise)"}},
      ["username_ref", "password_ref"]),
    T("api_log", "Backend requests (XHR/fetch) captured from the browser, with method, url, status, "
      "request body and response sample. Use 'since' (an index from a previous call) to see only new ones.",
      {"since": {"type": "integer"}}),
]

FIELD = {"type": "object", "properties": {
    "name": STR, "label": STR, "type": STR, "required": {"type": "boolean"},
    "values": {"type": "string", "description": "Options / format / validation"}, "notes": STR},
    "required": ["name"]}

KNOWLEDGE_TOOLS = [
    T("get_progress", "What has been documented so far, the pending queue, and previous session summaries."),
    T("set_system_info", "Save general facts about the system.",
      {"name": STR, "vendor_guess": STR, "tech_stack_guess": STR, "base_url": STR,
       "modules": STR_LIST, "roles": STR_LIST, "notes": STR}),
    T("record_screen", "Save/merge the documentation of one screen.", {
        "screen_id": {"type": "string", "description": "Stable id, e.g. 'contracts.list', 'contracts.detail'"},
        "title": STR, "url": STR, "module": STR, "purpose": STR,
        "fields": {"type": "array", "items": FIELD},
        "actions": {"type": "array", "items": STR, "description": "Buttons/actions and what each does"},
        "tables": {"type": "array", "items": STR, "description": "Lists/grids: columns, filters, sorting, paging"},
        "navigation": {"type": "array", "items": STR, "description": "Where you can go from here"},
        "api_endpoints": {"type": "array", "items": STR},
        "business_rules": {"type": "array", "items": STR},
        "screenshots": {"type": "array", "items": STR},
        "notes": STR}, ["screen_id", "title", "purpose"]),
    T("record_entity", "Save/merge a data entity (fields merge by name across calls).", {
        "name": {"type": "string", "description": "English singular, e.g. 'RentalContract'"},
        "hebrew_name": STR, "description": STR,
        "fields": {"type": "array", "items": FIELD},
        "relations": STR_LIST, "statuses": STR_LIST, "status_transitions": STR_LIST},
      ["name", "description"]),
    T("record_flow", "Save an end-to-end business process.",
      {"name": STR, "actors": STR_LIST, "steps": STR_LIST, "screens": STR_LIST, "notes": STR},
      ["name", "steps"]),
    T("add_note", "Save a finding.", {"category": {"type": "string", "enum": NOTE_CATEGORIES},
                                      "text": STR, "screen_id": STR}, ["category", "text"]),
    T("queue_add", "Add screens/areas still to explore.",
      {"items": {"type": "array", "items": {"type": "object", "properties": {"target": STR, "reason": STR},
                                            "required": ["target"]}}}, ["items"]),
    T("queue_done", "Mark a queue item as explored.", {"target": STR, "outcome": STR}, ["target"]),
    T("end_session", "End this exploration session.",
      {"summary": STR, "complete": {"type": "boolean"}}, ["summary", "complete"]),
]


def explorer_handler(browser, kb: Knowledge, state: dict):
    def handle(name: str, a: dict):
        match name:
            case "navigate": return browser.navigate(a["url"])
            case "snapshot": return browser.snapshot(a.get("max_text", 6000))
            case "screenshot":
                path, b64 = browser.screenshot(a["name"], a.get("full_page", False))
                return [{"type": "text", "text": f"Saved as {path}"},
                        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": b64}}]
            case "click": return browser.click(a["ref"])
            case "fill": return browser.fill(a["ref"], a["text"])
            case "select": return browser.select(a["ref"], a["option"])
            case "press": return browser.press(a["key"])
            case "go_back": return browser.go_back()
            case "login": return browser.fill_credentials(a["username_ref"], a["password_ref"], a.get("submit_ref"))
            case "api_log": return browser.api_log(a.get("since", 0))
            case "get_progress": return kb.progress()
            case "set_system_info": return kb.set_system_info(**a)
            case "record_screen": return kb.record_screen(a.pop("screen_id"), **a)
            case "record_entity": return kb.record_entity(a.pop("name"), **a)
            case "record_flow": return kb.record_flow(a.pop("name"), **a)
            case "add_note": return kb.add_note(a["category"], a["text"], a.get("screen_id"))
            case "queue_add": return kb.queue_add(a["items"])
            case "queue_done": return kb.queue_done(a["target"], a.get("outcome", ""))
            case "end_session":
                state["ended"] = True
                return kb.end_session(a["summary"], a["complete"])
        raise ValueError(f"Unknown tool {name}")
    return handle


# --------------------------------------------------------------------------- phases
def phase_explore(sessions: int, turns: int):
    from browser import BrowserSession

    url = os.getenv("TARGET_URL")
    if not url:
        sys.exit("Set TARGET_URL in .env")
    OUT.mkdir(exist_ok=True)
    kb = Knowledge(OUT / "knowledge.json")
    if kb.complete:
        print("Exploration already marked complete. Delete output/knowledge.json to start over.")
        return
    browser = BrowserSession(
        OUT, headed=env_bool("HEADED", True), allow_writes=env_bool("ALLOW_WRITES", False),
        username=os.getenv("TARGET_USERNAME", ""), password=os.getenv("TARGET_PASSWORD", ""),
        executable=os.getenv("BROWSER_EXECUTABLE") or None)
    client = llm.make_client()
    try:
        browser.navigate(url)
        for s in range(1, sessions + 1):
            print(f"\n===== Exploration session {s}/{sessions} =====")
            state = {"ended": False}
            first = (f"Start (session {s}). The browser is open at {browser.page.url}. "
                     f"Your turn budget for this session is {turns} turns; call end_session before it runs out.")
            llm.run_agent(client, system=EXPLORER_SYSTEM, tools=BROWSER_TOOLS + KNOWLEDGE_TOOLS,
                          first_message=first, handler=explorer_handler(browser, kb, state),
                          max_turns=turns, effort=os.getenv("EXPLORE_EFFORT", "high"),
                          is_done=lambda: state["ended"],
                          nudge="Continue exploring. Call end_session when this session's work is done.")
            if not state["ended"]:
                kb.end_session("Session hit its turn limit before end_session.", complete=False)
            if kb.complete:
                print("✅ Exploration complete.")
                break
    finally:
        browser.close()
    d = kb.data
    print(f"\nDocumented: {len(d['screens'])} screens, {len(d['entities'])} entities, "
          f"{len(d['flows'])} flows, {len(d['notes'])} notes -> {kb.path}")


def summarize_endpoints() -> str:
    path = OUT / "network.jsonl"
    if not path.exists():
        return "(none captured)"
    eps: dict[str, dict] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            c = json.loads(line)
        except json.JSONDecodeError:
            continue
        if c.get("type") == "document":
            continue
        p = urlparse(c["url"])
        norm = re.sub(r"/\d+(?=/|$)", "/{id}", p.path)
        key = f"{c['method']} {p.netloc}{norm}"
        e = eps.setdefault(key, {"count": 0, "statuses": set(), "query_keys": set()})
        e["count"] += 1
        e["statuses"].add(c["status"])
        e["query_keys"].update(k.split("=")[0] for k in p.query.split("&") if k)
        e.setdefault("request_body", c.get("request_body"))
        e.setdefault("response_sample", (c.get("response_sample") or "")[:800])
    return json.dumps({k: {**v, "statuses": sorted(v["statuses"]), "query_keys": sorted(v["query_keys"])}
                       for k, v in sorted(eps.items())}, ensure_ascii=False, indent=1)


def phase_spec():
    kb_path = OUT / "knowledge.json"
    if not kb_path.exists():
        sys.exit("Run 'explore' first (output/knowledge.json is missing).")
    SPEC_DIR.mkdir(parents=True, exist_ok=True)
    client = llm.make_client()

    print("📝 Writing AS-IS specification...")
    as_is = llm.complete(client, SPEC_SYSTEM, SPEC_PROMPT.format(
        knowledge=kb_path.read_text(encoding="utf-8"), endpoints=summarize_endpoints()))
    (SPEC_DIR / "01_AS_IS_SPEC.md").write_text(as_is, encoding="utf-8")

    print("🚀 Writing TO-BE specification (upgrades + architecture)...")
    to_be = llm.complete(client, SPEC_SYSTEM, UPGRADE_PROMPT.format(spec=as_is))
    (SPEC_DIR / "02_TO_BE_SPEC.md").write_text(to_be, encoding="utf-8")
    print(f"✅ Specs written to {SPEC_DIR}")


def _safe_path(rel: str) -> Path:
    p = (REBUILD_DIR / rel).resolve()
    if REBUILD_DIR.resolve() not in p.parents and p != REBUILD_DIR.resolve():
        raise ValueError("Path must stay inside the workspace")
    return p


REBUILD_TOOLS = [
    T("list_files", "List all files in the workspace."),
    T("read_file", "Read a workspace file.", {"path": STR}, ["path"]),
    T("write_file", "Create or overwrite a workspace file with complete content.",
      {"path": {"type": "string", "description": "Relative path, e.g. 'api/src/main.ts'"}, "content": STR},
      ["path", "content"]),
    T("finish", "Call when the MVP is fully implemented.", {"summary": STR}, ["summary"]),
]


def phase_rebuild(sessions: int, turns: int):
    as_is, to_be = SPEC_DIR / "01_AS_IS_SPEC.md", SPEC_DIR / "02_TO_BE_SPEC.md"
    if not (as_is.exists() and to_be.exists()):
        sys.exit("Run 'spec' first.")
    REBUILD_DIR.mkdir(parents=True, exist_ok=True)
    client = llm.make_client()
    state = {"done": False}

    def handle(name, a):
        match name:
            case "list_files":
                files = [str(p.relative_to(REBUILD_DIR)) for p in REBUILD_DIR.rglob("*") if p.is_file()]
                return "\n".join(sorted(files)) or "(empty)"
            case "read_file": return _safe_path(a["path"]).read_text(encoding="utf-8")
            case "write_file":
                p = _safe_path(a["path"])
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(a["content"], encoding="utf-8")
                return f"Wrote {a['path']} ({len(a['content'])} chars)"
            case "finish":
                state["done"] = True
                (REBUILD_DIR / "docs").mkdir(exist_ok=True)
                (REBUILD_DIR / "docs" / "FINISH_SUMMARY.md").write_text(a["summary"], encoding="utf-8")
                return "Done."
        raise ValueError(f"Unknown tool {name}")

    specs = (f"=== AS-IS SPEC ===\n{as_is.read_text(encoding='utf-8')}\n\n"
             f"=== TO-BE SPEC ===\n{to_be.read_text(encoding='utf-8')}")
    for s in range(1, sessions + 1):
        print(f"\n===== Rebuild session {s}/{sessions} =====")
        llm.run_agent(client, system=REBUILD_SYSTEM, tools=REBUILD_TOOLS,
                      first_message=f"{specs}\n\nSession {s}. Call list_files first, then continue building.",
                      handler=handle, max_turns=turns, effort=os.getenv("REBUILD_EFFORT", "high"),
                      is_done=lambda: state["done"],
                      nudge="Continue building. Call finish only when the MVP is complete.")
        if state["done"]:
            break
    print(f"✅ Code is in {REBUILD_DIR}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("phase", choices=["explore", "spec", "rebuild", "all"])
    ap.add_argument("--sessions", type=int, default=6, help="Max sessions (explore/rebuild)")
    ap.add_argument("--turns", type=int, default=60, help="Max agent turns per session")
    args = ap.parse_args()
    if args.phase in ("explore", "all"):
        phase_explore(args.sessions, args.turns)
    if args.phase in ("spec", "all"):
        phase_spec()
    if args.phase in ("rebuild", "all"):
        phase_rebuild(args.sessions, args.turns)


if __name__ == "__main__":
    main()
