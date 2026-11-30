"""User-visible tool outcomes shared by file tools and script runners."""
from __future__ import annotations

import json
import re

from flask import g, jsonify, make_response, message_flashed, render_template, request, session

def safe_error_text(value: object) -> str:
    """Keep useful failure details while removing credentials from the page."""
    text = str(value or "")[:4000]
    text = re.sub(r"(?i)\b(bearer\s+)[^\s,;]+", r"\1[redacted]", text)
    return re.sub(r"(?i)((?:api[_-]?key|password|passwd|token|secret|authorization)\s*[:=]\s*)[^\s,;]+", r"\1[redacted]", text)


def feedback_download_catalog_key(event, user):
    """Only a user's own inline result may use this companion download path."""
    if not event or not user or event.get("user_id") != user.get("id"):
        return ""
    try:
        metadata = json.loads(event.get("metadata_json") or "{}")
    except (ValueError, TypeError):
        return ""
    if not isinstance(metadata, dict) or metadata.get("inline_feedback") is not True:
        return ""
    return str(event.get("tool_key") or "")


def feedback_response(title, messages, *, status=400, download_url="", download_name=""):
    messages = [safe_error_text(message) for message in messages if str(message).strip()]
    payload = dict(title=title, messages=messages, download_url=download_url, download_name=download_name)
    if request.headers.get("X-Requested-With") == "download-progress":
        response = make_response(jsonify(ok=status < 400, error="\n".join(messages) if status >= 400 else "", **payload), status)
    else:
        response = make_response(render_template("tool_feedback.html", **payload), status)
    response.headers["Cache-Control"] = "no-store, private"
    return response


def register_tool_feedback(app):
    def capture_flash(sender, message, category, **extra):
        # Capture only this request, never a previous tab's pending messages.
        if request.headers.get("X-Requested-With") == "download-progress":
            g.tool_feedback_flashes = [*getattr(g, "tool_feedback_flashes", []), (category, message)]

    message_flashed.connect(capture_flash, app, weak=False)

    @app.after_request
    def expose_download_failure(response):
        messages = getattr(g, "tool_feedback_flashes", [])
        if not messages or response.status_code not in {301, 302, 303, 307, 308}:
            return response
        pending = list(session.get("_flashes", []))
        for message in reversed(messages):
            for index in range(len(pending) - 1, -1, -1):
                if tuple(pending[index]) == message:
                    pending.pop(index)
                    break
        if pending:
            session["_flashes"] = pending
        else:
            session.pop("_flashes", None)
        return feedback_response("处理未完成", [message for _, message in messages])
