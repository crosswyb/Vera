"""Opaque model catalog and safe profile selection."""
from __future__ import annotations

import hashlib
import hmac
import json

_DEEPSEEK_MODELS = frozenset(("deepseek-v4-pro", "deepseek-v4-flash", "deepseek-pro", "deepseek-flash"))
_DEEPSEEK_EFFORTS = ("high", "max")


def _mac(key, domain, value):
    return hmac.new(key, f"{domain}:{value}".encode(), hashlib.sha256).hexdigest()


def _profile_id(key, model):
    return _mac(key, "ask-model-id", json.dumps(model.profile_key()))


def _version(key, model, revision):
    return _mac(key, "ask-model-version", f"{revision}:{model.model_dump_json()}")


def _profiles(settings):
    return [model for model in settings.model_profiles if model.enabled and model.configured]


def _efforts(model) -> list[str]:
    official = (
        model.provider == "deepseek"
        and model.name in _DEEPSEEK_MODELS
        and model.thinking == "enabled"
        and model.official_deepseek()
    )
    return list(_DEEPSEEK_EFFORTS) if official else []


def catalog(settings, key) -> dict:
    with settings.lock:
        current = settings.current.model
        profiles, entries, used = _profiles(settings), [], {}
        for model in profiles:
            if sum(item.name == model.name for item in profiles) == 1:
                label = model.name
            else:
                provider = "DeepSeek" if model.provider == "deepseek" else "兼容服务"
                name = f"{model.name} · {provider}"
                used[name] = used.get(name, 0) + 1
                label = f"{name} {used[name]}"
            entries.append({"id": _profile_id(key, model), "version": _version(key, model, settings.current.revision),
                            "name": label, "default_effort": model.reasoning_effort, "efforts": _efforts(model)})
        return {"profiles": entries, "default_id": _profile_id(key, current) if current in profiles else None}


def select(settings, key, model_id=None, version=None, effort=None):
    with settings.lock:
        current = settings.current.model
        if model_id is None:
            if version is not None or effort is not None:
                raise ValueError("请先选择文字模型")
            if not (current.enabled and current.configured):
                raise ValueError("当前模型未启用或未配置")
            return current
        else:
            target = next(
                (model for model in _profiles(settings) if _profile_id(key, model) == model_id),
                None,
            )
            if target is None:
                raise ValueError("模型不存在")
            if version is None:
                raise ValueError("显式选择模型时必须提供当前版本")

        if version != _version(key, target, settings.current.revision):
            raise ValueError("模型配置已更新，请刷新目录后重试")
        if effort is not None and effort not in _efforts(target):
            raise ValueError("所选模型不支持该推理强度")

        updates = {} if effort is None else {"reasoning_effort": effort}
        return target.model_copy(update=updates)
