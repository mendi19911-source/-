"""Knowledge base the explorer agent builds while it walks the system.

Everything is persisted to output/knowledge.json after every write, so a run
can be stopped and resumed, and later phases (spec, rebuild) read from it.
"""

from __future__ import annotations

import json
from pathlib import Path

EMPTY = {
    "system": {},          # name, vendor guess, tech stack guess, base url
    "screens": {},         # screen_id -> screen record
    "entities": {},        # entity name -> entity record
    "flows": {},           # flow name -> flow record
    "notes": [],           # {category, text, screen_id?}
    "queue": [],           # {target, reason, done}
    "sessions": [],        # summaries written at the end of each exploration session
}

NOTE_CATEGORIES = [
    "business_rule", "permission", "report", "integration", "calculation",
    "validation", "pain_point", "upgrade_idea", "open_question", "tech",
]


class Knowledge:
    def __init__(self, path: Path):
        self.path = path
        if path.exists():
            self.data = json.loads(path.read_text(encoding="utf-8"))
            for k, v in EMPTY.items():
                self.data.setdefault(k, type(v)())
        else:
            self.data = json.loads(json.dumps(EMPTY))

    def save(self):
        self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---- writers (exposed as tools) ----
    def set_system_info(self, **info) -> str:
        self.data["system"].update({k: v for k, v in info.items() if v})
        self.save()
        return "System info saved."

    def record_screen(self, screen_id: str, **rec) -> str:
        old = self.data["screens"].get(screen_id, {})
        merged = {**old, **{k: v for k, v in rec.items() if v not in (None, "", [])}}
        self.data["screens"][screen_id] = merged
        for q in self.data["queue"]:
            if q["target"] in (screen_id, rec.get("url")):
                q["done"] = True
        self.save()
        return f"Screen '{screen_id}' saved ({len(self.data['screens'])} screens documented)."

    def record_entity(self, name: str, **rec) -> str:
        old = self.data["entities"].get(name, {})
        fields = {f["name"]: f for f in old.get("fields", [])}
        for f in rec.pop("fields", []) or []:
            fields[f["name"]] = {**fields.get(f["name"], {}), **f}
        merged = {**old, **{k: v for k, v in rec.items() if v not in (None, "", [])}, "fields": list(fields.values())}
        self.data["entities"][name] = merged
        self.save()
        return f"Entity '{name}' saved with {len(merged['fields'])} fields."

    def record_flow(self, name: str, **rec) -> str:
        self.data["flows"][name] = {**self.data["flows"].get(name, {}), **rec}
        self.save()
        return f"Flow '{name}' saved."

    def add_note(self, category: str, text: str, screen_id: str | None = None) -> str:
        if text not in {n["text"] for n in self.data["notes"]}:
            self.data["notes"].append({"category": category, "text": text, "screen_id": screen_id})
            self.save()
        return "Note saved."

    def queue_add(self, items: list[dict]) -> str:
        known = {q["target"] for q in self.data["queue"]}
        added = 0
        for it in items:
            if it["target"] not in known and it["target"] not in self.data["screens"]:
                self.data["queue"].append({"target": it["target"], "reason": it.get("reason", ""), "done": False})
                added += 1
        self.save()
        return f"Added {added} items. Pending: {sum(not q['done'] for q in self.data['queue'])}."

    def queue_done(self, target: str, outcome: str = "") -> str:
        for q in self.data["queue"]:
            if q["target"] == target:
                q["done"] = True
                q["outcome"] = outcome
        self.save()
        return "Marked done."

    # ---- readers ----
    def progress(self) -> str:
        d = self.data
        return json.dumps({
            "system": d["system"],
            "screens_documented": {k: v.get("title", "") for k, v in d["screens"].items()},
            "entities": {k: len(v.get("fields", [])) for k, v in d["entities"].items()},
            "flows": list(d["flows"]),
            "notes_by_category": {c: sum(n["category"] == c for n in d["notes"]) for c in NOTE_CATEGORIES},
            "queue_pending": [q for q in d["queue"] if not q["done"]][:60],
            "previous_sessions": [s["summary"] for s in d["sessions"][-5:]],
        }, ensure_ascii=False)

    def end_session(self, summary: str, complete: bool) -> str:
        self.data["sessions"].append({"summary": summary, "complete": complete})
        self.save()
        return "Session closed."

    @property
    def complete(self) -> bool:
        return bool(self.data["sessions"]) and self.data["sessions"][-1].get("complete", False)
