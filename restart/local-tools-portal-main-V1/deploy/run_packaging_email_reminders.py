from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _load_digest_module():
    from portal_tools.packaging_approval import email_digests

    return email_digests


def _load_event_outbox_module():
    from portal_tools.packaging_approval import email_event_outbox

    return email_event_outbox


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Send closed packaging-design hourly email digests.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="validate readiness without creating state, claiming work or contacting SMTP",
    )
    arguments = parser.parse_args(argv)
    email_digests = _load_digest_module()
    email_event_outbox = _load_event_outbox_module()
    if arguments.check:
        outbox_result = email_event_outbox.check_packaging_email_event_outbox_readiness()
        digest_result = email_digests.check_packaging_email_digest_readiness()
    else:
        # A pending business intent is first materialized into the independent
        # digest ledger; only the existing digest worker is allowed to send
        # SMTP.  Keep running the digest worker even if replay reports an
        # error so already-queued closed hours do not stall behind it.
        outbox_result = email_event_outbox.replay_packaging_email_event_outbox()
        digest_result = email_digests.run_packaging_email_digests()
    payload = {
        **outbox_result.as_payload(),
        **digest_result.as_payload(),
    }
    payload["email_digest_check_only"] = bool(arguments.check)
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    return (
        1
        if int(payload["email_event_outbox_failed"]) > 0
        or int(payload["email_digest_failed"]) > 0
        or int(payload["email_digest_uncertain"]) > 0
        or int(payload["email_digest_recovered_unknown"]) > 0
        or int(payload["email_digest_exhausted_failures"]) > 0
        or int(payload["email_digest_unresolved_unknown"]) > 0
        else 0
    )


if __name__ == "__main__":
    raise SystemExit(main())
