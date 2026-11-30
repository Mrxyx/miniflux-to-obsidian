import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import digest_miniflux
import sync_miniflux
from lib import ai, digest, markdown
from lib.miniflux import MinifluxClient


class FakeStatusError(Exception):
    def __init__(self, message, status_code):
        super().__init__(message)
        self.status_code = status_code


def _make_message(blocks, stop_reason="end_turn"):
    return SimpleNamespace(content=blocks, stop_reason=stop_reason)


def _text_block(text):
    return SimpleNamespace(type="text", text=text)


def _thinking_block(thinking):
    return SimpleNamespace(type="thinking", thinking=thinking)


class TestAIJsonAndTextExtraction(unittest.TestCase):
    def test_extract_message_text_handles_thinking_and_text_blocks(self):
        msg = _make_message([
            _thinking_block("internal chain of thought"),
            _text_block('{"category": "其他 → 推广/通知"}'),
        ])
        self.assertEqual(ai.extract_message_text(msg), '{"category": "其他 → 推广/通知"}')

    def test_extract_message_text_handles_dict_blocks(self):
        msg = _make_message([
            {"type": "thinking", "thinking": "hmm"},
            {"type": "text", "text": '{"ok": true}'},
        ])
        self.assertEqual(ai.extract_message_text(msg), '{"ok": true}')

    def test_parse_ai_json_standard_and_fenced(self):
        raw = '```json\n{"category": "AI/LLM → Agent", "read_time_min": 5}\n```'
        parsed = ai.parse_ai_json(raw)
        self.assertEqual(parsed["category"], "AI/LLM → Agent")
        self.assertEqual(parsed["read_time_min"], 5)

    def test_parse_ai_json_ignores_trailing_text_with_braces(self):
        raw = '以下是结果：\n{"category": "其他", "core_point": "测试"}\n补充说明：{仅供参考}'
        parsed = ai.parse_ai_json(raw)
        self.assertEqual(parsed, {"category": "其他", "core_point": "测试"})

    def test_parse_ai_json_fixes_unescaped_quotes_with_comma(self):
        raw = """{
    "category": "其他 → 推广/通知",
    "core_point": "ByteByteGo 开启 "AI Evals", "Become an AI Engineer" 两门直播课 Cyber Monday 7 折促销",
    "key_points": ["支持 "A", "B" 两门课程", "12 月 4 日截止"],
    "analysis_scope": "课程促销",
    "impact": "无",
    "read_time_min": 1,
    "read_advice": "跳过"
}"""
        parsed = ai.parse_ai_json(raw)
        self.assertIsInstance(parsed, dict)
        self.assertIn("AI Evals", parsed["core_point"])
        self.assertIn("Become an AI Engineer", parsed["core_point"])
        self.assertEqual(len(parsed["key_points"]), 2)

    def test_parse_ai_json_fixes_unescaped_quotes_with_colon(self):
        raw = """{
    "category": "其他 → 推广/通知",
    "core_point": "活动："Cyber Monday": 直播课程立减 30%",
    "key_points": ["要点1"],
    "read_advice": "跳过"
}"""
        parsed = ai.parse_ai_json(raw)
        self.assertIsInstance(parsed, dict)
        self.assertIn("Cyber Monday", parsed["core_point"])

    def test_parse_ai_json_rejects_non_dict_json(self):
        self.assertIsNone(ai.parse_ai_json('["a", "b"]'))
        self.assertIsNone(ai.parse_ai_json('"plain string"'))
        self.assertIsNone(ai.parse_ai_json('12345'))

    def test_parse_ai_json_allows_raw_newline_in_value(self):
        raw = '{"core_point": "第一行\n第二行", "read_advice": "扫读"}'
        parsed = ai.parse_ai_json(raw)
        self.assertIsInstance(parsed, dict)
        self.assertIn("第一行", parsed["core_point"])


