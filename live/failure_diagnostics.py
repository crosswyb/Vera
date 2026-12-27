"""Bounded failure facts and remedies; never retain exception messages or payloads."""

import errno
import json
import sqlite3
import ssl

import requests


STAGES = {"detecting": "问题识别", "synthesizing": "整理回答", "searching": "搜索资料",
          "reading": "读取原文", "summarizing": "生成纪要", "publishing": "保存文档",
          "claim_audit": "风险审校", "scene_gate": "场景分流"}
REASONS = {
    "read_timeout": ("响应超时", "等待服务响应时发生读取超时，未收到完整结果。", "对照实际耗时检查网络和服务状态；读取超时不等同于上游限流。"),
    "connect_timeout": ("连接超时", "在 {timeout} 秒连接时限内未能建立服务连接。", "检查网络和服务地址后重试。"),
    "tls_handshake_timeout": ("安全连接握手超时", "在 {timeout} 秒连接时限内未完成 HTTPS 安全握手，尚未取得模型响应。", "检查网络、VPN 和服务接入节点；这不是模型生成超时或限流的证据。"),
    "tls_handshake_interrupted": ("安全连接握手中断", "建立 HTTPS 连接时对端中断握手，本次请求尚未发出。", "请检查网络和服务接入节点。"),
    "tls_error": ("安全连接失败", "TLS 证书或安全连接校验失败。", "检查系统时间、证书和服务地址后重试。"),
    "dns_error": ("域名解析失败", "无法解析服务地址的域名。", "检查 BaseURL 和本机 DNS 或网络连接。"),
    "connection_refused": ("连接被拒绝", "目标服务拒绝建立连接。", "确认服务已启动，端口和 BaseURL 正确。"),
    "network_unreachable": ("网络不可达", "本机无法到达目标服务所在的网络。", "检查网络、VPN、路由和服务地址后重试。"),
    "proxy_error": ("代理连接失败", "无法通过代理连接服务。", "检查代理设置和网络连接。"),
    "connection_interrupted": ("连接中断", "接收响应时连接中断，未收到完整结果。", "检查网络或服务状态后手动重试。"),
    "connection_error": ("连接失败", "无法完成与服务的连接。", "检查网络、BaseURL 和服务状态后重试。"),
    "request_timeout": ("请求超时", "请求等待超时。", "检查服务状态和等待时限后重试。"),
    "response_too_large": ("响应过大", "响应超过应用的 1 MB 接收上限。", "缩小问题范围，或使用输出更简洁的模型。"),
    "response_deadline": ("响应接收超时", "达到应用的 {timeout} 秒总等待时限，响应尚未接收完成。", "若仍在持续接收推理，可增加等待时限，或选择响应更快的模型/推理强度；这不是限流的证据。"),
    "request_interrupted": ("请求被中断", "应用退出或执行器停止时，请求尚未完成。", "重新打开应用后，可手动重试此问题。"),
    "unknown_outcome": ("未收到完整结果", "旧记录未保留具体错误，无法进一步判断原因。", "可手动重试；新请求会保留具体错误和失败环节。"),
    "budget_exhausted": ("调用额度已用完", "已达到本机设置的调用次数上限。", "在设置中检查调用额度。"),
    "unexpected_error": ("应用处理异常", "应用处理请求时发生异常。", "查看错误详情；重试仍失败时请保留运行记录。"),
}


class RequestOutcomeUnknown(RuntimeError):
    def __init__(self, message="request outcome unknown", *, diagnostic=None):
        super().__init__("request outcome unknown")
        self.diagnostic = diagnostic


def request_details(code, service="model", *, timeout=None, elapsed_ms=None, request_id=None):
    code = code if code in REASONS else "unexpected_error"
    label, message, suggestion = REASONS[code]
    name = "搜索服务" if service == "search" else "模型服务"
    result = {"category": "request", "code": code, "service": service, "label": name + label,
              "message": name + message.format(timeout=timeout if type(timeout) is int else "配置的"),
              "suggestion": suggestion}
    for field, value in (("timeout_seconds", timeout), ("elapsed_ms", elapsed_ms), ("request_id", request_id)):
        if type(value) is int and value >= 0:
            result[field] = value
    if service == "search" and code in {"read_timeout", "response_deadline"}:
        result["suggestion"] = "检查搜索服务状态和网络连接后重试此问题。"
    return result


