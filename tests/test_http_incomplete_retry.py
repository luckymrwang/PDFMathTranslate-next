import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pdf2zh_next import http_api as api


def _finish(untranslated, mono=None, dual=None):
    result = SimpleNamespace(
        mono_pdf_path=mono,
        dual_pdf_path=dual,
        total_seconds=1.0,
    )
    return {
        "type": "finish",
        "translate_result": result,
        "untranslated_paragraphs": untranslated,
        "token_usage": {},
    }


class IncompleteTranslationRetryTest(unittest.IsolatedAsyncioTestCase):
    async def test_default_mode_returns_incomplete_for_gateway_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = api.TaskState(
                task_id="task",
                input_path=root / "input.pdf",
                output_dir=root / "base",
            )
            settings = SimpleNamespace(
                translation=SimpleNamespace(output=str(root / "base"))
            )
            calls = 0

            async def stream(_settings, _input_path):
                nonlocal calls
                calls += 1
                yield _finish(2)

            with (
                patch.object(api, "INCOMPLETE_RETRIES", 0),
                patch.object(api, "do_translate_async_stream", side_effect=stream),
            ):
                await api._run_translation(task, settings)

            self.assertEqual(calls, 1)
            self.assertEqual(task.error_type, api.INCOMPLETE_TRANSLATION)
            self.assertIsNone(task.mono_path)

    async def test_incomplete_round_is_not_published_and_next_round_completes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = api.TaskState(
                task_id="task",
                input_path=root / "input.pdf",
                output_dir=root / "base",
            )
            settings = SimpleNamespace(
                translation=SimpleNamespace(output=str(root / "base")),
                stable_setting="unchanged",
            )
            seen_settings = []
            outputs = []
            rounds = [
                [
                    {
                        "type": "progress_update",
                        "stage": "Translate Paragraphs",
                        "overall_progress": 100,
                    },
                    _finish(2),
                ],
                [
                    {
                        "type": "progress_update",
                        "stage": "Translate Paragraphs",
                        "overall_progress": 100,
                    },
                    _finish(
                        0,
                        mono=root / "retry-2" / "mono.pdf",
                        dual=root / "retry-2" / "dual.pdf",
                    ),
                ],
            ]

            async def stream(active_settings, _input_path):
                seen_settings.append(active_settings)
                outputs.append(active_settings.translation.output)
                for event in rounds.pop(0):
                    yield event

            with (
                patch.object(api, "INCOMPLETE_RETRIES", 2),
                patch.object(api, "INCOMPLETE_RETRY_DELAY", 0.0),
                patch.object(api, "do_translate_async_stream", side_effect=stream),
            ):
                await api._run_translation(task, settings)

            self.assertEqual(task.status, "finished")
            self.assertEqual(task.untranslated_paragraphs, 0)
            self.assertEqual(len(rounds), 0)
            self.assertEqual(len(outputs), 2)
            self.assertEqual(outputs[0], str(root / "base"))
            self.assertEqual(outputs[1], str(root / "base" / "retry-2"))
            self.assertTrue(
                all(item is settings for item in seen_settings),
                "each retry must reuse the same engine and cache settings",
            )
            finished = [event for event in task.history if event["type"] == "finish"]
            self.assertEqual(len(finished), 1)
            self.assertEqual(finished[0]["untranslated_paragraphs"], 0)
            self.assertEqual(
                task.mono_path,
                root / "retry-2" / "mono.pdf",
            )

    async def test_exhausted_incomplete_retries_return_an_error_and_no_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = api.TaskState(
                task_id="task",
                input_path=root / "input.pdf",
                output_dir=root / "base",
            )
            settings = SimpleNamespace(
                translation=SimpleNamespace(output=str(root / "base"))
            )
            calls = 0

            async def stream(_settings, _input_path):
                nonlocal calls
                calls += 1
                yield _finish(2)

            with (
                patch.object(api, "INCOMPLETE_RETRIES", 2),
                patch.object(api, "INCOMPLETE_RETRY_DELAY", 0.0),
                patch.object(api, "do_translate_async_stream", side_effect=stream),
            ):
                await api._run_translation(task, settings)

            self.assertEqual(calls, 3)
            self.assertEqual(task.status, "error")
            self.assertEqual(task.error_type, api.INCOMPLETE_TRANSLATION)
            self.assertEqual(task.untranslated_paragraphs, 2)
            self.assertIsNone(task.mono_path)
            self.assertIsNone(task.dual_path)
            self.assertFalse(any(event["type"] == "finish" for event in task.history))
            self.assertEqual(task.history[-1]["type"], "error")
            self.assertEqual(
                task.history[-1]["error_type"],
                api.INCOMPLETE_TRANSLATION,
            )
            progress = [
                event for event in task.history if event["type"] == "progress_update"
            ]
            self.assertTrue(progress)
            self.assertTrue(
                all(
                    event.get("stage") == "正在翻译文档，请稍候"
                    for event in progress
                )
            )
            self.assertFalse(
                any("补翻失败段落" in str(event.get("stage", "")) for event in progress)
            )

    async def test_complete_first_round_is_not_retried(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = api.TaskState(
                task_id="task",
                input_path=root / "input.pdf",
                output_dir=root / "base",
            )
            settings = SimpleNamespace(
                translation=SimpleNamespace(output=str(root / "base"))
            )
            calls = 0

            async def stream(_settings, _input_path):
                nonlocal calls
                calls += 1
                yield _finish(
                    0,
                    mono=root / "base" / "mono.pdf",
                    dual=root / "base" / "dual.pdf",
                )

            with (
                patch.object(api, "INCOMPLETE_RETRIES", 2),
                patch.object(api, "INCOMPLETE_RETRY_DELAY", 60.0),
                patch.object(api, "do_translate_async_stream", side_effect=stream),
            ):
                await api._run_translation(task, settings)

            self.assertEqual(calls, 1)
            self.assertEqual(task.status, "finished")
            self.assertIsNone(task.error_type)


if __name__ == "__main__":
    unittest.main()
