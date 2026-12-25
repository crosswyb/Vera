"""Small, validated data-only layout definitions. No code, expressions or template execution."""

import re
import secrets
import unicodedata
from live.store import require

DEFAULT_LAYOUT = {
    "name": "",
    "title_prefix": "",
    "date_style": "iso",
    "tasks": "checkbox",
    "tags": [],
    "properties": {},
}


def scalar(value, limit):
    return (
        isinstance(value, str)
        and len(value) <= limit
        and not any(unicodedata.category(c) in ("Cc", "Cf") for c in value)
    )


def layout(raw):
    require(
        isinstance(raw, dict) and set(raw) <= set(DEFAULT_LAYOUT), "模板属性无效", 400
    )
    result = {**DEFAULT_LAYOUT, **raw}
    require(
        scalar(result["name"], 48)
        and scalar(result["title_prefix"], 40)
        and result["date_style"] in ("iso", "cn", "none")
        and result["tasks"] in ("checkbox", "plain"),
        "模板日期、标题或任务样式无效",
        400,
    )
    tags = result["tags"]
    props = result["properties"]
    require(
        isinstance(tags, list)
        and len(tags) <= 12
        and all(scalar(t, 48) and re.fullmatch(r"[\w/-]{1,48}", t) for t in tags),
        "标签不符合格式",
        400,
    )
    require(
        isinstance(props, dict)
        and len(props) <= 12
        and all(
            scalar(k, 48)
            and re.fullmatch(r"[\w -]{1,48}", k)
            and not k.lower().startswith(
                ("vera", "tags", "alias", "cssclass", "publish")
            )
            and scalar(value, 160)
            for k, value in props.items()
        ),
        "自定义属性须为普通文本，不能替换系统字段",
        400,
    )
    result["tags"] = list(dict.fromkeys(tags))
    return result


def named(service, p, vid, inp, tid=None):
    from live.obsidian_vault import GRANT, public

    with service.store.transaction() as db:
        v = service.grant(db, p, vid)
        require(
            type(inp.get("expected_epoch")) is int
            and inp["expected_epoch"] == v["epoch"],
            "模板已变化，请刷新再试",
            409,
        )
        library = v.setdefault("template_library", {})
        if tid is None:
            name = inp.get("name")
            require(
                scalar(name, 48) and bool(name.strip()) and len(library) < 32,
                "命名副本无效或数量已满",
                400,
            )
            require(
                all(t["name"] != name.strip() for t in library.values()),
                "已有同名副本，原模板未改动",
                409,
            )
            tid = secrets.token_hex(12)
            library[tid] = {
                "name": name.strip(),
                "template": v["template"],
                "template_sections": v["template_sections"],
                "template_layout": layout(v.get("template_layout", {})),
                "folders": v.get("folders", {}),
            }
        else:
            require(tid in library, "模板副本不存在", 404)
            t = library[tid]
            # Changing a template never changes the current publication target or scope.
            v.update(
                {k: t[k] for k in ("template", "template_sections", "template_layout")}
            )
        v["epoch"] += 1
        service.store._put(db, GRANT, vid, v)
        out = {"vault": public(v), "template_id": tid}
    service.indexes.drop(vid)
    service.shares.forget(vid)
    service.index_monitor.refresh_registrations()
    return out