class TestAIRunner(unittest.TestCase):
    def test_client_reuse_fallback_and_model_greyout(self):
        fake_client = MagicMock()
        calls = []

        def fake_create(model, max_tokens, messages):
            calls.append(model)
            if model == "claude-opus-4-8":
                raise FakeStatusError("No healthy provider found", 500)
            return _make_message([_text_block('{"ok": true}')])

        fake_client.messages.create.side_effect = fake_create

        cfg = {
            "api_key": "sk-real",
            "model": "claude-opus-4-8",
            "fallback_models": ["claude-sonnet-4-5"],
        }
        with patch("lib.ai.create_client", return_value=fake_client) as mock_create:
            with ai.AIRunner(cfg, model_fail_threshold=2, run_fail_threshold=3) as runner:
                for _ in range(4):
                    text, _, used = runner.call_text("hello")
                    self.assertEqual(text, '{"ok": true}')
                    self.assertEqual(used, "claude-sonnet-4-5")

            # 客户端只创建一次并在退出时关闭
            mock_create.assert_called_once()
            fake_client.close.assert_called_once()

        # 前 2 次尝试 opus 后将其本轮置灰，后 2 次直接跳过 opus 走 sonnet
        self.assertEqual(
            calls,
            [
                "claude-opus-4-8", "claude-sonnet-4-5",
                "claude-opus-4-8", "claude-sonnet-4-5",
                "claude-sonnet-4-5",
                "claude-sonnet-4-5",
            ],
        )

    def test_model_404_immediately_greys_out_primary(self):
        fake_client = MagicMock()
        calls = []

        def fake_create(model, max_tokens, messages):
            calls.append(model)
            if model == "bad-model":
                raise FakeStatusError("model not found", 404)
            return _make_message([_text_block('{"ok": true}')])

        fake_client.messages.create.side_effect = fake_create
        cfg = {"api_key": "sk-real", "model": "bad-model", "fallback_models": ["good-model"]}

        with patch("lib.ai.create_client", return_value=fake_client):
            with ai.AIRunner(cfg, model_fail_threshold=3) as runner:
                runner.call_text("a")
                runner.call_text("b")

        self.assertEqual(calls, ["bad-model", "good-model", "good-model"])

    def test_auth_error_trips_immediately_without_fallback(self):
        fake_client = MagicMock()
        calls = []

        def fake_create(model, max_tokens, messages):
            calls.append(model)
            raise FakeStatusError("invalid api key", 401)

        fake_client.messages.create.side_effect = fake_create
        cfg = {"api_key": "sk-bad", "model": "m1", "fallback_models": ["m2"]}

        with patch("lib.ai.create_client", return_value=fake_client):
            with ai.AIRunner(cfg) as runner:
                with self.assertRaises(ai.AIAuthError):
                    runner.call_text("a")
                self.assertTrue(runner.is_tripped)

        self.assertEqual(calls, ["m1"])

    def test_should_stop_interrupts_without_tripping_breaker(self):
        fake_client = MagicMock()
        cfg = {"api_key": "sk-real", "model": "m1"}
        with patch("lib.ai.create_client", return_value=fake_client):
            with ai.AIRunner(cfg, should_stop=lambda: True) as runner:
                with self.assertRaises(ai.AIInterruptedError):
                    runner.call_text("a")
                self.assertFalse(runner.is_tripped)
        fake_client.messages.create.assert_not_called()

    def test_create_client_preserves_zero_max_retries(self):
        fake_anthropic = MagicMock()
        with patch.dict("sys.modules", {"anthropic": fake_anthropic}):
            ai.create_client({"api_key": "sk-1", "timeout": 30, "max_retries": 0})
            fake_anthropic.Anthropic.assert_called_once_with(
                api_key="sk-1", timeout=30, max_retries=0
            )