HANDSHAKE_INTERRUPTS = frozenset({"tls_handshake_timeout", "tls_handshake_interrupted"})
_CONNECT_FRAMES = {"do_handshake", "_validate_conn", "_ssl_wrap_socket_and_match_hostname", "ssl_wrap_socket"}
_AFTER_CONNECT_FRAMES = {"getresponse", "begin", "_read_status", "read", "readinto", "read_chunked",
                         "iter_content", "iter_lines", "sendall", "_send_output", "_send_request", "endheaders"}


def transport_details(exc, service, *, timeout, elapsed_ms, request_id, connect_timeout=5, response_received=False):
    # urllib3 often wraps DNS errors/read timeouts in ConnectionError. Inspect
    # exception types and links only; str(exc) may contain keys, URLs or prompts.
    pending, names, seen, errnos, frames = [(exc, True)], set(), set(), set(), set()
    handshake = interrupted = timed_out = cert_error = other_ssl = False
    after_send = response_received
    while pending and len(seen) < 20:
        item, causal = pending.pop()
        if id(item) in seen or not isinstance(item, BaseException):
            continue
        seen.add(id(item)); names.add(type(item).__name__)
        after_send |= getattr(item, "response", None) is not None
        cert_error |= isinstance(item, ssl.SSLCertVerificationError) or hasattr(item, "verify_code")
        other_ssl |= isinstance(item, ssl.SSLError) and not isinstance(item, ssl.SSLEOFError)
        if causal:
            interrupted |= isinstance(item, (ssl.SSLEOFError, ConnectionResetError, ConnectionAbortedError, BrokenPipeError))
            timed_out |= isinstance(item, (TimeoutError, requests.Timeout)) or type(item).__name__ == "ReadTimeoutError"
        if type(getattr(item, "errno", None)) is int:
            errnos.add(item.errno)
        trace = item.__traceback__
        for _ in range(64):
            if trace is None:
                break
            # Function identities distinguish handshake vs response timeouts.
            # Never retain traceback text, locals, URLs or exception messages.
            name = trace.tb_frame.f_code.co_name
            frames.add(name)
            handshake |= causal and name in _CONNECT_FRAMES
            trace = trace.tb_next
        # Implicit context may belong to an earlier operation. It can veto a
        # reconnect, never provide the evidence that authorizes one.
        pending.append((item.__context__, False))
        pending.extend((arg, causal) for arg in (item.__cause__, getattr(item, "reason", None), *item.args)
                       if isinstance(arg, BaseException))
    proxy = "ProxyError" in names or "_connect_tls_proxy" in frames
    cert_error |= bool(names & {"CertificateError", "SSLCertVerificationError"}
                       or frames & {"assert_hostname", "_match_hostname"})
    # HTTPS pools validate TCP as well as TLS. Establishing the socket (or
    # resolving its address) alone does not prove a TLS handshake was reached.
    tcp = (isinstance(exc, requests.ConnectTimeout) or names & {
        "ConnectTimeoutError", "NewConnectionError", "NameResolutionError", "gaierror"
    } or frames & {"_new_conn", "create_connection", "getaddrinfo"})
    at_handshake = handshake and not (after_send or tcp or frames & _AFTER_CONNECT_FRAMES)
    before_send = at_handshake and not (pending or proxy or cert_error or other_ssl)
    code = ("proxy_error" if proxy else
            "tls_handshake_timeout" if before_send and timed_out else
            "tls_handshake_interrupted" if before_send and interrupted else
            "tls_error" if cert_error or names & {"SSLError", "SSLEOFError"} else
            "connect_timeout" if isinstance(exc, requests.ConnectTimeout) else
            "read_timeout" if isinstance(exc, requests.ReadTimeout) or "ReadTimeoutError" in names else
            "dns_error" if names & {"gaierror", "NameResolutionError"} else
            "network_unreachable" if errnos & {errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN} else
            "connection_refused" if "ConnectionRefusedError" in names or errno.ECONNREFUSED in errnos else
            "connection_interrupted" if isinstance(exc, requests.exceptions.ChunkedEncodingError) else
            "request_timeout" if isinstance(exc, requests.Timeout) else "connection_error")
    phase = ("tls_handshake" if at_handshake and (code in HANDSHAKE_INTERRUPTS or code == "tls_error") else
             "resolving" if code == "dns_error" else "connecting" if code in {"connect_timeout", "connection_refused", "network_unreachable"} else
             "receiving" if response_received else "waiting_response")
    details = request_details(code, service,
        timeout=connect_timeout if code in {"connect_timeout", "tls_handshake_timeout"} else timeout,
        elapsed_ms=elapsed_ms, request_id=request_id)
    details.update(transport_phase=phase, connect_timeout_seconds=connect_timeout)
    return details


