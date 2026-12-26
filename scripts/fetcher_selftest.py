#!/usr/bin/env python3
"""抓取器离线回归：HTTP 200 的空分类也必须走换 UA 重试。"""
from __future__ import annotations

import json
import unittest
from unittest import mock

from hntariff import fetcher


EMPTY = {"ok": True, "data": {"beans": []}}
VALID = {
    "ok": True,
    "data": {"beans": [{"nonModuleList": [{
        "name": "离线测试资费",
        "type1": "1",
        "type2": "1",
        "fees": "1",
        "feesUnit": "元/月",
    }]}]},
}


class FakeResponse:
    def __init__(self, payload):
        self.body = json.dumps({"body": fetcher.encrypt_params(payload)}).encode()

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeOpener:
    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.user_agents = []

    def open(self, request, timeout):
        self.user_agents.append(request.get_header("User-agent"))
        if not self.payloads:
            raise AssertionError("测试桩没有更多响应")
        return FakeResponse(self.payloads.pop(0))


class FetcherEmptyCellTest(unittest.TestCase):
    def setUp(self):
        self.old_ua_idx = fetcher._ua_idx
        fetcher._ua_idx = 0

    def tearDown(self):
        fetcher._ua_idx = self.old_ua_idx

    def fetch(self, payloads):
        opener = FakeOpener(payloads)
        with mock.patch.object(fetcher, "_build_opener", return_value=opener), \
                mock.patch.object(fetcher.time, "sleep", return_value=None), \
                mock.patch.object(fetcher.config, "HTTP_RETRIES", 4):
            result = fetcher._fetch_cell("1", "1", fetcher._pick_ua(), [])
        return result, opener

    def test_valid_cell_uses_one_request(self):
        result, opener = self.fetch([VALID])
        self.assertEqual(1, len(result))
        self.assertEqual("离线测试资费", result[0]["name"])
        self.assertEqual(1, len(opener.user_agents))

    def test_empty_cell_retries_with_different_ua(self):
        result, opener = self.fetch([EMPTY, VALID])
        self.assertEqual(1, len(result))
        self.assertEqual(2, len(opener.user_agents))
        self.assertNotEqual(opener.user_agents[0], opener.user_agents[1])

    def test_persistent_empty_cell_fails_after_four_distinct_uas(self):
        opener = FakeOpener([EMPTY, EMPTY, EMPTY, EMPTY])
        with mock.patch.object(fetcher, "_build_opener", return_value=opener), \
                mock.patch.object(fetcher.time, "sleep", return_value=None), \
                mock.patch.object(fetcher.config, "HTTP_RETRIES", 4), \
                self.assertRaisesRegex(fetcher.FetchError, "分类数据为空"):
            fetcher._fetch_cell("1", "1", fetcher._pick_ua(), [])
        self.assertEqual(4, len(opener.user_agents))
        self.assertEqual(4, len(set(opener.user_agents)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
