"""Recover actionable solve failure details from the original structured events."""

from __future__ import annotations

from typing import Any, Iterable

from app.models.log import FailureDetail, LogEntry


def _failure(value: Any) -> FailureDetail | None:
    if not isinstance(value, dict):
        return None
    if not value.get("category") or not value.get("message"):
        return None
    return FailureDetail.model_validate(value)


def _duration(value: Any) -> str:
    try:
        return f"{float(value):.0f} ms"
    except (TypeError, ValueError):
        return "耗时未知"


def failure_from_logs(logs: Iterable[LogEntry]) -> tuple[FailureDetail | None, str | None]:
    entries = list(logs)
    for entry in reversed(entries):
        if entry.event == "native_failure_detail":
            failure = _failure(entry.attributes.get("failure"))
            if failure:
                return failure, failure.message
        if entry.event == "response_payload":
            payload = entry.attributes.get("payload")
            if isinstance(payload, dict):
                body = payload.get("body")
                if isinstance(body, dict):
                    failure = _failure(body.get("failure"))
                    if failure:
                        return failure, failure.message
        if entry.event == "native_solve_stage_failed":
            failure = _failure(entry.attributes.get("failure"))
            if failure:
                return failure, failure.message

    stage = "direct_solve"
    step = "direct_solve"
    reason = "execution_failed"
    detail = ""
    resources: list[dict[str, Any]] = []
    challenge: dict[str, Any] | None = None
    category = "native"
    javascript = None
    for entry in entries:
        attrs = entry.attributes
        if entry.event == "native_solve_stage_failed":
            stage = str(attrs.get("stage") or stage)
            step = stage if step == "direct_solve" else step
            reason = str(attrs.get("reason") or reason)
        elif entry.event in {"native_direct_step_failed", "native_prelude_step_failed"}:
            step = str(attrs.get("step") or step)
            detail = str(attrs.get("detail") or detail)
            if attrs.get("category"):
                category = str(attrs["category"])
            if isinstance(attrs.get("javascript"), dict):
                javascript = attrs["javascript"]
        elif entry.event == "native_resource_failed":
            resources.append({
                key: attrs[key]
                for key in ("method", "document", "destination", "reason", "status",
                            "duration_ms", "header_timed_out", "transport_retries")
                if key in attrs
            })
        elif entry.event == "hcaptcha_trace" and resources:
            timing = attrs.get("timing")
            if not isinstance(timing, dict) and isinstance(attrs.get("payload"), dict):
                timing = attrs["payload"].get("timing")
            http_items = timing.get("http") if isinstance(timing, dict) else []
            if isinstance(http_items, list):
                for item in reversed(http_items):
                    if not isinstance(item, dict) or item.get("ok") is not False:
                        continue
                    resource = resources[-1]
                    if item.get("method") == resource.get("method") and item.get("status") == resource.get("status"):
                        host, path = str(item.get("host") or ""), str(item.get("path") or "")
                        resource.setdefault("url", host + path)
                        break
        elif entry.event == "native_challenge_received":
            challenge = {"job_mode": attrs.get("job_mode"), "tasks": attrs.get("tasks", 0)}
        elif entry.event == "native_challenge_stopped":
            challenge = challenge or {}
            challenge["reason"] = str(attrs.get("reason") or "challenge_unanswered")
            if attrs.get("job_mode") is not None:
                challenge["job_mode"] = attrs["job_mode"]
        elif entry.event == "token_refunded" and not detail:
            detail = str(attrs.get("error") or "")

    if challenge or reason == "challenge_unanswered":
        category = "image_challenge"
    if category == "native" and stage in {"region", "transport"}:
        category = "proxy_transport"
    resource = resources[-1] if resources else None
    if category == "native" and resource:
        resource_reason = resource.get("reason")
        if resource_reason in {"deadline", "body_idle"} or resource.get("header_timed_out"):
            category = "proxy_timeout"
        elif resource_reason == "body_read":
            category = "proxy_body_read"
        elif resource_reason == "transport":
            category = "proxy_transport"
    if category in {"proxy_timeout", "proxy_transport", "proxy_body_read"} and resource:
        reason = str(resource.get("reason") or reason)
        detail = detail or reason
    if challenge and challenge.get("reason"):
        reason = str(challenge["reason"])
    if not challenge and not resources and reason == "execution_failed" and detail in {"", "execution failed"}:
        return None, None
    if category != "native" and detail == "execution failed":
        detail = reason

    if category == "image_challenge":
        challenge = challenge or {"reason": reason}
        challenge.setdefault("reason", reason)
        text = f"图片挑战未完成：{challenge['reason']}"
        if challenge.get("job_mode") or challenge.get("tasks") is not None:
            text += f"（{challenge.get('job_mode') or '任务类型未知'}，{challenge.get('tasks', 0)} 个任务）"
    elif category == "proxy_timeout":
        text = "代理或上游网络超时：" + _resource_text(step, resource, detail or reason)
    elif category == "proxy_transport":
        text = "代理或上游网络传输失败：" + _resource_text(step, resource, detail or reason)
    elif category == "proxy_body_read":
        text = "代理或上游响应体读取失败：" + _resource_text(step, resource, detail or reason)
    elif category == "javascript":
        text = f"JS/沙箱执行失败：{step}；{detail or reason}"
    else:
        text = detail or f"native 执行失败：{stage}/{step}；{reason}"
    failure = FailureDetail(
        category=category, stage=stage, step=step, reason=reason,
        message=text, detail=detail or reason, javascript=javascript,
        resource=resource, resource_failures=resources, challenge=challenge,
    )
    return failure, text


def _resource_text(step: str, resource: dict[str, Any] | None, detail: str) -> str:
    if not resource:
        return f"{step}；{detail}"
    return (
        f"{step}；{resource.get('document', '--')}/{resource.get('destination', '--')} "
        f"{resource.get('method', '--')}，{resource.get('reason', 'unknown')}，"
        f"{_duration(resource.get('duration_ms'))}"
    )