SLICE_REASONS = {
    "coverage_mismatch": "原话未完整覆盖",
    "field_out_of_window": "字段超出本组范围",
    "span_out_of_range": "引用片号越界",
    "quote_mismatch": "引文与原话不符",
    "occurrence_out_of_range": "重复引文的位置无法确认",
    "continuation_stalled": "续页未推进",
    "continuation_limit": "续页达到上限",
    "excerpt_out_of_range": "摘录编号越界",
    "excerpt_offset_mismatch": "摘录位置不符",
    "excerpt_claim_mismatch": "行动和人员的引用不一致",
    "field_value_mismatch": "字段与所引原话不符",
    "audit_candidates_mismatch": "未逐项核对全部主张",
    "output_token_limit": "输出达到上限",
    "output_incomplete": "输出不完整",
    "invalid_json": "响应格式不完整",
    "invalid_output": "返回内容未通过校验",
}


def minutes_slice_details(exc):
    """Never copy an exception, a provider field name or a proposed quote into the archive."""
    phases = {"extract": "提取", "review": "复读", "audit": "逐项核对"}
    groups = ("主题与条件", "交付与期限", "人员分工", "原因与回应")
    phase = exc.phase if exc.phase in phases else "review"
    index = exc.group_ix
    group = groups[index] if type(index) is int and 0 <= index < len(groups) else ""
    code = exc.error_code if exc.error_code in SLICE_REASONS else "invalid_output"
    spans = [i for i in exc.spans if type(i) is int and i > 0]
    return {
        "stage": "summarizing", "code": "minutes_incomplete_slice", "phase": phase,
        "error_code": code, "correction_attempts": int(exc.corrections == 1),
        **({"first_span": min(spans), "last_span": max(spans)} if spans else {}),
        **({"group_ix": index} if group else {}),
        "message": f"纪要{phases[phase]}未完成。{group}{SLICE_REASONS[code]}。已保留完成的片段，本次未发布。",
    }


def describe_failure(exc, stage, service="model"):
    from live.output_validation import MEETING_EVIDENCE_CODES, failure_details
    from live.store import LiveError
    diagnostic = getattr(exc, "diagnostic", None)
    if isinstance(diagnostic, dict):
        return {**diagnostic, "stage": stage}
    contract_details = getattr(exc, "details", None)
    if isinstance(exc, ValueError) and isinstance(contract_details, dict) and contract_details.get("code"):
        return failure_details(exc, stage)
    if isinstance(exc, LiveError):
        err_code = contract_details.get("code") if isinstance(contract_details, dict) else None
        if err_code in {"overview_length", "overview_coverage", "source_ref_not_in_transcript",
                        "summary_quote_not_in_transcript"} | MEETING_EVIDENCE_CODES:
            return failure_details(exc, stage)
        if err_code == "source_revision_stale":
            return {
                "category": "request",
                "code": "context_invalid",
                "service": "local",
                "stage": stage,
                "label": "发言依据已更正",
                "message": "查证期间相关原话连续更新，已停止自动重查。",
                "suggestion": "确认最新转写稳定后，可手动重试此问题。",
            }
        local_code, label, message, suggestion = {
            403: ("permission_revoked", "本场授权已变更", "本机查证或模型授权在执行期间已变更。", "确认会议查证权限后，可手动重试此问题。"),
            404: ("local_record_missing", "本机依据记录缺失", "查证引用的本机发言或会议记录已不存在。", "刷新当前会议状态后核对原话并重试。"),
            409: ("context_invalid", "本机任务状态已变化", "任务在执行期间已被取消、暂停或更新。", "刷新当前问题状态后按需手动重试。"),
        }.get(exc.status, ("local_contract_rejected", "本机校验未通过", "返回内容未通过本机一致性校验。", "核对问题范围与原话后，可手动重试此问题。"))
        return {
            "category": "request",
            "code": local_code,
            "service": "local",
            "stage": stage,
            "label": label,
            "message": message,
            "suggestion": suggestion,
        }
    status = getattr(exc, "status", None)
    if type(status) is int and 100 <= status <= 599:
        labels = {401: "鉴权失败", 402: "余额或额度不足", 403: "访问被拒绝", 404: "接口或模型不存在", 429: "限流或额度不足"}
        details = {"category": "request", "code": "http_error", "service": service, "stage": stage,
                   "http_status": status, "label": ("搜索" if service == "search" else "模型") + labels.get(status, f"服务错误 HTTP {status}"),
                   "message": exc.public_message() if callable(getattr(exc, "public_message", None)) else f"服务返回 HTTP {status}，未接受本次请求。",
                   "suggestion": "在设置中检查服务配置后，重试此问题。"}
        if getattr(exc, "code", ""):
            details["provider_code"] = exc.code
        return details
    if isinstance(exc, ValueError):
        return failure_details(exc, stage)
    code = "unknown_outcome" if isinstance(exc, RequestOutcomeUnknown) else "budget_exhausted" if isinstance(exc, RuntimeError) and "limit reached" in str(exc) else "unexpected_error"
    return {**request_details(code, service), "stage": stage}


