from __future__ import annotations

import json
import sys
import time
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

def _load_portal_context():
    import app as portal_app
    from portal_tools.packaging_approval import notifications as packaging_notifications

    return portal_app.app, packaging_notifications


def main() -> int:
    portal_app, packaging_notifications = _load_portal_context()
    with portal_app.test_request_context(
        "/",
        base_url=packaging_notifications._packaging_approval_reminder_base_url(),
    ):
        now = time.time()
        config = packaging_notifications._dingtalk_bot_config("primary")
        pending_items = packaging_notifications._packaging_approval_pending_reviewer_reminder_items(now)
        reminder_state = packaging_notifications._packaging_approval_read_reminder_state()
        state_items = reminder_state.get("items")
        if not isinstance(state_items, dict):
            state_items = {}
        due_items = [
            item
            for item in pending_items
            if packaging_notifications._packaging_approval_reminder_item_due(item, state_items, now=now)
        ]
        counts = packaging_notifications._packaging_approval_send_due_reviewer_reminders()
    print(
        json.dumps(
            {
                "bot_enabled": bool(config.enabled),
                "bot_ready": bool(config.ready),
                "due_before_send": len(due_items),
                "pending": len(pending_items),
                **counts,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 1 if int(counts.get("failed") or 0) > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