class TestDigestModule(unittest.TestCase):
    def test_markers_and_backward_compatibility(self):
        skip_html = digest.build_skip_html()
        self.assertEqual(skip_html, '<sup id="ai-digest-skip"></sup>')
        self.assertTrue(digest.has_digest(skip_html + "<p>body</p>"))
        self.assertTrue(digest.has_skip_digest(skip_html + "<p>body</p>"))
        self.assertFalse(digest.has_done_digest(skip_html + "<p>body</p>"))
        self.assertEqual(digest.strip_skip_marker(skip_html + "<p>body</p>"), "<p>body</p>")

        # 新版导读 HTML 使用 Miniflux 白名单安全标签
        done_html = digest.build_digest_html({
            "category": "AI/LLM → Agent",
            "core_point": "核心观点",
            "key_points": ["要点1", "要点2"],
            "analysis_scope": "Agent",
            "impact": "提升效率",
            "read_time_min": 5,
            "read_advice": "精读",
        })
        self.assertIn("<blockquote>", done_html)
        self.assertIn('<sup id="ai-digest-done"></sup>', done_html)
        self.assertNotIn("<div", done_html)
        self.assertNotIn("style=", done_html)
        self.assertTrue(digest.has_done_digest(done_html))

        # 兼容旧版导读和跳过标记
        self.assertTrue(digest.has_done_digest('<b>📌 AI 导读</b><br/>'))
        self.assertTrue(digest.has_done_digest('<div data-ai-digest="done">x</div>'))
        self.assertTrue(digest.has_skip_digest('<span data-ai-digest="skip"></span>'))

    def test_build_digest_html_handles_malformed_field_types(self):
        self.assertEqual(digest.build_digest_html(["not", "a", "dict"]), "")
        html_out = digest.build_digest_html({
            "category": None,
            "core_point": None,
            "key_points": "单条字符串要点",
            "analysis_scope": None,
            "impact": None,
            "read_time_min": None,
            "read_advice": None,
        })
        self.assertIn("未分类", html_out)
        self.assertIn("• 单条字符串要点<br/>", html_out)
        self.assertIn("预估 ? 分钟 | 建议：扫读", html_out)

    def test_empty_plain_text_skips_without_calling_ai(self):
        runner = MagicMock()
        with self.assertRaises(digest.DigestSkipError):
            digest.generate_digest(
                {"api_key": "sk-real"},
                "Image Only",
                '<p><img src="https://example.com/a.png"/></p>',
                "Feed",
                runner=runner,
            )
        runner.call_text.assert_not_called()

    def test_truncated_max_tokens_raises_retry_not_skip(self):
        runner = MagicMock()
        runner.call_text.return_value = ('{"category": "AI', "max_tokens", "claude-opus-4-8")
        with self.assertRaises(digest.DigestRetryError):
            digest.generate_digest(
                {"api_key": "sk-real"},
                "Title",
                "<p>Some real article body text here.</p>",
                "Feed",
                runner=runner,
            )

    def test_resolve_digest_models_overrides(self):
        claude_cfg = {"model": "claude-opus-4-8", "fallback_models": ["claude-sonnet-4-5"]}
        self.assertEqual(
            digest.resolve_digest_models(claude_cfg, {"model": "claude-haiku-4-5"}),
            ("claude-haiku-4-5", ["claude-sonnet-4-5"]),
        )
        self.assertEqual(
            digest.resolve_digest_models(claude_cfg, {"model": "", "fallback_models": []}),
            ("claude-opus-4-8", []),
        )