def historical_question_details(question, events, ledger):
    """Read-only enrichment, only when all matching historical facts agree.

    Old accounting had no question/request link. Never invent an association
    or display a request ID from a concurrent call. Mixed/absent evidence stays
    explicitly unknown. No historical state is rewritten and no call is sent.
    """
    failures = [e for e in events if e["type"] == "research.failed" and e["payload"].get("question_id") == question["id"]]
    if not failures:
        return None
    failed = failures[-1]
    if abs(failed["received_at"] - question.get("updated_at", 0)) > 1:
        return None
    previous = [e for e in events if e["seq"] < failed["seq"] and e["payload"].get("question_id") == question["id"]]
    phase = next((e for e in reversed(previous) if e["type"] in {"research.synthesizing", "research.searching", "research.started"}), None)
    if not phase or phase["type"] != "research.synthesizing":
        return None
    start, end = phase["received_at"], failed["received_at"]
    # A reservation immediately follows the stage transition in the old
    # synchronous call path. A wider window would include unrelated calls.
    candidates = [r for r in ledger if start - .02 <= r["created"] <= start + .1]
    if not candidates:
        return None
    if question["state"] == "outcome_unknown" and 44 <= end - start <= 49 and all(r["usage"].get("error_kind") == "ReadTimeout" for r in candidates):
        return {**request_details("read_timeout", timeout=45, elapsed_ms=round((end - start) * 1000)),
                "stage": "synthesizing", "provenance": "historical_ledger"}
    details = question.get("error_details") or {}
    if (question["state"] == "failed" and any(i.get("code") == "output_incomplete" for i in details.get("issues", []))
            and all(r["usage"].get("completion_tokens") == 2048 for r in candidates)):
        return {**details, "response": {"completion_tokens": 2048}, "provenance": "historical_ledger"}
    return None


def read_historical_ledger(path, *, min_created=None, max_created=None, windows=None):
    if not path.is_file():
        return []
    try:
        with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.2) as db:
            result = []
            if windows is not None:
                seen_ids = set()
                for lo, hi in windows:
                    for rid, created, raw_usage in db.execute(
                        "SELECT id,created,usage FROM requests WHERE created>=? AND created<=? ORDER BY id DESC LIMIT 50",
                        (lo, hi),
                    ):
                        if rid in seen_ids:
                            continue
                        seen_ids.add(rid)
                        usage = json.loads(raw_usage) if raw_usage else {}
                        if type(created) in {int, float} and isinstance(usage, dict):
                            result.append({"created": created, "usage": usage})
                return result
            if min_created is not None and max_created is not None:
                rows = db.execute(
                    "SELECT created,usage FROM requests WHERE created>=? AND created<=? ORDER BY id DESC LIMIT 10000",
                    (min_created, max_created),
                )
            else:
                rows = db.execute("SELECT created,usage FROM requests ORDER BY id DESC LIMIT 10000")
            for row in rows:
                usage = json.loads(row[1]) if row[1] else {}
                if type(row[0]) in {int, float} and isinstance(usage, dict):
                    result.append({"created": row[0], "usage": usage})
            return result
    except (sqlite3.Error, ValueError, OSError):
        return []
