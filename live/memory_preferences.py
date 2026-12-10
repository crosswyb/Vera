"""Personal presentation preferences. Feedback stays local and carries no prose."""

import hashlib
import json
import re
import unicodedata

from live.store import require, uid


STYLES = {
    "order": ("内容顺序", {"decision_first": "先写结论", "discussion_first": "先写讨论过程"}),
    "detail": ("内容详略", {"concise": "简洁一些", "detailed": "保留更多细节"}),
    "format": ("呈现形式", {"bullets": "分点呈现", "paragraphs": "用短段落呈现"}),
}
WRITING_INSTRUCTIONS = {
    "decision_first": "先交代已有证据支持的结论或决定，再写讨论和条件。",
    "discussion_first": "先简述讨论过程和关键分歧，再交代已有证据支持的结论或决定。",
    "concise": "压缩重复的背景，保留决定、条件和依据。",
    "detailed": "保留材料明确支持的条件、理由和执行细节。",
    "bullets": "有多个并列要点时用分点呈现。",
    "paragraphs": "用短段落分隔要点。",
}
STORAGE_KIND = "wb_memory_preferences"
TERM_KINDS = {"alias", "term"}
MAX_TERMS = 64
TERM_PUNCTUATION = " ._-+/#()（）·&'’"


def folded(text):
    return unicodedata.normalize("NFKC", text).casefold()


def normalize_term(value):
    require(isinstance(value, str) and 0 < len(value) <= 80, "请输入 80 字以内的称呼", 400)
    value = unicodedata.normalize("NFC", value.strip())
    require(any(char.isalnum() for char in value) and all(
        char.isalnum() or char in TERM_PUNCTUATION for char in value
    ), "称呼只能包含文字、数字、空格和名称中的常见符号", 400)
    return value


def style_value(key, value):
    require(isinstance(key, str) and key in STYLES and isinstance(value, str) and value in STYLES[key][1],
            "请选择可用的写法偏好", 400)


def mentions(text, term):
    term = folded(term)
    if re.fullmatch(r"[\x00-\x7f]+", term):
        return re.search(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])", text) is not None
    return term in text


def label_for(rule):
    if rule["kind"] == "style":
        return STYLES[rule["key"]][1][rule["value"]]
    return f"{rule['key']} → {rule['value']}"