class TestDigestPipeline(unittest.TestCase):
    def setUp(self):
        digest_miniflux._shutdown = False

    def test_scan_unread_entries_uses_desc_before_entry_id(self):
        client = MagicMock()
        page1 = [{"id": i, "content": f"<p>body {i}</p>"} for i in range(150, 50, -1)]
        page2 = [{"id": i, "content": f"<p>body {i}</p>"} for i in range(50, 45, -1)]
        client.get_entries.side_effect = [page1, page2]

        todo = digest_miniflux.scan_unread_entries(client, time.monotonic())
        self.assertEqual(len(todo), 105)
        self.assertEqual(todo[0]["id"], 150)
        self.assertEqual(todo[-1]["id"], 46)
        # 第二页不足 100 条直接终止，不多发一次空请求
        self.assertEqual(client.get_entries.call_count, 2)
        client.get_entries.assert_any_call(
            limit=100, status="unread", before_entry_id=None, direction="desc"
        )
        client.get_entries.assert_any_call(
            limit=100, status="unread", before_entry_id=51, direction="desc"
        )

    def test_gateway_500_trips_circuit_breaker_after_threshold(self):
        fake_ai_client = MagicMock()
        fake_ai_client.messages.create.side_effect = FakeStatusError("No healthy provider found", 500)

        fake_miniflux = MagicMock()
        entries = [
            {"id": 100 - i, "title": f"Post {i}", "content": f"<p>Hello world {i}</p>", "feed": {"title": "ByteByteGo"}}
            for i in range(10)
        ]
        fake_miniflux.get_entries.return_value = entries

        config = {
            "miniflux": {"host": "https://reader.example.com", "api_key": "mf-key"},
            "claude": {"enabled": True, "api_key": "sk-real", "model": "claude-opus-4-8"},
            "digest": {"max_process_per_run": 30, "circuit_breaker_threshold": 3},
        }

        with patch("digest_miniflux.MinifluxClient", return_value=fake_miniflux), \
             patch("lib.ai.create_client", return_value=fake_ai_client):
            exit_code = digest_miniflux.run_digest(config)

        self.assertEqual(exit_code, 1)
        # 10 篇待处理但在连续 3 次 500 后熔断，不会打完 10 篇
        self.assertEqual(fake_ai_client.messages.create.call_count, 3)
        fake_miniflux.update_entry_content.assert_not_called()

    def test_manual_entry_id_backfills_read_and_skipped_entries(self):
        fake_ai_client = MagicMock()
        fake_ai_client.messages.create.return_value = _make_message([
            _text_block(
                '{"category":"其他 → 推广/通知","core_point":"课程促销","key_points":["7折"],'
                '"analysis_scope":"促销","impact":"省钱","read_time_min":1,"read_advice":"跳过"}'
            )
        ])

        fake_miniflux = MagicMock()
        fake_miniflux.get_entry.side_effect = [
            # 已读且之前被 skip 的文章 -> 应移除 skip 标记并生成导读
            {
                "id": 999,
                "status": "read",
                "title": "Cyber Monday Sale",
                "content": '<sup id="ai-digest-skip"></sup><p>Save 30% on courses</p>',
                "feed": {"title": "ByteByteGo"},
            },
            # 已有完成导读的文章 -> 应跳过不重复写入
            {
                "id": 998,
                "status": "read",
                "title": "Already Done",
                "content": '<blockquote><sup id="ai-digest-done"></sup><p><strong>📌 AI 导读</strong></p></blockquote><p>Body</p>',
                "feed": {"title": "ByteByteGo"},
            },
        ]
        fake_miniflux.update_entry_content.return_value = True

        config = {
            "miniflux": {"host": "https://reader.example.com", "api_key": "mf-key"},
            "claude": {"enabled": True, "api_key": "sk-real", "model": "claude-haiku-4-5"},
            "digest": {},
        }

        with patch("digest_miniflux.MinifluxClient", return_value=fake_miniflux), \
             patch("lib.ai.create_client", return_value=fake_ai_client):
            exit_code = digest_miniflux.run_digest(config, entry_ids=[999, 998])

        self.assertEqual(exit_code, 0)
        fake_miniflux.update_entry_content.assert_called_once()
        written_id, written_html = fake_miniflux.update_entry_content.call_args[0]
        self.assertEqual(written_id, 999)
        self.assertIn('id="ai-digest-done"', written_html)
        self.assertNotIn('id="ai-digest-skip"', written_html)

    def test_auth_error_stops_immediately_on_first_entry(self):
        fake_ai_client = MagicMock()
        fake_ai_client.messages.create.side_effect = FakeStatusError("invalid key", 401)

        fake_miniflux = MagicMock()
        fake_miniflux.get_entries.return_value = [
            {"id": 2, "title": "A", "content": "<p>body a</p>", "feed": {"title": "F"}},
            {"id": 1, "title": "B", "content": "<p>body b</p>", "feed": {"title": "F"}},
        ]
        config = {
            "miniflux": {"host": "https://reader.example.com", "api_key": "mf-key"},
            "claude": {"enabled": True, "api_key": "sk-bad", "model": "m1", "fallback_models": ["m2"]},
            "digest": {},
        }
        with patch("digest_miniflux.MinifluxClient", return_value=fake_miniflux), \
             patch("lib.ai.create_client", return_value=fake_ai_client):
            exit_code = digest_miniflux.run_digest(config)

        self.assertEqual(exit_code, 1)
        self.assertEqual(fake_ai_client.messages.create.call_count, 1)

    def test_permanent_skip_writes_sup_marker_and_returns_zero(self):
        fake_ai_client = MagicMock()
        fake_miniflux = MagicMock()
        fake_miniflux.get_entries.return_value = [
            {"id": 10, "title": "Image Only", "content": '<p><img src="https://x.com/1.png"/></p>', "feed": {"title": "F"}},
        ]
        fake_miniflux.update_entry_content.return_value = True

        config = {
            "miniflux": {"host": "https://reader.example.com", "api_key": "mf-key"},
            "claude": {"enabled": True, "api_key": "sk-real", "model": "m1"},
            "digest": {},
        }
        with patch("digest_miniflux.MinifluxClient", return_value=fake_miniflux), \
             patch("lib.ai.create_client", return_value=fake_ai_client):
            exit_code = digest_miniflux.run_digest(config)

        self.assertEqual(exit_code, 0)
        fake_ai_client.messages.create.assert_not_called()
        fake_miniflux.update_entry_content.assert_called_once_with(
            10, '<sup id="ai-digest-skip"></sup><p><img src="https://x.com/1.png"/></p>'
        )

    def test_preflight_skips_scan_when_claude_disabled(self):
        config = {
            "miniflux": {"host": "https://reader.example.com", "api_key": "mf-key"},
            "claude": {"enabled": False, "api_key": "sk-real"},
            "digest": {},
        }
        with patch("digest_miniflux.MinifluxClient") as mock_mf:
            exit_code = digest_miniflux.run_digest(config)

        self.assertEqual(exit_code, 0)
        mock_mf.assert_not_called()


