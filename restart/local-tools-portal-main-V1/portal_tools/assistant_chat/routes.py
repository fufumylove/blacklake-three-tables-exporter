"""Progressive streaming chat on the existing authenticated assistant endpoint."""

from __future__ import annotations

import fcntl
import hmac
import json
import os
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from flask import Response, flash, jsonify, redirect, request, stream_with_context

from .service import ChatError, ChatService, MODES, validated_message

MAX_REQUEST_BYTES = 96 * 1024


def atomic_save(path: Path, state: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".chat-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(state, output, ensure_ascii=False)
            output.flush()
            os.fsync(output.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


@dataclass(frozen=True)
class ChatDeps:
    state_path: Callable[[], Path]
    load_state: Callable[[], dict[str, object]]
    csrf_token: Callable[[], str]
    service: Callable[[], ChatService]
    catalog: Callable[[], list[dict[str, object]]]
    now: Callable[[], datetime]
    redirect_url: Callable[[], str]
    record: Callable[..., Any] | None = None


def _lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix(".lock").open("a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        lock.close()
        raise ChatError("当前对话还有一条问题正在回答，请等它完成后继续。") from exc
    return lock


def _model_context_start(state, history):
    start = state.get("model_context_start", 0)
    if isinstance(start, bool) or not isinstance(start, int) or not 0 <= start <= len(history):
        return len(history)
    return start


def _append_state_messages(state, messages):
    history = list(state.get("messages") or [])
    start = _model_context_start(state, history)
    combined = history + list(messages)
    removed = max(0, len(combined) - 12)
    result = {**state, "messages": combined[removed:]}
    start = max(0, start - removed)
    if start:
        result["model_context_start"] = start
    else:
        result.pop("model_context_start", None)
    return result


def append_messages(path: Path, load_state, messages):
    """Serialize file guidance with streamed answers and reset operations."""
    with _lock(path):
        state = load_state()
        atomic_save(path, _append_state_messages(state, messages))


def _csrf(deps: ChatDeps) -> None:
    expected = deps.csrf_token()
    if not expected or not hmac.compare_digest(expected, str(request.form.get("csrf_token") or "")):
        raise ChatError("页面已过期，请刷新后再提问。")


def _sse(event: dict[str, object]) -> str:
    return "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"


def run_chat(deps: ChatDeps):
    streaming = "text/event-stream" in request.headers.get("Accept", "")
    lock = None
    try:
        request.max_content_length = MAX_REQUEST_BYTES
        if request.content_length and request.content_length > MAX_REQUEST_BYTES:
            raise ChatError("提交内容过大，请分段提问。")
        _csrf(deps)
        question = validated_message(request.form.get("message"))
        mode = str(request.form.get("mode") or "auto")
        if mode not in MODES:
            raise ChatError("请选择自动、快速或深入回答。")
        path = deps.state_path()
        lock = _lock(path)
        state = deps.load_state()
        history = list(state.get("messages") or [])
        context_start = _model_context_start(state, history)
        previous_draft = str(state.get("draft") or "").strip()
        if previous_draft and previous_draft != question:
            # An unfinished new topic cannot silently fall back to an older
            # successful topic. Retrying that exact draft keeps its context.
            context_start = len(history)
        model_history = history[context_start:]
        # Persist before any provider work. An interrupted iterator (including
        # GeneratorExit) must leave a recoverable question without saving a
        # partial answer or writing an old snapshot during response cleanup.
        state = {**state, "draft": question}
        if context_start:
            state["model_context_start"] = context_start
        else:
            state.pop("model_context_start", None)
        try:
            atomic_save(path, state)
        except Exception as exc:
            raise ChatError("暂时无法保存问题，本次尚未开始回答。请保留输入后重试。") from exc
        service, catalog, now = deps.service(), deps.catalog(), deps.now()
        target = deps.redirect_url()
    except ChatError as exc:
        if lock:
            lock.close()
        if streaming:
            return jsonify(error=str(exc)), 400
        flash(str(exc))
        return redirect(deps.redirect_url())
    except Exception:
        if lock:
            lock.close()
        if streaming:
            return jsonify(error="问答服务暂时不可用，请稍后重试。"), 503
        flash("问答服务暂时不可用，请稍后重试。")
        return redirect(deps.redirect_url())

    def events() -> Iterator[dict[str, object]]:
        source = None
        try:
            source = iter(service.stream(question, history=model_history, mode=mode, now=now, catalog=catalog))
            for event in source:
                if event["event"] == "complete":
                    completed_state = _append_state_messages(state, [
                        {"role": "user", "content": question},
                        {"role": "assistant", "content": event["answer"], "suggestions": [],
                         "model": event["model"], "mode": mode,
                         "total_duration_ms": event["total_duration_ms"]},
                    ])
                    completed_state["previous_response_id"] = ""
                    completed_state.pop("draft", None)
                    atomic_save(path, completed_state)
                    if deps.record:
                        try:
                            deps.record(question=question, result=event)
                        except Exception:
                            pass  # A logging outage must not discard a delivered answer.
                    yield {**event, "event": "done", "redirect_url": target}
                    return
                else:
                    yield event
        except ChatError as exc:
            yield {"event": "error", "message": str(exc)}
        except Exception:
            yield {"event": "error", "message": "本次回答未能完成或保存。问题已保留，请稍后重试。"}
        finally:
            close = getattr(source, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
            lock.close()

    if streaming:
        iterator = events()
        def encoded_events():
            try:
                for event in iterator:
                    yield _sse(event)
            finally:
                iterator.close()

        response = Response(stream_with_context(encoded_events()),
                            mimetype="text/event-stream")
        response.headers.update({"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
        # Also release the lock if the server closes before iterating the body.
        response.call_on_close(iterator.close)
        response.call_on_close(lock.close)
        return response
    for event in events():
        if event["event"] == "error":
            flash(str(event["message"]))
    return redirect(target, code=303)


def reset_chat(deps: ChatDeps):
    try:
        _csrf(deps)
        path = deps.state_path()
        with _lock(path):
            atomic_save(path, {"messages": [], "previous_response_id": ""})
        flash("当前对话已经清空。")
    except ChatError as exc:
        flash(str(exc))
    return redirect(deps.redirect_url())