class MemoryPreferences:
    def __init__(self, store):
        self.store = store

    @staticmethod
    def _read(db, project_id):
        row = db.execute("SELECT data FROM records WHERE kind=? AND id=?", (STORAGE_KIND, project_id)).fetchone()
        return json.loads(row[0]) if row else {"rules": [], "signals": {}}

    def _save(self, db, project_id, state):
        db.execute("PRAGMA secure_delete=ON")
        self.store._put(db, STORAGE_KIND, project_id, state)

    def _personal_state(self, db, principal):
        project_id = principal["project_id"]
        self.store._acl(db, principal, project_id, {"owner"})
        return project_id, self._read(db, project_id)

    @staticmethod
    def _candidates(state):
        active = {rule["key"]: rule for rule in state["rules"] if rule["kind"] == "style"}
        result = []
        for key, signals in sorted(state["signals"].items()):
            selected = active.get(key, {})
            if selected.get("source") == "manual":
                continue
            votes = {}
            for mid, signal in signals.items():
                value = signal["value"]
                if not signal["used"] and value != selected.get("value"):
                    votes.setdefault(value, []).append(mid)
            ranked = sorted(votes.items(), key=lambda item: len(item[1]), reverse=True)
            if not ranked or len(ranked[0][1]) < 2 or (len(ranked) > 1 and len(ranked[0][1]) == len(ranked[1][1])):
                continue
            value, mids = ranked[0]
            signature = json.dumps([key, value, sorted(mids)], separators=(",", ":"))
            candidate = {"kind": "style", "key": key, "value": value, "source": "candidate",
                         "id": "candidate-" + hashlib.sha256(signature.encode()).hexdigest()[:24],
                         "meeting_count": len(mids)}
            result.append({**candidate, "label": label_for(candidate)})
        return result

    def _present(self, state):
        rules = sorted(state["rules"], key=lambda rule: (rule["kind"], folded(rule["key"])))
        return {
            "rules": [{**rule, "label": label_for(rule)} for rule in rules],
            "candidates": self._candidates(state),
            "styles": [{"key": key, "label": label,
                        "options": [{"value": value, "label": name} for value, name in options.items()]}
                       for key, (label, options) in STYLES.items()],
        }

    def list(self, principal):
        with self.store.read_transaction() as db:
            _, state = self._personal_state(db, principal)
            return self._present(state)

    def _consume_feedback(self, state, key, value=None):
        for signal in state["signals"].get(key, {}).values():
            if value is None or signal["value"] == value:
                signal["used"] = True

    def _save_manual(self, principal, value, rule_id=None):
        require(isinstance(value, dict) and value.keys() == {"kind", "key", "value"}, "写法偏好格式无效", 400)
        kind, key, setting = value["kind"], value["key"], value["value"]
        require(isinstance(kind, str) and kind in TERM_KINDS | {"style"}, "记忆规则类型无效", 400)
        if kind == "style":
            style_value(key, setting)
        else:
            key, setting = normalize_term(key), normalize_term(setting)
            require(key != setting, "请填写不同的称呼", 400)

        with self.store.transaction() as db:
            project_id, state = self._personal_state(db, principal)
            rules = state["rules"]
            previous = next((rule for rule in rules if rule["id"] == rule_id), None)
            if rule_id is not None:
                require(previous is not None, "记忆规则已不存在", 404)
            competing = next((rule for rule in rules if rule is not previous and rule["kind"] == kind
                              and folded(rule["key"]) == folded(key)), None)
            require(competing is None or competing["source"] == "learned", "已有同项记忆规则，请修改现有规则", 409)
            if previous:
                rules.remove(previous)
                if previous["kind"] == "style":
                    self._consume_feedback(state, previous["key"])
            if competing:
                rules.remove(competing)
            if kind == "style":
                self._consume_feedback(state, key)
            else:
                require(sum(rule["kind"] in TERM_KINDS for rule in rules) < MAX_TERMS,
                        "自定义称呼已达到上限", 409)
            existing = previous or competing
            rules.append({"id": existing["id"] if existing else uid("memory"), "source": "manual",
                          "kind": kind, "key": key, "value": setting})
            self._save(db, project_id, state)
            return self._present(state)

    def create(self, principal, value):
        return self._save_manual(principal, value)

    def update(self, principal, rule_id, value):
        return self._save_manual(principal, value, rule_id)

    def delete(self, principal, rule_id):
        with self.store.transaction() as db:
            project_id, state = self._personal_state(db, principal)
            rule = next((rule for rule in state["rules"] if rule["id"] == rule_id), None)
            require(rule is not None, "记忆规则已不存在", 404)
            state["rules"].remove(rule)
            if rule["kind"] == "style":
                self._consume_feedback(state, rule["key"])
            self._save(db, project_id, state)
            return self._present(state)

    def feedback(self, principal, mid, value):
        require(isinstance(value, dict) and value.keys() == {"surface", "key", "value"}, "偏好反馈格式无效", 400)
        surface, key, setting = value["surface"], value["key"], value["value"]
        require(surface in ("answer", "summary"), "请选择可用的反馈来源", 400)
        style_value(key, setting)
        with self.store.transaction() as db:
            project_id, state = self._personal_state(db, principal)
            meeting = self.store._get(db, "wb_meeting", mid)
            require(meeting["project_id"] == project_id)
            require(meeting["state"] in {"active", "ended"}, "会议不可用", 409)
            if surface == "summary":
                summary = meeting.get("summary", {})
                require(summary.get("result") or summary.get("has_result"), "暂无可反馈的纪要", 409)
            active = next((rule for rule in state["rules"] if rule["kind"] == "style" and rule["key"] == key), {})
            signals = state["signals"].setdefault(key, {})
            previous = signals.get(mid)
            if active.get("source") == "manual" or (previous and previous["used"]):
                return self._present(state)
            if not previous or previous["value"] != setting:
                signals[mid] = {"value": setting, "used": False}
                self._save(db, project_id, state)
            return self._present(state)

    def resolve(self, principal, candidate_id, action):
        require(action in ("confirm", "ignore"), "请选择确认或忽略", 400)
        with self.store.transaction() as db:
            project_id, state = self._personal_state(db, principal)
            candidate = next((item for item in self._candidates(state) if item["id"] == candidate_id), None)
            require(candidate is not None, "偏好候选已变化，请重新查看", 409)
            key, setting = candidate["key"], candidate["value"]
            if action == "confirm":
                previous = next((rule for rule in state["rules"] if rule["kind"] == "style" and rule["key"] == key), None)
                if previous:
                    previous["value"] = setting
                else:
                    state["rules"].append({"id": uid("memory"), "kind": "style", "key": key,
                                           "value": setting, "source": "learned"})
                self._consume_feedback(state, key)
            else:
                self._consume_feedback(state, key, setting)
            self._save(db, project_id, state)
            return self._present(state)

    def forget_meeting(self, db, mid, project_id):
        state = self._read(db, project_id)
        removed = False
        for signals in state["signals"].values():
            if signals.pop(mid, None) is not None:
                removed = True
        if removed:
            self._save(db, project_id, state)

    def aliases(self, db, project_id):
        return [(rule["key"], rule["value"]) for rule in self._read(db, project_id)["rules"] if rule["kind"] == "alias"]

    @staticmethod
    def scoped_model_preferences(rules, surface, texts, custom_hotwords=()):
        style = [WRITING_INSTRUCTIONS[rule["value"]] for rule in rules
                 if rule["kind"] == "style" and (surface != "summary" or rule["key"] != "format")]
        preferred_terms = []
        term_rules = [rule for rule in rules if rule["kind"] in TERM_KINDS]
        if term_rules:
            context = folded("\n".join(texts))
            for rule in term_rules:
                if mentions(context, rule["key"]) or mentions(context, rule["value"]):
                    preferred_terms.append({"kind": rule["kind"], "mentioned_as": rule["key"],
                                            "preferred_as": rule["value"]})
        if surface == "summary" and custom_hotwords:
            seen_preferred = {folded(item.get("preferred_as", "")) for item in preferred_terms}
            for raw in custom_hotwords:
                term = unicodedata.normalize("NFC", str(raw or "").strip())
                if not term:
                    continue
                key = folded(term)
                if key in seen_preferred:
                    continue
                seen_preferred.add(key)
                preferred_terms.append({"kind": "hotword", "preferred_as": term})
                if len(preferred_terms) >= MAX_TERMS:
                    break
        output = {}
        if style:
            output["writing_preferences"] = style
        if preferred_terms:
            output["preferred_terms"] = preferred_terms
        return output

    def model_preferences(self, db, project_id, surface, texts=()):
        return self.scoped_model_preferences(self._read(db, project_id)["rules"], surface, texts)

    def summary_settings(self, db, project_id):
        rules = self._read(db, project_id)["rules"]
        presentation = {rule["key"]: rule["value"] for rule in rules
                        if rule["kind"] == "style" and rule["key"] in {"order", "format"}}
        return rules, presentation