class TestSyncPipeline(unittest.TestCase):
    def test_require_ai_keeps_star_and_trips_breaker_on_gateway_500(self):
        fake_ai_client = MagicMock()
        fake_ai_client.messages.create.side_effect = FakeStatusError("No healthy provider found", 500)

        fake_miniflux = MagicMock()
        fake_miniflux.get_starred_entries.return_value = [
            {"id": i, "title": f"Starred {i}", "content": "<p>content</p>", "feed": {"title": "Feed", "category": {}}}
            for i in range(5)
        ]

        with tempfile.TemporaryDirectory() as tmpdir:
            config = {
                "miniflux": {"host": "https://reader.example.com", "api_key": "mf-key"},
                "claude": {"enabled": True, "api_key": "sk-real", "model": "claude-opus-4-8"},
                "sync": {"temp_path": tmpdir, "unstar_after_sync": True, "require_ai": True, "circuit_breaker_threshold": 2},
                "rclone": {"enabled": False},
            }
            with patch("sync_miniflux.MinifluxClient", return_value=fake_miniflux), \
                 patch("lib.ai.create_client", return_value=fake_ai_client):
                exit_code = sync_miniflux.sync(config)

            self.assertEqual(exit_code, 1)
            # 熔断阈值 2，仅调用 2 次 AI，剩余 3 篇直接保留收藏
            self.assertEqual(fake_ai_client.messages.create.call_count, 2)
            # 未写出无 AI 摘要的半成品文件，也未取消收藏
            self.assertEqual(list(Path(tmpdir).glob("*.md")), [])
            fake_miniflux.unstar_entries.assert_not_called()

    def test_require_ai_false_degrades_and_respects_breaker(self):
        fake_ai_client = MagicMock()
        fake_ai_client.messages.create.side_effect = FakeStatusError("No healthy provider found", 500)

        fake_miniflux = MagicMock()
        fake_miniflux.get_starred_entries.return_value = [
            {"id": i, "title": f"Starred {i}", "content": "<p>content</p>", "feed": {"title": "Feed", "category": {}}}
            for i in range(5)
        ]

        with tempfile.TemporaryDirectory() as tmpdir:
            config = {
                "miniflux": {"host": "https://reader.example.com", "api_key": "mf-key"},
                "claude": {"enabled": True, "api_key": "sk-real", "model": "claude-opus-4-8"},
                "sync": {"temp_path": tmpdir, "unstar_after_sync": True, "require_ai": False, "circuit_breaker_threshold": 2},
                "rclone": {"enabled": False},
            }
            with patch("sync_miniflux.MinifluxClient", return_value=fake_miniflux), \
                 patch("lib.ai.create_client", return_value=fake_ai_client):
                exit_code = sync_miniflux.sync(config)

            self.assertEqual(exit_code, 0)
            # 熔断后不再重复打网关，但 5 篇文章全部降级同步成功
            self.assertEqual(fake_ai_client.messages.create.call_count, 2)
            self.assertEqual(len(list(Path(tmpdir).glob("*.md"))), 5)
            fake_miniflux.unstar_entries.assert_called_once()

    def test_placeholder_api_key_still_syncs_even_with_require_ai_true(self):
        fake_miniflux = MagicMock()
        fake_miniflux.get_starred_entries.return_value = [
            {"id": 1, "title": "No AI Needed", "content": "<p>hello</p>", "feed": {"title": "Feed", "category": {}}}
        ]

        with tempfile.TemporaryDirectory() as tmpdir:
            config = {
                "miniflux": {"host": "https://reader.example.com", "api_key": "mf-key"},
                "claude": {"enabled": True, "api_key": "your_api_key_here"},
                "sync": {"temp_path": tmpdir, "unstar_after_sync": True, "require_ai": True},
                "rclone": {"enabled": False},
            }
            with patch("sync_miniflux.MinifluxClient", return_value=fake_miniflux):
                exit_code = sync_miniflux.sync(config)

            self.assertEqual(exit_code, 0)
            self.assertEqual(len(list(Path(tmpdir).glob("*.md"))), 1)
            fake_miniflux.unstar_entries.assert_called_once()

    def test_permanent_json_parse_error_degrades_gracefully_without_blocking(self):
        fake_ai_client = MagicMock()
        fake_ai_client.messages.create.return_value = _make_message([_text_block("抱歉，无法总结。")])

        fake_miniflux = MagicMock()
        fake_miniflux.get_starred_entries.return_value = [
            {"id": 1, "title": "Weird Entry", "content": "<p>weird</p>", "feed": {"title": "Feed", "category": {}}}
        ]

        with tempfile.TemporaryDirectory() as tmpdir:
            config = {
                "miniflux": {"host": "https://reader.example.com", "api_key": "mf-key"},
                "claude": {"enabled": True, "api_key": "sk-real", "model": "claude-opus-4-8"},
                "sync": {"temp_path": tmpdir, "unstar_after_sync": True, "require_ai": True},
                "rclone": {"enabled": False},
            }
            with patch("sync_miniflux.MinifluxClient", return_value=fake_miniflux), \
                 patch("lib.ai.create_client", return_value=fake_ai_client):
                exit_code = sync_miniflux.sync(config)

            self.assertEqual(exit_code, 0)
            self.assertEqual(len(list(Path(tmpdir).glob("*.md"))), 1)
            fake_miniflux.unstar_entries.assert_called_once()

    def test_generate_markdown_handles_weird_topics(self):
        entry = {"title": "T", "url": "https://a.com", "feed": {"title": "F", "category": {}}}
        md1 = markdown.generate_markdown(entry, {"summary": "S", "topics": "AI/LLM", "reason": None}, "body")
        self.assertIn("**主题**：AI/LLM", md1)
        md2 = markdown.generate_markdown(entry, {"summary": "S", "topics": [123, None, "Dev"], "reason": "R"}, "body")
        self.assertIn("**主题**：123, Dev", md2)


class TestMinifluxClientParams(unittest.TestCase):
    def test_get_entries_passes_before_entry_id_and_direction(self):
        client = MinifluxClient("https://reader.example.com/", "token")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"entries": [{"id": 10}]}

        with patch("lib.miniflux.requests.get", return_value=mock_resp) as mock_get:
            entries = client.get_entries(limit=50, status="unread", before_entry_id=100, direction="desc")

        self.assertEqual(entries, [{"id": 10}])
        mock_get.assert_called_once_with(
            "https://reader.example.com/v1/entries",
            headers={"X-Auth-Token": "token", "Content-Type": "application/json"},
            params={"status": "unread", "limit": 50, "order": "id", "direction": "desc", "before_entry_id": 100},
            timeout=30,
        )


if __name__ == "__main__":
    unittest.main()
