from __future__ import annotations

import json
import time
import unittest
from types import SimpleNamespace

from portal_tools.changxiang_ai_query.service import (
    ChangxiangAIQueryError,
    DeepSeekIntentParser,
    _stream_response_text,
)


class ModelStream:
    def __init__(self, events, *, tail_error=False):
        self.events = events
        self.tail_error = tail_error
        self.closed = False
        self.tail_read = False

    def __iter__(self):
        yield from self.events
        self.tail_read = True
        if self.tail_error:
            raise ConnectionError("connection lost")

    def close(self):
        self.closed = True


def frame(content=None, reason=None):
    return {"choices": [{"delta": {"content": content}, "finish_reason": reason}]}


class ChangxiangModelCompletionTests(unittest.TestCase):
    def read(self, response):
        return _stream_response_text(response, started_at=time.monotonic())

    def test_normal_stop_is_terminal_even_when_connection_tail_fails(self):
        stream = ModelStream([frame('{"action":', None), frame('"answer"}', "stop")], tail_error=True)
        content, latency = self.read(stream)
        self.assertEqual(content, '{"action":"answer"}')
        self.assertGreaterEqual(latency, 1)
        self.assertFalse(stream.tail_read)
        self.assertTrue(stream.closed)

    def test_normal_object_chunks_and_usage_only_frames(self):
        stream = ModelStream([
            {"choices": [], "usage": {}},
            SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="{}"), finish_reason=None)]),
            SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=None), finish_reason="stop")]),
        ])
        self.assertEqual(self.read(stream)[0], "{}")
        self.assertTrue(stream.closed)

    def test_valid_json_with_abnormal_or_missing_finish_is_rejected(self):
        for reason in ("length", "content_filter", "tool_calls", "function_call", "unknown", None):
            with self.subTest(reason=reason):
                stream = ModelStream([frame('{"action":"answer"}', reason)])
                with self.assertRaises(ChangxiangAIQueryError) as caught:
                    self.read(stream)
                self.assertEqual(caught.exception.code, "ai_request_failed")
                self.assertTrue(stream.closed)

    def test_connection_loss_cannot_accept_already_complete_json(self):
        stream = ModelStream([frame("{}")], tail_error=True)
        with self.assertRaises(ChangxiangAIQueryError) as caught:
            self.read(stream)
        self.assertEqual(caught.exception.code, "ai_request_failed")
        self.assertTrue(stream.closed)

    def test_content_size_is_checked_on_final_chunk(self):
        stream = ModelStream([frame("x" * 100_001, "stop")])
        with self.assertRaises(ChangxiangAIQueryError) as caught:
            self.read(stream)
        self.assertEqual(caught.exception.code, "ai_invalid_json")
        self.assertTrue(stream.closed)

    def test_nonstream_response_also_requires_stop(self):
        for reason in ("stop", "length", None):
            for mapping in (False, True):
                with self.subTest(reason=reason, mapping=mapping):
                    response = ({"choices": [{"message": {"content": "{}"}, "finish_reason": reason}]}
                                if mapping else SimpleNamespace(choices=[SimpleNamespace(
                                    message=SimpleNamespace(content="{}"), finish_reason=reason)]))
                    if reason == "stop":
                        self.assertEqual(self.read(response)[0], "{}")
                    else:
                        with self.assertRaises(ChangxiangAIQueryError):
                            self.read(response)

    def test_empty_normally_completed_response_remains_empty(self):
        self.assertEqual(self.read(ModelStream([frame(None, "stop")]))[0], "")

    def test_nonstream_response_keeps_timeout_and_size_boundaries(self):
        for content, started, expected in (("{}", time.monotonic() - 61, "query_timeout"),
                                           ("x" * 100_001, time.monotonic(), "ai_invalid_json")):
            with self.subTest(expected=expected):
                response = SimpleNamespace(choices=[SimpleNamespace(
                    message=SimpleNamespace(content=content), finish_reason="stop")])
                with self.assertRaises(ChangxiangAIQueryError) as caught:
                    _stream_response_text(response, started_at=started)
                self.assertEqual(caught.exception.code, expected)

    def test_partial_intent_is_not_parsed_or_retried_as_success(self):
        payload = json.dumps({"intent": "stock_lookup", "keycode": "K1", "order_no": "",
                              "customer": "", "supplier": "", "days": 0, "include_today": True})
        for reason in ("stop", "length", None):
            with self.subTest(reason=reason):
                calls = []
                stream = ModelStream([frame(payload, reason)])

                def create(**kwargs):
                    calls.append(kwargs)
                    return stream

                parser = DeepSeekIntentParser(api_key="fake", base_url="", model="fake",
                    client_factory=lambda **_: SimpleNamespace(chat=SimpleNamespace(
                        completions=SimpleNamespace(create=create))))
                if reason == "stop":
                    self.assertEqual(parser.parse("产品 K1 库存是多少").intent, "stock_lookup")
                else:
                    with self.assertRaises(ChangxiangAIQueryError) as caught:
                        parser.parse("产品 K1 库存是多少")
                    self.assertEqual(caught.exception.code, "ai_request_failed")
                self.assertEqual(len(calls), 1)
                self.assertTrue(stream.closed)


if __name__ == "__main__":
    unittest.main()
