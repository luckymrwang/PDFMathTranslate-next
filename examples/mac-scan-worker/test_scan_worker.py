"""Gateway protocol tests for scan_worker.py; the pipeline itself is stubbed.

Run: python -m unittest examples/mac-scan-worker/test_scan_worker.py
"""
import datetime
import hashlib
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ.setdefault("OCRMYPDF", "/bin/echo")

import httpx  # noqa: E402
import scan_pipeline  # noqa: E402
import scan_worker  # noqa: E402

SOURCE = b"%PDF-1.7 scanned source"


class FakeGateway:
    """Records worker calls and answers like the Go gateway."""

    def __init__(self, source_status=200):
        self.calls, self.uploads, self.fails = [], {}, []
        self.source_status = source_status

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path))
        assert request.headers["Authorization"] == "Bearer token"
        if path.endswith("/source"):
            if self.source_status != 200:
                return httpx.Response(self.source_status)
            return httpx.Response(200, content=SOURCE,
                                  headers={"X-File-Sha256": hashlib.sha256(SOURCE).hexdigest()})
        if path.endswith("/progress"):
            return httpx.Response(200, json={"ok": True})
        if path.endswith("/result") or path.endswith("/release"):
            body = request.read()
            for kind in ("dual", "mono"):
                if f'name="{kind}"'.encode() in body:
                    self.uploads[kind] = True
            self.hold = b'name="hold"\r\n\r\n1' in body
            self.report = "质检" in body.decode("utf-8", "ignore")
            return httpx.Response(200, json={"delivery": "held" if self.hold else "archived"})
        if path.endswith("/fail"):
            self.fails.append(json.loads(request.read()))
            return httpx.Response(200, json={"delivery": ""})
        return httpx.Response(404)


def gateway_for(fake):
    return scan_worker.Gateway("https://gw.test", "token", transport=httpx.MockTransport(fake))


JOB = {"id": "T1", "lang_in": "en", "lang_out": "zh", "output": "both"}


class ScanWorkerTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())

    def run_handle(self, fake, process):
        with mock.patch.object(scan_pipeline, "process", process):
            return scan_worker.handle(gateway_for(fake), object(), dict(JOB), self.root)

    def test_progress_is_sent_when_it_changes_not_only_every_minute(self):
        sent = []

        class Recorder:
            def progress(self, order_id, stage, pct):
                sent.append((stage, pct))
                return True

        beat = scan_worker.Heartbeat(Recorder(), "T1")
        beat.MIN_GAP, beat.INTERVAL = 0.05, 30  # a minute-long interval would never fire here
        beat.start()
        try:
            for stage, pct in (("扶正页面", 2), ("翻译 1/2 页", 55), ("生成 PDF", 98)):
                beat.update(stage, pct)
                deadline = datetime.datetime.now() + datetime.timedelta(seconds=2)
                while (stage, pct) not in sent and datetime.datetime.now() < deadline:
                    threading.Event().wait(0.01)
            self.assertEqual(sent[-1], ("生成 PDF", 98))
            self.assertIn(("翻译 1/2 页", 55), sent)
        finally:
            beat.done.set()
            beat.changed.set()
            beat.join(2)
        self.assertFalse(beat.is_alive(), "heartbeat must stop when the order ends")

    def test_lost_lease_stops_the_heartbeat(self):
        class Refused:
            def progress(self, order_id, stage, pct):
                return False

        beat = scan_worker.Heartbeat(Refused(), "T1")
        beat.MIN_GAP = 0
        beat.start()
        beat.update("翻译 1/2 页", 55)
        self.assertTrue(beat.lost.wait(2))
        beat.join(2)
        self.assertFalse(beat.is_alive())

    def test_vision_model_follows_the_order_engine(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("VISION_MODEL", None)
            self.assertEqual(scan_worker.vision_model("GPT-5.6"), "gpt-5.6-luna")
            self.assertEqual(scan_worker.vision_model("GPT-6"), "gpt-6-luna")
            self.assertEqual(scan_worker.vision_model(""), "gpt-5.6-luna")
            os.environ["VISION_MODEL"] = "gpt-6.1-sol,gpt-6-luna"
            self.assertEqual(scan_worker.vision_model("GPT-5.6"), "gpt-6.1-sol,gpt-6-luna",
                             "VISION_MODEL overrides the engine's model")

    def test_success_downloads_verified_source_and_uploads_both_formats(self):
        fake = FakeGateway()

        def process(job, client):
            self.assertEqual(job.source.read_bytes(), SOURCE)
            self.assertEqual((job.lang_in, job.lang_out, job.output), ("en", "zh", "both"))
            out = {}
            for kind in ("dual", "mono"):
                out[kind] = job.workdir / f"{kind}.pdf"
                out[kind].write_bytes(b"%PDF-" + kind.encode())
            return out

        self.assertEqual(self.run_handle(fake, process), 0)
        self.assertEqual(fake.uploads, {"dual": True, "mono": True})
        self.assertFalse(fake.fails)
        self.assertFalse((self.root / "T1").exists(), "work dir kept after delivery")

    def test_quota_exhaustion_pauses_without_using_an_attempt(self):
        fake = FakeGateway()

        def process(job, client):
            raise scan_pipeline.QuotaExhaustedError("usage limit reached; not asked again before 23:59 UTC+8")

        wait = self.run_handle(fake, process)
        self.assertGreater(wait, 0)
        self.assertEqual(fake.fails[0]["pause"], True)
        self.assertEqual(fake.uploads, {})

    def test_errors_retry_and_missing_source_fails_for_good(self):
        fake = FakeGateway()
        self.run_handle(fake, mock.Mock(side_effect=RuntimeError("model said no")))
        self.assertEqual((fake.fails[0]["retry"], fake.fails[0]["pause"]), (True, False))
        self.assertTrue((self.root / "T1").exists(), "cached pages should survive a retry")

        gone = FakeGateway(source_status=410)
        self.run_handle(gone, mock.Mock())
        self.assertEqual(gone.fails[0]["retry"], False)

    def run_qa_order(self, problems: int):
        fake = FakeGateway()

        def process(job, client):
            self.assertTrue(job.full_qa, "gateway asked for full quality control")
            job.report = {"pages": 80, "terms": 12, "redone": 6,
                          "problems": [{"page": n, "issues": ["残留原文"]} for n in range(1, problems + 1)]}
            path = job.workdir / "dual.pdf"
            path.write_bytes(b"%PDF-dual")
            return {"dual": path}

        with mock.patch.object(scan_pipeline, "process", process):
            scan_worker.handle(gateway_for(fake), object(), dict(JOB, output="dual", full_qa=True), self.root)
        return fake

    def test_large_order_delivered_below_five_problem_pages_else_held(self):
        fake = self.run_qa_order(4)
        self.assertFalse(fake.hold)
        self.assertTrue(fake.report, "quality report must reach the gateway")
        fake = self.run_qa_order(5)
        self.assertTrue(fake.hold)

    def test_small_order_with_a_light_report_is_never_held(self):
        fake = FakeGateway()

        def process(job, client):
            self.assertFalse(job.full_qa)
            self.assertEqual(job.review_model, "gpt-5.6-luna", "review runs on the cheap model")
            job.report = {"light": True, "pages": 9, "terms": 0, "checked": 8, "redone": 7,
                          "problems": [{"page": n, "issues": ["残留原文"]} for n in range(1, 8)]}
            path = job.workdir / "dual.pdf"
            path.write_bytes(b"%PDF-dual")
            return {"dual": path}

        with mock.patch.object(scan_pipeline, "process", process):
            scan_worker.handle(gateway_for(fake), object(), dict(JOB, output="dual", engine="GPT-6"), self.root)
        self.assertFalse(fake.hold, "7 failing pages still deliver a small order")
        self.assertTrue(fake.report, "the light report still reaches the gateway")
        text = scan_pipeline.format_report({"light": True, "pages": 9, "checked": 8, "redone": 7, "problems": []})
        self.assertIn("自动质检：9 页规则检查，8 页可疑，复核确认 7 页已重做", text)
        self.assertNotIn("术语表", text, "the light check builds no glossary")

    def test_release_uploads_replacement(self):
        fake = FakeGateway()
        path = self.root / "fixed.pdf"
        path.write_bytes(b"%PDF-fixed")
        gateway_for(fake).release("T1", {"dual": path})
        self.assertEqual(fake.uploads, {"dual": True})
        self.assertIn(("POST", "/worker/scan/T1/release"), fake.calls)

    def test_stuck_worker_restarts_only_after_the_limit_and_recovers(self):
        now = [0.0]
        stuck = scan_worker.Stuck(900, clock=lambda: now[0])
        self.assertFalse(stuck.bad())
        now[0] = 900
        self.assertFalse(stuck.bad())  # exactly at the limit: keep waiting
        now[0] = 901
        self.assertTrue(stuck.bad())
        stuck.ok()  # one good poll starts the clock over
        now[0] = 5000
        self.assertFalse(stuck.bad())
        now[0] = 5901
        self.assertTrue(stuck.bad())

    def test_night_hours_sleep_between_polls(self):
        at = lambda h: datetime.datetime(2026, 11, 14, h, 30)  # noqa: E731
        self.assertEqual(scan_worker.night_idle(at(2)), 1500)
        self.assertEqual(scan_worker.night_idle(at(6)), 1500)
        self.assertEqual(scan_worker.night_idle(at(7)), 0)
        self.assertEqual(scan_worker.night_idle(at(0)), 0)
        with mock.patch.dict(os.environ, {"NIGHT_HOURS": "23-7"}):
            self.assertEqual(scan_worker.night_idle(at(23)), 1500)
            self.assertEqual(scan_worker.night_idle(at(12)), 0)

    def test_rule_checks_find_leftovers_and_squeezed_text_but_ignore_noise(self):
        rect = scan_pipeline.pymupdf.Rect
        lines = [{"bbox": rect(0, 0, 100, 10), "text": "within ninety (90) days of 14.09.2020"},
                 {"bbox": rect(0, 20, 100, 30), "text": "This sentence was never translated"},
                 {"bbox": rect(0, 40, 100, 50), "text": "rau ae he"},
                 {"bbox": rect(0, 60, 100, 70), "text": "Visit www.kpezdmc.org.pk today please"}]
        result = {"groups": [{"ids": [0], "tr": "在九十（90）日内"}]}
        issues = scan_pipeline.rule_issues(lines, result, [{"ids": [0], "fs": 4.0, "scale": 0.5}])
        text = " ".join(issues)
        self.assertIn("never translated", text)
        self.assertNotIn("rau", text)
        self.assertNotIn("www", text)
        self.assertIn("过挤", text)
        ok = {"groups": [{"ids": [0], "tr": "九十（90）日内"}, {"ids": [1], "tr": "这句话"}]}
        self.assertEqual(scan_pipeline.rule_issues(lines, ok, [{"ids": [0], "fs": 9, "scale": 1}]), [])

    def test_stamp_fragments_are_not_flagged_and_reports_list_only_review_findings(self):
        rect = scan_pipeline.pymupdf.Rect
        lines = [{"bbox": rect(0, 0, 50, 10), "text": "HGI"}, {"bbox": rect(0, 20, 50, 30), "text": "ned be"}]
        info = [{"ids": [0], "fs": 4.0, "scale": 0.5}, {"ids": [1], "fs": 0, "scale": 0}]
        self.assertEqual(scan_pipeline.rule_issues(lines, {"groups": [], "keep": [0, 1]}, info), [])
        mixed = ["残留原文：排版区域与邻近文字冲突：x y z", "译文过挤或字号过小（4.3pt）：x", "右上角漏译结束时间"]
        self.assertEqual(scan_pipeline.reportable(mixed), ["右上角漏译结束时间"])
        self.assertEqual(scan_pipeline._problem_items({0: mixed[:2], 5: mixed}),
                         [{"page": 6, "issues": ["右上角漏译结束时间"]}])

    def test_large_pages_are_shrunk_below_the_model_patch_limit(self):
        import base64
        drawing_doc, a4_doc = scan_pipeline.pymupdf.open(), scan_pipeline.pymupdf.open()
        drawing = drawing_doc.new_page(width=3410, height=2424)  # the 1203x855 mm sanyati drawing
        a4 = a4_doc.new_page(width=595, height=842)

        def size(page, dpi=144):
            raw = base64.b64decode(scan_pipeline._jpeg(page, dpi))
            pix = scan_pipeline.pymupdf.Pixmap(raw)
            return pix.width, pix.height

        w, h = size(drawing)
        patches = -(-w // 32) * -(-h // 32)
        self.assertLessEqual(w * h, scan_pipeline.MAX_IMAGE_PIXELS)
        self.assertLess(2 * patches, 30000, "even a review's two images fit the endpoint")
        self.assertAlmostEqual(w / h, 3410 / 2424, places=2, msg="aspect ratio kept")
        self.assertEqual(size(a4), (1190, 1684), "A4 keeps the full 144 dpi")
        self.assertEqual(size(a4, 110), (a4.get_pixmap(dpi=110).width, a4.get_pixmap(dpi=110).height),
                         "uncapped pages render exactly as before")

    def test_rule_checks_find_unspaced_chinese_leftovers(self):
        # Without spaces a whole Chinese sentence is one "word": it used to pass unseen.
        rect = scan_pipeline.pymupdf.Rect
        # autocorrect-disable  # OCR text exactly as read, without CJK spaces
        lines = [{"bbox": rect(0, 0, 100, 10), "text": "本合同自签订之日起生效"},
                 {"bbox": rect(0, 20, 100, 30), "text": "层 数"},
                 {"bbox": rect(0, 40, 100, 50), "text": "刘春华"},
                 {"bbox": rect(0, 60, 100, 70), "text": "0120050269号"}]
        none = {"groups": []}
        issues = scan_pipeline.rule_issues(lines, none, [], "zh")
        self.assertEqual(len(issues), 1)
        self.assertTrue(issues[0].startswith(scan_pipeline.LEFTOVER))
        self.assertIn("本合同自签订之日起生效", issues[0])
        for short in ("层 数", "刘春华", "0120050269号"):
            # autocorrect-enable
            self.assertNotIn(short, issues[0], "labels, names and numbers under 4 characters are not prose")
        self.assertEqual(scan_pipeline.rule_issues(lines, none, [], "en"), [],
                         "Chinese already in an English source is not leftover source text")

    def test_review_counts_only_serious_issues(self):
        answers = [{"ok": True, "issues": [{"severity": "轻微", "desc": "表格线断点"}]},
                   {"ok": False, "issues": [{"severity": "严重", "desc": "抄送两行文字重叠"},
                                            {"severity": "轻微", "desc": "字号略小"}]}]
        page = mock.Mock()
        with mock.patch.object(scan_pipeline, "_jpeg", return_value="x"), \
                mock.patch.object(scan_pipeline, "_chat", side_effect=answers):
            job = scan_pipeline.Job(source=Path("x"), workdir=self.root)
            self.assertEqual(scan_pipeline.review_page(job, None, page, page), [])
            self.assertEqual(scan_pipeline.review_page(job, None, page, page), ["抄送两行文字重叠"])

    def test_power_cut_order_is_handed_back_free_after_reboot(self):
        fake = FakeGateway()
        gw = gateway_for(fake)
        scan_pipeline.write_atomic(self.root / "current.json", json.dumps({"id": "T9", "started": 1000.0}))
        with mock.patch.object(scan_worker, "boot_time", return_value=2000.0):  # rebooted after it started
            self.assertTrue(scan_worker.recover(gw, self.root))
        self.assertEqual((fake.fails[0]["interrupted"], fake.fails[0]["retry"]), (True, True))
        self.assertFalse((self.root / "current.json").exists())

    def test_crash_without_reboot_uses_an_attempt(self):
        fake = FakeGateway()
        scan_pipeline.write_atomic(self.root / "current.json", json.dumps({"id": "T9", "started": 3000.0}))
        with mock.patch.object(scan_worker, "boot_time", return_value=2000.0):
            scan_worker.recover(gateway_for(fake), self.root)
        self.assertEqual(fake.fails[0]["interrupted"], False)

    def test_recovery_waits_for_the_network(self):
        def offline(request):
            raise httpx.ConnectError("network not up yet")
        scan_pipeline.write_atomic(self.root / "current.json", json.dumps({"id": "T9", "started": 1.0}))
        self.assertFalse(scan_worker.recover(gateway_for(offline), self.root))
        self.assertTrue((self.root / "current.json").exists(), "must retry once the network is up")

    def test_shutdown_hands_back_the_current_order(self):
        fake = FakeGateway()
        scan_worker.remember(self.root, gateway_for(fake), "T7")
        with mock.patch.object(scan_worker.os, "_exit") as exit_:
            scan_worker.on_terminate(15, None)
        exit_.assert_called_once_with(0)
        self.assertEqual((fake.fails[0]["interrupted"], fake.fails[0]["retry"]), (True, True))
        self.assertFalse((self.root / "current.json").exists())
        scan_worker.CURRENT.clear()

    def test_finished_order_clears_its_state(self):
        fake = FakeGateway()

        def process(job, client):
            self.assertTrue((self.root / "current.json").exists(), "state recorded while working")
            path = job.workdir / "dual.pdf"
            path.write_bytes(b"%PDF-x")
            return {"dual": path}

        with mock.patch.object(scan_pipeline, "process", process):
            scan_worker.handle(gateway_for(fake), object(), dict(JOB, output="dual"), self.root)
        self.assertFalse((self.root / "current.json").exists())
        self.assertFalse(scan_worker.CURRENT)

    def test_resume_reuses_ocr_and_skips_damaged_cache(self):
        work = self.root / "job"
        (work / "cache").mkdir(parents=True)
        for name in ("up.pdf", "ocr.pdf"):
            (work / name).write_bytes(b"%PDF-")
        scan_pipeline.write_atomic(work / "straight.json",
                                   json.dumps({"upright": str(work / "up.pdf"), "ocr": str(work / "ocr.pdf")}))
        job = scan_pipeline.Job(source=work / "src.pdf", workdir=work)
        with mock.patch.object(scan_pipeline, "run_ocr", side_effect=AssertionError("OCR ran again")):
            self.assertEqual(scan_pipeline.straighten(job), (work / "up.pdf", work / "ocr.pdf"))
        damaged = work / "cache" / "0001.json"
        damaged.write_text('{"groups": [{"ids": [0], "tr": "半')
        with mock.patch.object(scan_pipeline.pymupdf, "open", side_effect=RuntimeError("re-translating")):
            with self.assertRaisesRegex(RuntimeError, "re-translating"):
                scan_pipeline.translate_page(job, None, work / "up.pdf", work / "ocr.pdf", 0)
        self.assertFalse(damaged.exists(), "a half-written cache file must be dropped, not crash every retry")

    def _page_pdf(self, path, lines):
        doc = scan_pipeline.pymupdf.open()
        page = doc.new_page(width=400, height=300)
        for n, text in enumerate(lines):
            page.insert_text((20, 40 + 30 * n), text, fontsize=12)
        doc.save(path)
        return path

    def _model(self, answers, refuse_temperature=False):
        calls = []

        def create(model, messages, **kwargs):  # noqa: ARG001 - mirrors the OpenAI signature
            calls.append({"system": messages[0]["content"], "kwargs": kwargs, "model": model,
                          "images": sum(c["type"] == "image_url" for c in messages[1]["content"])})
            if refuse_temperature and "temperature" in kwargs:
                raise RuntimeError("Unsupported parameter: 'temperature'")
            msg = mock.Mock(content=json.dumps(answers.pop(0), ensure_ascii=False))
            return mock.Mock(choices=[mock.Mock(message=msg)])

        client = mock.Mock()
        client.chat.completions.create = create
        return client, calls

    def _job(self, name, shared=None):
        work = self.root / name
        (work / "cache").mkdir(parents=True)
        return scan_pipeline.Job(source=work / "src.pdf", workdir=work, shared_cache=shared)

    def test_local_cache_requires_matching_ordered_ocr_lines(self):
        job = self._job("resume")
        original = self._page_pdf(self.root / "original.pdf", ["First line", "Second line"])
        revised = self._page_pdf(self.root / "revised.pdf", ["Second line", "First line"])
        answer = {"groups": [{"ids": [0, 1], "tr": "两行正文"}], "keep": []}
        (job.workdir / "cache" / "0001.json").write_text(json.dumps(answer))
        client, calls = self._model([answer, answer])
        for source, expected in [(original, 1), (original, 1), (revised, 2)]:
            self.assertEqual(scan_pipeline.translate_page(job, client, source, source, 0), answer)
            self.assertEqual(len(calls), expected)

    def test_same_page_is_translated_once_across_orders(self):
        pdf = self._page_pdf(self.root / "page.pdf", ["Hello world again", "Second line here"])
        shared = self.root / "_shared"
        answer = {"groups": [{"ids": [0, 1], "tr": "你好"}], "keep": []}
        client, calls = self._model([answer])
        first = scan_pipeline.translate_page(self._job("o1", shared), client, pdf, pdf, 0)
        second = scan_pipeline.translate_page(self._job("o2", shared), client, pdf, pdf, 0)
        self.assertEqual(first, second)
        self.assertEqual(len(calls), 1, "the second order must reuse the first translation")
        self.assertEqual(calls[0]["kwargs"], {"temperature": 0, "reasoning_effort": "low"})
        # A redo after a failed quality check asks the model again and replaces the entry.
        client, calls = self._model([{"groups": [{"ids": [0, 1], "tr": "您好"}], "keep": []}])
        redo = scan_pipeline.translate_page(self._job("o3", shared), client, pdf, pdf, 0, feedback=["译文生硬"])
        self.assertEqual(len(calls), 1)
        later = scan_pipeline.translate_page(self._job("o4", shared), client, pdf, pdf, 0)
        self.assertEqual(redo, later)

    def test_cross_column_cache_and_model_answer_are_retranslated(self):
        pdf = self.root / "columns.pdf"
        with scan_pipeline.pymupdf.open() as doc:
            page = doc.new_page(width=400, height=300)
            page.insert_text((20, 40), "Left column text", fontsize=12)
            page.insert_text((210, 40), "Right column text", fontsize=12)
            doc.save(pdf)
        job = self._job("columns")
        crossed = {"groups": [{"ids": [0, 1], "tr": "合并的译文"}], "keep": []}
        (job.workdir / "cache" / "0001.json").write_text(json.dumps(crossed))
        separate = {"groups": [{"ids": [0], "tr": "左栏译文"}, {"ids": [1], "tr": "右栏译文"}], "keep": []}
        client, calls = self._model([crossed, separate])
        self.assertEqual(scan_pipeline.translate_page(job, client, pdf, pdf, 0), separate)
        self.assertEqual(len(calls), 2)
        self.assertIn("[0, 1]", calls[1]["system"])

    def test_page_that_still_crosses_columns_is_regrouped_instead_of_failing_the_order(self):
        pdf = self.root / "columns2.pdf"
        with scan_pipeline.pymupdf.open() as doc:
            page = doc.new_page(width=400, height=300)
            page.insert_text((20, 40), "Left column text", fontsize=12)
            page.insert_text((210, 40), "Right column text", fontsize=12)
            doc.save(pdf)
        crossed = {"groups": [{"ids": [0, 1], "tr": "合并的译文"}], "keep": []}
        regrouped = {"covered": [], "groups": [{"ids": [0], "tr": "左栏译文"}, {"ids": [1], "tr": "右栏译文"}]}
        client, calls = self._model([crossed, crossed, regrouped])
        result = scan_pipeline.translate_page(self._job("stubborn"), client, pdf, pdf, 0)
        self.assertEqual([g["ids"] for g in result["groups"]], [[0], [1]])
        self.assertEqual(len(calls), 3, "two grouping attempts, then the orphan pass for the dropped group")
        self.assertIn(scan_pipeline.REGROUP_HINT.strip(), calls[2]["system"])

    def test_page_that_keeps_crossing_even_when_regrouped_leaves_those_lines_alone(self):
        pdf = self.root / "columns3.pdf"
        with scan_pipeline.pymupdf.open() as doc:
            page = doc.new_page(width=400, height=300)
            page.insert_text((20, 40), "Left column text", fontsize=12)
            page.insert_text((210, 40), "Right column text", fontsize=12)
            doc.save(pdf)
        crossed = {"groups": [{"ids": [0, 1], "tr": "合并的译文"}], "keep": []}
        client, _ = self._model([crossed, crossed, {"covered": [], "groups": [{"ids": [0, 1], "tr": "仍然合并"}]}])
        result = scan_pipeline.translate_page(self._job("hopeless"), client, pdf, pdf, 0)
        self.assertEqual(result["groups"], [], "never a crossing group: the lines stay as printed")

    def test_orphan_uses_its_own_column_even_when_the_other_is_closer(self):
        rect = scan_pipeline.pymupdf.Rect
        lines = [{"bbox": rect(*box), "text": "Example line"} for box in
                 [(20, 20, 180, 30), (190, 50, 350, 60), (20, 50, 180, 60)]]
        self.assertEqual(scan_pipeline._nearest_group(lines, [{"ids": [1]}, {"ids": [0]}], 2), 1)
        self.assertIsNone(scan_pipeline._nearest_group(lines, [{"ids": [1]}], 2))

    def test_logo_lines_kept_by_the_model_are_not_reasked_or_flagged(self):
        pdf = self._page_pdf(self.root / "logo.pdf", ["National University of Singapore", "This course is about statistics"])
        client, calls = self._model([{"groups": [{"ids": [1], "tr": "本课程讲统计"}], "keep": [0]}])
        result = scan_pipeline.translate_page(self._job("o1"), client, pdf, pdf, 0)
        self.assertEqual(len(calls), 1, "a kept logo line must not trigger the orphan pass")
        self.assertEqual(result["keep"], [0])
        lines = scan_pipeline.ocr_lines(scan_pipeline.pymupdf.open(pdf)[0])
        self.assertEqual(scan_pipeline.rule_issues(lines, result, []), [])

    def test_printed_names_are_romanized_across_scripts_in_every_prompt(self):
        # A Chinese name left in an English page is untranslated, not "kept".
        pdf = self._page_pdf(self.root / "name.pdf", ["Property owner", "Liu Chunhua"])
        client, calls = self._model([{"groups": [{"ids": [0, 1], "tr": "x"}], "keep": []}])
        job = self._job("names")
        job.lang_in, job.lang_out = "zh", "en"
        scan_pipeline.translate_page(job, client, pdf, pdf, 0)
        system = calls[0]["system"]
        self.assertIn("简体中文与英语使用同一种文字时保持原样", system)
        self.assertIn("“刘春华”译为“Liu Chunhua”", system)
        self.assertNotIn("logo、签名、人名等", system, "printed names are no longer kept wholesale")
        langs = {"source": "简体中文", "target": "英语"}
        rule = scan_pipeline.NAME_RULE.format(**langs)
        self.assertIn(rule, scan_pipeline.TERMS_PROMPT.format(**langs), "glossary follows the same rule")
        review = scan_pipeline.REVIEW_PROMPT.format(**langs)
        self.assertIn(rule, review, "review checks names by the same rule")
        self.assertNotIn("人名、签名、纯数字", review, "review no longer excuses every name")
        self.assertNotIn("签名、人名", scan_pipeline.ORPHAN_PROMPT)

    def test_review_and_glossary_use_the_cheap_model_translation_keeps_the_paid_one(self):
        pdf = self._page_pdf(self.root / "models.pdf", ["First real sentence here"])
        job = self._job("models")
        job.model, job.review_model = "gpt-6-luna", "gpt-5.6-luna"
        client, calls = self._model([{"terms": []}, {"ok": True, "issues": []},
                                     {"groups": [{"ids": [0], "tr": "第一句"}], "keep": []}])
        scan_pipeline.extract_terms(job, client, pdf, None)
        page = scan_pipeline.pymupdf.open(pdf)[0]
        scan_pipeline.review_page(job, client, page, page)
        scan_pipeline.translate_page(job, client, pdf, pdf, 0, None, ["上一版残留原文"])
        self.assertEqual([c["model"] for c in calls], ["gpt-5.6-luna", "gpt-5.6-luna", "gpt-6-luna"])
        job = self._job("models2")
        job.model = "gpt-6-luna"  # no review model set: everything stays on the order's model
        client, calls = self._model([{"ok": True, "issues": []}])
        scan_pipeline.review_page(job, client, page, page)
        self.assertEqual(calls[0]["model"], "gpt-6-luna")

    def _light_run(self, hits, reviews, error=None, patched=()):
        job = self._job("light")
        job.output = "dual"
        seen = {"render": [], "check": [], "translate": []}

        def rule_hits(job, ocr, tess, pages):
            return hits

        def patch(job, client, upright, ocr, tess, index):
            seen.setdefault("patch", []).append(index)
            return index in patched

        def render(job, upright, ocr, tess, total, chunk_ids, lo, hi, mono=False, dual=True):
            seen["render"].append((list(chunk_ids), mono, dual))

        def quality(job, client, upright, ocr, tess, pages, lo, hi, confirm=False):
            seen["check"].append((list(pages), confirm))
            if error:
                raise error
            return reviews.pop(0)

        def translate_all(job, client, upright, ocr, tess, pages, lo, hi, feedback=None):
            seen["translate"].append((list(pages), feedback))

        with mock.patch.multiple(scan_pipeline, _rule_hits=rule_hits, _render=render,
                                 _quality_check=quality, _translate_all=translate_all,
                                 patch_leftovers=patch):
            scan_pipeline._light_quality_check(job, object(), "upright", "ocr", None, 3)
        return job, seen

    def test_light_check_costs_nothing_when_the_rules_find_nothing(self):
        job, seen = self._light_run({}, [])
        self.assertEqual(seen, {"render": [], "check": [], "translate": []})
        self.assertEqual(job.report, {}, "no report, so the gateway sends the usual alert")

    def test_light_check_ignores_cramped_text(self):
        # zh->en pages are nearly always shrunk to fit; a redo cannot fix that.
        job, seen = self._light_run({0: ["译文过挤或字号过小（9.8pt）：债权转让协议"],
                                     1: ["译文过挤或字号过小（5.2pt）：x"]}, [])
        self.assertEqual(seen, {"render": [], "check": [], "translate": []})
        self.assertEqual(job.report, {}, "cramped text alone costs nothing and raises no alert")

    def test_light_check_reviews_only_leftover_pages_and_skips_redo_the_review_rejects(self):
        job, seen = self._light_run({1: ["残留原文：本合同自签订之日起生效"]}, [{}])
        self.assertEqual(seen["check"], [([1], True)], "only the flagged page, review must confirm")
        self.assertEqual(seen["render"], [([0], True, False)], "mono for the review, dual untouched")
        self.assertEqual(seen["translate"], [], "unconfirmed leftovers are not translated again")
        self.assertEqual((job.report["checked"], job.report["redone"], job.report["problems"]), (1, 0, []))

    def test_light_check_redoes_confirmed_pages_with_the_findings(self):
        found = {2: ["残留原文：本合同自签订之日起生效"]}
        job, seen = self._light_run({0: ["译文过挤"], 2: ["残留原文：本合同自签订之日起生效"]}, [dict(found), {}])
        self.assertEqual(seen["check"], [([2], True), ([2], True)], "cramped page 0 is not reviewed")
        self.assertEqual(seen["translate"], [([2], found)])
        self.assertEqual(seen["render"][-1], ([0], True, True), "redo renders the delivered pages too")
        self.assertEqual((job.report["checked"], job.report["redone"], job.report["problems"]), (1, 1, []))

    def test_light_check_redoes_a_page_that_still_fails_once_more(self):
        first = {2: ["残留原文：本合同自签订之日起生效"]}
        second = {2: ["正文未翻译：本合同"]}
        job, seen = self._light_run({2: ["残留原文：本合同自签订之日起生效"]}, [dict(first), dict(second), {}])
        self.assertEqual(seen["translate"], [([2], first), ([2], second)])
        self.assertEqual((job.report["redone"], job.report["problems"]), (1, []))

    def test_light_check_stops_after_two_redos(self):
        job, seen = self._light_run({2: ["残留原文：x"]},
                                    [{2: ["残留原文：x"]}, {2: ["残留原文：x"]}, {2: ["正文未翻译：x"]}])
        self.assertEqual(len(seen["translate"]), 2)
        self.assertEqual([p["page"] for p in job.report["problems"]], [3])

    def test_light_check_does_not_redo_layout_only_findings(self):
        job, seen = self._light_run({2: ["残留原文：x"]}, [{2: ["文字重叠，日期后内容相互覆盖"]}])
        self.assertEqual(seen["translate"], [], "a new translation cannot fix overlapping text")
        self.assertEqual([p["page"] for p in job.report["problems"]], [3])

    def test_light_check_stops_when_a_redo_makes_no_progress(self):
        job, seen = self._light_run({2: ["残留原文：x"]},
                                    [{2: ["正文未翻译：a"]}, {2: ["正文未翻译：a"]}])
        self.assertEqual(len(seen["translate"]), 1, "no second redo when the first changed nothing")
        self.assertEqual([p["page"] for p in job.report["problems"]], [3])

    def test_light_check_patches_skipped_lines_before_reviewing(self):
        job, seen = self._light_run({1: ["残留原文：x"]}, [{}], patched=(1,))
        self.assertEqual(seen["patch"], [1])
        self.assertEqual(seen["render"][0], ([0], True, True), "the patched chunk is rendered again, dual included")
        self.assertEqual(seen["translate"], [], "a patch that satisfies the review needs no page redo")
        self.assertEqual(job.report["patched"], 1)

    def test_light_check_failure_delivers_the_first_translation(self):
        job, seen = self._light_run({0: ["残留原文：x"]}, [], error=scan_pipeline.QuotaExhaustedError("usage limit"))
        self.assertEqual(seen["translate"], [])
        self.assertIn("QuotaExhaustedError", job.report["review_error"])
        self.assertIn("复核未完成，按首轮译文交付", scan_pipeline.format_report(job.report))

    def test_patch_translates_only_the_skipped_lines(self):
        pdf = self._page_pdf(self.root / "patch.pdf", ["First real sentence here", "Another real sentence here"])
        job = self._job("patch1")
        cache = job.workdir / "cache"
        cache.mkdir(parents=True, exist_ok=True)
        (cache / "0001.json").write_text(json.dumps({"groups": [{"ids": [0], "tr": "第一句"}], "keep": []}))
        client, calls = self._model([{"covered": [], "groups": [{"ids": [1], "tr": "第二句"}]}])
        self.assertTrue(scan_pipeline.patch_leftovers(job, client, pdf, pdf, None, 0))
        saved = json.loads((cache / "0001.json").read_text())
        self.assertEqual([g["tr"] for g in saved["groups"]], ["第一句", "第二句"], "the first group is untouched")
        self.assertEqual(len(calls), 1)
        self.assertFalse(scan_pipeline.patch_leftovers(job, client, pdf, pdf, None, 0), "nothing left to patch")

    def test_orphan_pass_sees_the_page(self):
        pdf = self._page_pdf(self.root / "orphan.pdf", ["First real sentence here", "Another real sentence here"])
        client, calls = self._model([{"groups": [{"ids": [0], "tr": "第一句"}], "keep": []},
                                     {"covered": [], "groups": [{"ids": [1], "tr": "第二句"}]}])
        result = scan_pipeline.translate_page(self._job("o1"), client, pdf, pdf, 0)
        self.assertEqual(len(result["groups"]), 2)
        self.assertEqual([c["images"] for c in calls], [1, 1])
        self.assertIn("logo", calls[1]["system"])

    def test_endpoint_refusing_temperature_still_works(self):
        pdf = self._page_pdf(self.root / "temp.pdf", ["Hello world again"])
        job = self._job("o1")
        job.reasoning_efforts = {"GPT-5.6": "medium", "GPT-6": "low"}
        client, calls = self._model([{"groups": [{"ids": [0], "tr": "你好"}], "keep": []}], refuse_temperature=True)
        scan_pipeline.translate_page(job, client, pdf, pdf, 0)
        self.assertIsNone(job.temperature)
        self.assertEqual([c["kwargs"] for c in calls], [{"temperature": 0, "reasoning_effort": "medium"},
                                                       {"reasoning_effort": "medium"}])

    def test_unused_shared_entries_are_pruned(self):
        shared = self.root / scan_worker.SHARED_DIR
        old, fresh = shared / "pages" / "old.json", shared / "pages" / "new.json"
        old.parent.mkdir(parents=True)
        old.write_text("{}")
        fresh.write_text("{}")
        os.utime(old, (0, 0))
        scan_worker.prune(self.root)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists() and shared.exists(), "the shared cache itself must survive pruning")

    def _line(self, words, y0=100, y1=112):
        rect = scan_pipeline.pymupdf.Rect
        boxes = [(t, rect(x0, y0, x1, y1)) for t, x0, x1 in words]
        bbox = rect(boxes[0][1].x0, y0, boxes[-1][1].x1, y1)
        return {"bbox": bbox, "text": " ".join(t for t, _ in boxes), "words": boxes}

    def test_icons_beside_a_label_are_not_covered(self):
        line = self._line([("4", 540, 552), ("Lecture", 557, 597)])
        box, src = scan_pipeline.cover_box(line, "讲座", typical=12)
        self.assertEqual((box.x0, src), (557, "Lecture"))
        # a number the translation repeats is part of the text and gets covered
        line = self._line([("2023", 100, 130), ("Annual", 134, 170), ("Report", 174, 210)])
        # autocorrect-disable  # a model translation without a CJK space
        self.assertEqual(scan_pipeline.cover_box(line, "2023年度报告", typical=12)[0].x0, 100)
        # autocorrect-enable

    def test_numbers_are_covered_when_translation_changes_their_punctuation(self):
        line = self._line([("Singapore", 100, 160), ("189721,", 164, 210)])
        box, _ = scan_pipeline.cover_box(line, "新加坡 189721，新加坡", typical=12)
        self.assertEqual(box, line["bbox"], "the old postcode must not survive beside the translated one")
        line = self._line([("2018,", 100, 130), ("where", 134, 170), ("RBAC", 174, 210)])
        box, _ = scan_pipeline.cover_box(line, "2018 年，RBAC", typical=12)
        self.assertEqual(box.x0, 100)
        # A source-only list number is still preserved.
        line = self._line([("4", 100, 112), ("Lecture", 117, 157)])
        self.assertEqual(scan_pipeline.cover_box(line, "讲座", typical=12)[0].x0, 117)

    def test_citation_tails_and_short_words_survive_ocr_ingestion(self):
        with scan_pipeline.pymupdf.open() as doc:
            page = doc.new_page(width=300, height=300)
            for y, text in ((80, "a"), (110, "2015)."), (140, "2010)) ."), (170, "5"), (200, "ordinary text")):
                page.insert_text((50, y), text, fontsize=12)
            texts = [line["text"] for line in scan_pipeline._page_lines(page)]
        self.assertIn("a", texts)
        self.assertIn("2015).", texts)
        self.assertIn("2010)) .", texts)
        self.assertIn("ordinary text", texts)
        self.assertNotIn("5", texts, "a standalone page number is not a citation fragment")

    def test_dot_leader_noise_is_not_a_backup_text_line(self):
        with scan_pipeline.pymupdf.open() as doc:
            page = doc.new_page(width=600, height=800)
            for x in range(250, 500, 8):
                page.draw_circle((x, 100), 0.6, color=None, fill=(0, 0, 0))
            page.insert_text((175, 200), "ordinary words in a paragraph", fontsize=10)
            leader = {"bbox": scan_pipeline.pymupdf.Rect(245, 94, 505, 106), "text": "awe xerr eernee 69",
                      "words": [("awe", scan_pipeline.pymupdf.Rect(250, 94, 450, 106)),
                                ("69", scan_pipeline.pymupdf.Rect(495, 94, 505, 106))]}
            prose = {"bbox": scan_pipeline.pymupdf.Rect(170, 186, 360, 204), "text": "ordinary words in a paragraph",
                     "words": [("ordinary", scan_pipeline.pymupdf.Rect(175, 186, 220, 204))]}
            self.assertTrue(scan_pipeline._dot_leader(leader, page))
            self.assertFalse(scan_pipeline._dot_leader(prose, page))

    def test_detached_citation_is_attached_only_to_a_translation_with_that_year(self):
        lines = [self._line([("Chinma", 90, 140), ("et", 144, 156), ("al.", 160, 174)], y0=260, y1=272),
                 self._line([("2015).", 90, 125)], y0=276, y1=288),
                 self._line([("2000).", 90, 125)], y0=500, y1=512)]
        result = {"groups": [{"ids": [0], "tr": "（Chinma 等，2015）"}], "keep": []}
        scan_pipeline._attach_citation_fragments(lines, result)
        self.assertEqual(result["groups"][0]["ids"], [0, 1])
        self.assertNotIn(2, result["groups"][0]["ids"], "a distant page number must not be covered")

    def test_detached_year_is_restored_to_an_unfinished_citation(self):
        lines = [self._line([("(Reproduced", 90, 160), ("from", 164, 194), ("Bang", 198, 230),
                             ("et", 234, 246), ("al.", 250, 264), ("(Bang", 268, 310),
                             ("et", 314, 326), ("al.", 330, 344)], y0=260, y1=272),
                 self._line([("2010))", 90, 125), (".", 129, 132)], y0=276, y1=288),
                 self._line([("An", 90, 110), ("ordinary", 114, 170), ("sentence", 174, 230)], y0=300, y1=312),
                 self._line([("2020).", 90, 125)], y0=316, y1=328)]
        result = {"groups": [{"ids": [0], "tr": "（引自 Bang 等（Bang 等"}, {"ids": [2], "tr": "普通句子。"}], "keep": []}
        scan_pipeline._attach_citation_fragments(lines, result)
        self.assertEqual(result["groups"][0]["ids"], [0, 1])
        self.assertEqual(result["groups"][0]["tr"], "（引自 Bang 等（Bang 等 2010））")
        self.assertEqual(result["groups"][1], {"ids": [2], "tr": "普通句子。"})

    def test_tail_citation_year_is_restored_only_to_an_unfinished_translation(self):
        lines = [self._line([("RBAC.", 90, 130), ("(Reproduced", 134, 205), ("from", 209, 239),
                             ("(Hajtó", 243, 290), ("et", 294, 306), ("al.", 310, 324),
                             ("2016))", 328, 375), (".", 379, 382)], y0=260, y1=272)]
        result = {"groups": [{"ids": [0], "tr": "（引自 Hajtó（Hajtó 等"}]}
        scan_pipeline._restore_tail_citations(lines, result)
        self.assertEqual(result["groups"][0]["tr"], "（引自 Hajtó（Hajtó 等 2016））")
        result["groups"][0]["tr"] = "完整句子。"
        scan_pipeline._restore_tail_citations(lines, result)
        self.assertEqual(result["groups"][0]["tr"], "完整句子。")

    def test_english_cleanup_detector_ignores_citations_and_units(self):
        check = scan_pipeline._needs_cleanup
        self.assertTrue(check("全球产量为 741 million tons", "en", "zh"))
        self.assertTrue(check("不 digestible 多糖", "en", "zh"))
        self.assertFalse(check("(Mccaskill and Zhang 1999)", "en", "zh"))
        self.assertFalse(check("BioBran RBAC 45 mg/kg", "en", "zh"))
        self.assertFalse(check("20 亿人", "en", "zh"))

    def test_formula_beside_a_label_is_not_covered(self):
        line = self._line([(">", 192, 214), ("ak", 218, 245), ("-", 249, 266), ("Term", 270, 305),
                           ("(general", 309, 357), ("term)", 361, 398)], y0=166, y1=196)
        box, src = scan_pipeline.cover_box(line, "项（通项）", typical=12)
        self.assertEqual((box.x0, src), (270, "Term (general term)"))

    def test_ordinary_sentences_are_covered_whole(self):
        for words, tr in (([("I", 100, 104), ("agree", 108, 140), ("today", 144, 180)], "我今天同意"),
                          ([("A", 100, 108), ("function", 112, 160), ("maps", 164, 190)], "函数映射")):
            line = self._line(words, y0=100, y1=130)  # tall heading: still no symbol, keep it whole
            self.assertEqual(scan_pipeline.cover_box(line, tr, typical=12)[0], line["bbox"])

    def test_badge_cover_takes_the_badge_colour(self):
        doc = scan_pipeline.pymupdf.open()
        page = doc.new_page(width=200, height=100)
        badge = scan_pipeline.pymupdf.Rect(50, 40, 120, 56)  # blue button on a white page
        page.draw_rect(badge, color=None, fill=(0.2, 0.4, 0.8))
        page.insert_text((60, 52), "Lecture", fontsize=10, color=(1, 1, 1))
        pix = page.get_pixmap(dpi=scan_pipeline.DPI)
        bg, fg = scan_pipeline._colours(pix, scan_pipeline.pymupdf.Rect(58, 43, 100, 54))
        self.assertLess(bg[0], 0.4, f"cover must be the badge blue, got {bg}")
        self.assertGreater(min(fg), 0.8, f"text must stay white, got {fg}")
        plain = doc.new_page(width=200, height=100)
        plain.insert_text((60, 52), "Lecture", fontsize=10)
        bg, fg = scan_pipeline._colours(plain.get_pixmap(dpi=scan_pipeline.DPI),
                                        scan_pipeline.pymupdf.Rect(58, 43, 100, 54))
        self.assertGreater(min(bg), 0.9)
        self.assertLess(max(fg), 0.3)

    @staticmethod
    def _image_pdf(path, width_px, page_w, page_h, text=""):
        pymupdf = scan_pipeline.pymupdf
        height_px = round(width_px * page_h / page_w)
        pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, width_px, height_px), False)
        for y in range(0, height_px, 3):  # noisy rows, so lossless compression cannot shrink it
            pix.set_rect(pymupdf.IRect(0, y, width_px, y + 1), ((y * 37) % 256, (y * 11) % 256, (y * 5) % 256))
        with pymupdf.open() as doc:
            page = doc.new_page(width=page_w, height=page_h)
            page.insert_image(page.rect, stream=pix.tobytes("png"))
            if text:
                page.insert_text((20, 40), text, fontsize=12)
            doc.save(path)

    def _merged_image(self, source_px, ocr_px):
        """Merge a 400-ish dpi OCR page for a source scanned at source_px across 4 in."""
        source, part, dest = self.root / "source.pdf", self.root / "dual_0000.pdf", self.root / "result-dual.pdf"
        self._image_pdf(source, source_px, 288, 162)
        self._image_pdf(part, ocr_px, 288, 162, "translation")
        scan_pipeline._merge([part], dest, scan_pipeline.source_dpi(source))
        with scan_pipeline.pymupdf.open(dest) as out:
            xref, width = out[0].get_images(full=True)[0][:3:2]
            self.assertEqual(out.extract_image(xref)["ext"], "jpeg")
            self.assertIn("translation", out[0].get_text())
        self.assertLess(dest.stat().st_size, part.stat().st_size / 2)
        return width

    def test_delivered_pdf_shrinks_the_ocr_images_of_a_low_res_scan(self):
        # A 71 dpi scan comes back from ocrmypdf as a lossless 400 dpi image per page; it
        # is scaled to the scan's resolution plus 25%, never to a multiple of it.
        width = self._merged_image(284, 1600)
        self.assertEqual(width, round(1600 * 88 / 400))  # 400 -> 88 dpi
        self.assertGreaterEqual(width, 284)  # never fewer pixels than the customer's scan

    def test_delivered_pdf_keeps_the_resolution_of_a_sharp_scan(self):
        # A 300 dpi scan stays at 300 dpi; only the lossless image becomes a JPEG.
        self.assertEqual(self._merged_image(1200, 1200), 1200)

    def test_source_dpi_reads_the_sharpest_page_within_range(self):
        path = self.root / "s.pdf"
        for px, want in ((284, 88), (800, 250), (2400, 300)):  # 71, 200, 600 dpi
            self._image_pdf(path, px, 288, 162)
            self.assertEqual(scan_pipeline.source_dpi(path), want, px)
        with scan_pipeline.pymupdf.open() as doc:  # vector pages: OCR rasterizes them sharp
            doc.new_page().insert_text((72, 72), "text")
            doc.save(path)
        self.assertEqual(scan_pipeline.source_dpi(path), 300)

    @staticmethod
    def _long_page(path, blocks=10):
        """A 400 x 6000 pt page: text blocks 600 pt apart with blank gaps between."""
        pymupdf = scan_pipeline.pymupdf
        with pymupdf.open() as doc:
            page = doc.new_page(width=400, height=600 * blocks)
            for b in range(blocks):
                for k in range(8):  # each block is 8 lines, y = 600b + 100 .. 380
                    page.insert_text((30, 600 * b + 100 + 40 * k), f"block {b} line {k} " * 3, fontsize=14)
            doc.save(path)

    def test_ordinary_pages_are_not_tiled(self):
        pymupdf = scan_pipeline.pymupdf
        with pymupdf.open() as doc:
            for w, h in ((595, 842), (842, 595), (400, 950)):
                self.assertEqual(scan_pipeline.tile_cuts(doc.new_page(width=w, height=h)), [], (w, h))

    def test_long_page_is_cut_in_the_gaps_between_text(self):
        path = self.root / "long.pdf"
        self._long_page(path)
        with scan_pipeline.pymupdf.open(path) as doc:
            cuts = scan_pipeline.tile_cuts(doc[0])
        self.assertGreater(len(cuts), 5)
        for cut in cuts:  # text sits at 600b + 85 .. 385; the rest is blank
            self.assertFalse(85 <= cut % 600 <= 385, cut)
            self.assertLessEqual(cut - (cuts[cuts.index(cut) - 1] if cuts.index(cut) else 0),
                                 1.25 * scan_pipeline.TILE_RATIO * 400 + 1)

    def test_tiles_are_stitched_back_into_the_original_page(self):
        pymupdf = scan_pipeline.pymupdf
        source = self.root / "long.pdf"
        self._long_page(source)
        job = scan_pipeline.Job(source=source, workdir=self.root)
        layout = scan_pipeline.split_long_pages(job)
        with pymupdf.open(self.root / "tiles.pdf") as tiles:
            self.assertEqual(tiles.page_count, len(layout))
            self.assertTrue(all(abs(t.rect.height - (y1 - y0)) < 0.5 for t, (_, y0, y1) in zip(tiles, layout, strict=True)))
            # A dual result: each tile page twice as wide, as _render_chunk builds it.
            dual = pymupdf.open()
            for t in tiles:
                page = dual.new_page(width=t.rect.width * 2, height=t.rect.height)
                page.show_pdf_page(pymupdf.Rect(0, 0, t.rect.width, t.rect.height), tiles, t.number)
                page.show_pdf_page(pymupdf.Rect(t.rect.width, 0, t.rect.width * 2, t.rect.height), tiles, t.number)
            dest = self.root / "result-dual.pdf"
            dual.save(dest)
        scan_pipeline.stitch_tiles(dest, layout)
        with pymupdf.open(dest) as out:
            self.assertEqual(out.page_count, 1)
            self.assertEqual((round(out[0].rect.width), round(out[0].rect.height)), (800, 6000))
            hit = out[0].search_for("block 7 line 3")
            self.assertTrue(hit)
            self.assertAlmostEqual(hit[0].y1, 600 * 7 + 100 + 40 * 3, delta=6)  # back in place

    def test_pause_seconds_reads_reset_time(self):
        later = (datetime.datetime.now() + datetime.timedelta(minutes=30)).strftime("%H:%M")
        seconds = scan_worker.pause_seconds(f"not asked again before {later} UTC+8")
        self.assertTrue(25 * 60 < seconds <= 32 * 60, seconds)
        self.assertEqual(scan_worker.pause_seconds("no time given"), 900)

    def test_content_rect_finds_one_screenshot_on_an_otherwise_blank_page(self):
        doc = scan_pipeline.pymupdf.open()
        page = doc.new_page(width=612, height=792)
        page.draw_rect(scan_pipeline.pymupdf.Rect(100, 50, 500, 200), color=None, fill=(0.5, 0.5, 0.5))
        rect = scan_pipeline._content_rect(page)
        self.assertAlmostEqual(rect.x0, 100, delta=4)
        self.assertAlmostEqual(rect.y0, 50, delta=4)
        self.assertAlmostEqual(rect.x1, 500, delta=4)
        self.assertAlmostEqual(rect.y1, 200, delta=4)

    def test_blank_page_lines_are_read_from_the_side_file(self):
        work = self.root / "blank"
        work.mkdir()
        doc = scan_pipeline.pymupdf.open()
        doc.new_page(width=612, height=792)  # Apple OCR left this page empty
        path = work / "ocr.pdf"
        doc.save(path)
        scan_pipeline.write_atomic(work / "blank-lines.json", json.dumps({
            "0": [{"bbox": [50, 30, 300, 46], "text": "确认解绑", "words": [["确认", [50, 30, 90, 46]]]}]}))
        lines = scan_pipeline.ocr_lines(scan_pipeline.pymupdf.open(path)[0])
        self.assertEqual([l["text"] for l in lines], ["确认解绑"])
        self.assertEqual(lines[0]["bbox"], scan_pipeline.pymupdf.Rect(50, 30, 300, 46))
        self.assertEqual(lines[0]["words"], [("确认", scan_pipeline.pymupdf.Rect(50, 30, 90, 46))])

    def test_reocr_blank_moves_crop_lines_back_onto_the_page(self):
        doc = scan_pipeline.pymupdf.open()
        for top in (50, 300):  # two pages, each one small block on white
            page = doc.new_page(width=612, height=792)
            page.draw_rect(scan_pipeline.pymupdf.Rect(100, top, 500, top + 150), color=None, fill=(0.5, 0.5, 0.5))
        full = doc.new_page(width=612, height=792)  # content everywhere: re-OCR would not help
        full.draw_rect(full.rect, color=None, fill=(0.5, 0.5, 0.5))
        runs = []

        def fake_ocr(job, src, dest, rotate=False):  # noqa: ARG001 - mirrors run_ocr
            crops = scan_pipeline.pymupdf.open(src)
            runs.append(len(crops))
            for n, crop in enumerate(crops):
                crop.insert_text((10, 20), f"Confirm unlink {n}", fontname="helv", fontsize=12)
            crops.save(dest)

        job = self._job("crop")
        with mock.patch.object(scan_pipeline, "run_ocr", side_effect=fake_ocr):
            found = scan_pipeline._reocr_blank(job, doc, [0, 1, 2])
        self.assertEqual(runs, [2], "both cropped pages in one OCR run; the full page skipped")
        self.assertEqual(sorted(found), ["0", "1"])
        for key, top in (("0", 50), ("1", 300)):
            line = found[key][0]
            self.assertEqual(line["text"], f"Confirm unlink {key}")
            self.assertTrue(100 < line["bbox"][0] < 140, line["bbox"])
            self.assertTrue(top < line["bbox"][1] < top + 45, line["bbox"])

    def test_failed_crop_ocr_leaves_pages_as_they_were(self):
        doc = scan_pipeline.pymupdf.open()
        page = doc.new_page(width=612, height=792)
        page.draw_rect(scan_pipeline.pymupdf.Rect(100, 50, 500, 200), color=None, fill=(0.5, 0.5, 0.5))
        with mock.patch.object(scan_pipeline, "run_ocr", side_effect=RuntimeError("OCR failed")):
            self.assertEqual(scan_pipeline._reocr_blank(self._job("fail"), doc, [0]), {})

    def test_quota_errors_are_recognized(self):
        class RateLimitedError(Exception):
            status_code = 429

        self.assertTrue(scan_pipeline._quota_error(RateLimitedError("x")))
        self.assertTrue(scan_pipeline._quota_error(Exception("The usage limit has been reached")))
        self.assertFalse(scan_pipeline._quota_error(Exception("connection reset")))

    def test_vertical_text_fills_columns_right_to_left(self):
        Rect = scan_pipeline.pymupdf.Rect  # noqa: N806 - reads like the class
        columns = [Rect(300, 100, 312, 180), Rect(285, 100, 297, 170)]  # two manga columns
        fs, placed = scan_pipeline.vertical_layout(columns[0] | columns[1], columns, "我不太明白，为什么？")
        self.assertAlmostEqual(fs, 0.95 * 12, delta=0.01)  # sized by column width, not squeezed
        self.assertEqual("".join(c for c, _, _ in placed), "我不太明白︐为什么︖")  # vertical punctuation
        xs = sorted({round(x) for _, x, _ in placed}, reverse=True)
        self.assertEqual(len(xs), 2)
        self.assertEqual([round(x) for _, x, _ in placed[:2]], [xs[0], xs[0]])  # first column is the right one
        self.assertLess(placed[1][2] - placed[0][2], 1.2 * fs)  # characters go down the column
        self.assertTrue(all(100 <= top <= 180 for _, _, top in placed))

    def test_long_vertical_translation_runs_into_extra_columns_not_tiny_text(self):
        column = scan_pipeline.pymupdf.Rect(100, 100, 111, 143)
        fs, placed = scan_pipeline.vertical_layout(column, [column], "……勇利？你怎么了？")
        self.assertGreaterEqual(fs, 0.8 * 0.95 * 11)
        self.assertGreater(len({round(x) for _, x, _ in placed}), 1)

    def test_horizontal_render_clips_padding_at_columns_and_rows(self):
        pdf = scan_pipeline.pymupdf
        if not (scan_pipeline.FONT_DIR / "SourceHanSansCN-Regular.ttf").exists():
            self.skipTest("Source Han fonts not installed")
        with pdf.open() as doc:
            doc.new_page(width=400, height=400)
            lines = [{"bbox": pdf.Rect(*box), "text": "A full line of source text", "words": []} for box in
                     [(20, 30, 180, 44), (187, 30, 350, 44), (20, 46, 180, 60)]]
            translations = ["左栏文字" * 12, "右栏文字" * 10, "下一段文字" * 9]
            result = {"groups": [{"ids": [n], "tr": text} for n, text in enumerate(translations)]}
            archive = pdf.Archive(str(scan_pipeline.FONT_DIR))
            rendered, info = scan_pipeline.render_translation(doc, 0, lines, result, archive, "SourceHanSansCN")
            with rendered:
                self.assertTrue(all(item["fs"] > 0 for item in info))
                traces = rendered[0].get_texttrace()
                for prefix, allowed in (("左", pdf.Rect(0, 0, 183.5, 45)),
                                        ("右", pdf.Rect(183.5, 0, 400, 80)),
                                        ("下", pdf.Rect(0, 45, 183.5, 80))):
                    glyphs = [char for trace in traces for char in trace["chars"] if chr(char[0]) == prefix]
                    self.assertTrue(glyphs)
                    self.assertTrue(all(allowed.contains(pdf.Rect(char[3])) for char in glyphs), prefix)

    def test_source_cover_is_not_clipped_to_a_narrow_translation_frame(self):
        pdf = scan_pipeline.pymupdf
        if not (scan_pipeline.FONT_DIR / "SourceHanSansCN-Regular.ttf").exists():
            self.skipTest("Source Han fonts not installed")
        with pdf.open() as doc:
            doc.new_page(width=400, height=400)
            source = pdf.Rect(20, 30, 180, 44)
            lines = [{"bbox": source, "text": "A full line of source text", "words": []}]
            result = {"groups": [{"ids": [0], "tr": "译文"}]}
            archive = pdf.Archive(str(scan_pipeline.FONT_DIR))
            covered, original = [], pdf.Page.draw_rect

            def record(page, rect, *args, **kwargs):
                covered.append(pdf.Rect(rect))
                return original(page, rect, *args, **kwargs)

            with mock.patch.object(scan_pipeline, "_text_frame", return_value=pdf.Rect(20, 30, 100, 44)), \
                    mock.patch.object(pdf.Page, "draw_rect", record):
                out, _ = scan_pipeline.render_translation(doc, 0, lines, result, archive, "SourceHanSansCN")
                out.close()
        self.assertTrue(any(box.contains(source) for box in covered),
                        "a narrow text frame must not leave the right half of the source line visible")

    def test_both_paragraphs_render_after_removing_crossing_ocr_box(self):
        if not (scan_pipeline.FONT_DIR / "SourceHanSansCN-Regular.ttf").exists():
            self.skipTest("Source Han fonts not installed")
        rectangle = scan_pipeline.pymupdf.Rect
        rows = [{"bbox": rectangle(40, top, 350, top + 12), "text": "Ordinary paragraph text"}
                for top in (40, 54, 68, 82)]
        phantom = {"bbox": rectangle(220, 40, 350, 94), "text": "a number of judge As sum-"}
        result = {"groups": [{"ids": [0, 1], "tr": "第一段正文"}, {"ids": [2, 3], "tr": "第二段正文"}]}
        archive = scan_pipeline.pymupdf.Archive(str(scan_pipeline.FONT_DIR))
        with scan_pipeline.pymupdf.open() as doc:
            doc.new_page(width=400, height=200)
            lines = scan_pipeline._drop_ocr_artifacts([*rows, phantom])
            rendered, info = scan_pipeline.render_translation(doc, 0, lines, result, archive, "SourceHanSansCN")
            with rendered:
                self.assertEqual(len(info), 2)
                for group in result["groups"]:
                    self.assertIn(group["tr"], rendered[0].get_text())

    def test_vertical_groups_are_written_as_columns(self):
        if not (scan_pipeline.FONT_DIR / "SourceHanSansCN-Regular.ttf").exists():
            self.skipTest("Source Han fonts not installed")
        Rect = scan_pipeline.pymupdf.Rect  # noqa: N806 - reads like the class
        doc = scan_pipeline.pymupdf.open()
        doc.new_page(width=400, height=400)
        lines = [{"bbox": Rect(300, 100, 312, 190), "text": "ユウリの照れる", "words": []},
                 {"bbox": Rect(285, 100, 297, 180), "text": "ポイントって", "words": []},
                 {"bbox": Rect(40, 40, 200, 52), "text": "横書きの説明文です", "words": []}]
        result = {"groups": [{"ids": [0, 1], "tr": "我不太明白勇利害羞的点"},
                             {"ids": [2], "tr": "横排说明文字"}]}
        archive = scan_pipeline.pymupdf.Archive(str(scan_pipeline.FONT_DIR))
        out, info = scan_pipeline.render_translation(doc, 0, lines, result, archive, "SourceHanSansCN")
        self.assertGreater(info[0]["fs"], 10)  # was ~1pt: squeezed horizontally into the columns
        self.assertGreater(info[1]["fs"], 10)
        chars = [s for b in out[0].get_text("dict")["blocks"] for l in b.get("lines", []) for s in l["spans"]
                 if s["text"].strip() and s["bbox"][0] > 250]
        self.assertGreaterEqual(len(chars), 10)
        self.assertTrue(all(s["bbox"][2] - s["bbox"][0] < 15 for s in chars), "one character per row")
        self.assertIn("横排说明文字", out[0].get_text())


class FirstJsonObjectTest(unittest.TestCase):
    def test_trailing_text_and_repeated_object_are_ignored(self):
        parse = scan_pipeline._first_json_object
        self.assertEqual(parse('{"groups": [1]}'), {"groups": [1]})
        self.assertEqual(parse('{"groups": [1]}\n{"groups": [2]}'), {"groups": [1]})
        self.assertEqual(parse('{"groups": [1]}\n以上是翻译结果'), {"groups": [1]})
        with self.assertRaises(json.JSONDecodeError):
            parse('{"groups": [')


class GutterSplitTest(unittest.TestCase):
    """Apple OCR joins the first lines of two narrow-gutter columns into one wide line."""

    @staticmethod
    def line(x0, x1, y, text):
        rect = scan_pipeline.pymupdf.Rect(x0, y, x1, y + 10)
        words = [(w, scan_pipeline.pymupdf.Rect(rect.x0 + i * 20, y, rect.x0 + i * 20 + 15, y + 10))
                 for i, w in enumerate(text.split())]
        return {"bbox": rect, "text": text, "words": words}

    def page(self):
        lines = [self.line(40, 237, 100 + 12 * n, "aaa bbb ccc dddd eeee ffff gggg hhh iii jjj") for n in range(6)]
        lines += [self.line(246, 440, 100 + 12 * n, "aaa bbb ccc dddd eeee ffff gggg hhh iii jjj") for n in range(6)]
        return lines

    def test_merged_first_line_is_cut_at_the_gutter(self):
        merged = self.line(40, 440, 60, "l1 l2 l3 l4 l5 l6 l7 l8 l9 l10")
        merged["words"] = [(f"l{i}", scan_pipeline.pymupdf.Rect(40 + i * 20, 60, 55 + i * 20, 70)) for i in range(1, 6)] + [
            (f"r{i}", scan_pipeline.pymupdf.Rect(246 + i * 20, 60, 261 + i * 20, 70)) for i in range(5)]
        merged["text"] = " ".join(w for w, _ in merged["words"])
        out = scan_pipeline._split_at_gutter(self.page() + [merged])
        self.assertEqual(len(out), 14)
        left, right = out[-2], out[-1]
        self.assertEqual(left["text"], "l1 l2 l3 l4 l5")
        self.assertEqual(right["text"], "r0 r1 r2 r3 r4")
        self.assertLess(left["bbox"].x1, 237 + 1)
        self.assertGreaterEqual(right["bbox"].x0, 246)

    def test_pieces_of_one_line_on_the_same_side_are_rejoined(self):
        left = [self.line(40, 237, 100 + 12 * n, "aaa bbb ccc dddd eeee ffff gggg hhh iii jjj") for n in range(6)]
        right = [self.line(246, 440, 100 + 12 * n, "aaa bbb ccc dddd eeee ffff gggg hhh iii jjj") for n in range(6)]
        head = self.line(40, 180, 200, "dimension is a major problem.")
        tail = self.line(190, 230, 200, "Is noun")
        out = scan_pipeline._join_row_fragments([*left, *right, head, tail], 241)
        self.assertEqual(len(out), 13)
        self.assertEqual(out[-1]["text"], "dimension is a major problem. Is noun")
        self.assertEqual(len(scan_pipeline._join_row_fragments([*left, *right], 241)), 12)

    def test_pieces_across_the_gutter_stay_apart(self):
        left = [self.line(40, 237, 100 + 12 * n, "aaa bbb ccc dddd eeee ffff gggg hhh iii jjj") for n in range(8)]
        right = [self.line(246, 440, 100 + 12 * n, "aaa bbb ccc dddd eeee ffff gggg hhh iii jjj") for n in range(8)]
        self.assertEqual(len(scan_pipeline._join_row_fragments([*left, *right], 241)), 16)

    def test_single_column_page_is_left_alone(self):
        lines = [self.line(40, 440, 100 + 12 * n, "aaa bbb ccc dddd eeee") for n in range(10)]
        self.assertIsNone(scan_pipeline._gutter(lines))
        self.assertEqual(scan_pipeline._split_at_gutter(lines), lines)


class NormalizeTechnicalTest(unittest.TestCase):
    """OCR misreads that change a drawing's part sizes and standard numbers."""

    def check(self, source, expected):
        self.assertEqual(scan_pipeline.normalize_technical(source), expected)

    def test_standard_number_keeps_its_t(self):
        self.check("1.NB/147003.1-2022", "1.NB/T47003.1-2022")
        self.check("NB/1 47003.2-2022", "NB/T 47003.2-2022")
        self.check("HG/120592-2009", "HG/T20592-2009")

    def test_standard_numbers_already_right_are_untouched(self):
        for text in ("NB/T 47003.1-2022", "HG/T 20592-2009", "GB/T 14976-2012", "GB/12345", "JB/T4730.1-2005"):
            self.check(text, text)

    def test_pipe_size_diameter_sign_read_as_digit(self):
        self.check("Pipe 048X4", "Pipe ⌀48×4")
        self.check("Pipe 8219x6.5", "Pipe ⌀219×6.5")
        self.check("管 8219x6.5", "管 ⌀219×6.5")
        # autocorrect-disable  # OCR output has no space between 管 and the size
        self.check("管8273X6.5", "管⌀273×6.5")
        # autocorrect-enable

    def test_diameter_letters_and_times_signs(self):
        self.check("Φ4600", "⌀4600")
        self.check("Ø48x4", "⌀48×4")
        self.check("Bolt M20X80", "Bolt M20×80")
        self.check("螺栓 M16*60", "螺栓 M16×60")

    def test_ordinary_text_and_numbers_are_untouched(self):
        for text in ("Pipe assembly", "Level gauge takeover", "Nut M16", "L=2114", "2400", "50 x 4 steel",
                     "tee 800x600", "WORKING FLUID", "DN4600×6500", "1:30", "ACF"):
            self.check(text, text)

    def test_ocr_lines_are_cleaned_before_translation(self):
        doc = scan_pipeline.pymupdf.open()
        page = doc.new_page(width=300, height=200)
        page.insert_text((20, 40), "NB/147003.1-2022 Atmospheric pressure vessels", fontsize=10)
        page.insert_text((20, 80), "Pipe 048X4 Spare", fontsize=10)
        texts = [line["text"] for line in scan_pipeline.ocr_lines(page)]
        self.assertTrue(any(t.startswith("NB/T47003.1-2022") for t in texts), texts)
        self.assertTrue(any(t.startswith("Pipe ⌀48×4") for t in texts), texts)

    def _pages(self, apple: list[tuple[int, str]], tess: list[tuple[int, str]]):
        pages = []
        for rows in (apple, tess):
            doc = scan_pipeline.pymupdf.open()
            page = doc.new_page(width=400, height=300)
            for y, text in rows:
                page.insert_text((40, y), text, fontsize=10)
            pages.append((doc, page))
        return pages[0], pages[1]

    def test_one_word_paragraph_tail_dropped_by_apple_ocr_is_added(self):
        body = [(40 + 12 * n, f"Line {n} of the paragraph text here") for n in range(6)]
        (_a, apple), (_t, tess) = self._pages(body, body + [(40 + 12 * 6, "Products.")])
        texts = [l["text"] for l in scan_pipeline.ocr_lines(apple, tess)]
        self.assertIn("Products.", texts)

    def test_lone_word_away_from_any_paragraph_is_not_added(self):
        body = [(40 + 12 * n, f"Line {n} of the paragraph text here") for n in range(6)]
        (_a, apple), (_t, tess) = self._pages(body, body + [(250, "Products.")])
        texts = [l["text"] for l in scan_pipeline.ocr_lines(apple, tess)]
        self.assertNotIn("Products.", texts)

    def test_acronym_dropped_letter_follows_tesseract(self):
        apple = [(40, "Notify PLK thereof in writing"), (60, "PLHK shall be entitled"), (80, "PLHK agrees")]
        tess = [(40, "Notify PLHK thereof in writing"), (60, "PLHK shall be entitled"), (80, "PLHK agrees")]
        (_a, a), (_t, t) = self._pages(apple, tess)
        texts = [l["text"] for l in scan_pipeline.ocr_lines(a, t)]
        self.assertEqual(texts[0], "Notify PLHK thereof in writing")

    def test_acronym_tesseract_also_reads_is_left_alone(self):
        rows = [(40, "The PCB unit"), (60, "PCBA layout"), (80, "PCBA stock")]
        (_a, a), (_t, t) = self._pages(rows, rows)
        self.assertEqual(scan_pipeline.ocr_lines(a, t)[0]["text"], "The PCB unit")

    def test_tesseract_row_is_split_at_table_borders(self):
        Rect = scan_pipeline.pymupdf.Rect  # noqa: N806 - reads like the class
        row = {"bbox": Rect(688, 175, 802, 184), "text": "A | SHELL | RT-10% |NB/T47013. 2-2015|",
               "words": [("A", Rect(688, 175, 693, 184)), ("|", Rect(695, 175, 697, 184)),
                         ("SHELL", Rect(700, 175, 724, 184)), ("|", Rect(726, 175, 728, 184)),
                         ("RT-10%", Rect(730, 175, 752, 184)), ("|NB/T47013.", Rect(754, 175, 785, 184)),
                         ("2-2015|", Rect(786, 175, 802, 184))]}
        cells = scan_pipeline._split_cells(row)
        self.assertEqual([c["text"] for c in cells], ["A", "SHELL", "RT-10%", "NB/T47013. 2-2015"])
        self.assertEqual(cells[3]["bbox"], Rect(754, 175, 802, 184))
        plain = {"bbox": Rect(0, 0, 50, 10), "text": "no borders", "words": [("no", Rect(0, 0, 20, 10))]}
        self.assertEqual(scan_pipeline._split_cells(plain), [plain])

    def test_tesseract_lines_are_trimmed_to_the_height_of_apples(self):
        Rect = scan_pipeline.pymupdf.Rect  # noqa: N806 - reads like the class
        tall = {"bbox": Rect(100, 130, 160, 140), "text": "DESIGN TEMPERATURE", "words": []}
        trimmed = scan_pipeline._fit_height(tall, 4.3)
        self.assertAlmostEqual(trimmed["bbox"].height, 1.25 * 4.3, places=3)
        self.assertAlmostEqual((trimmed["bbox"].y0 + trimmed["bbox"].y1) / 2, 135, places=3)  # same centre
        self.assertEqual((trimmed["bbox"].x0, trimmed["bbox"].x1), (100, 160))
        short = {"bbox": Rect(100, 130, 160, 135), "text": "ok", "words": []}
        self.assertIs(scan_pipeline._fit_height(short, 4.3), short)

    def test_taller_tesseract_box_on_the_same_line_is_a_duplicate(self):
        Rect = scan_pipeline.pymupdf.Rect  # noqa: N806 - reads like the class
        apple = Rect(568.3, 137.4, 615.0, 144.5)
        tess = Rect(571.3, 131.9, 615.9, 139.9)  # same label, but 8pt tall and higher
        self.assertTrue(scan_pipeline._overlaps(tess, apple))
        self.assertFalse(scan_pipeline._overlaps(Rect(571, 152, 615, 160), apple), "the next row is not a duplicate")
        self.assertFalse(scan_pipeline._overlaps(Rect(660, 133, 700, 141), apple), "another column is not either")

    def test_backup_ocr_does_not_turn_an_apple_filtered_annotation_into_gibberish_lines(self):
        body = [(40 + 12 * n, f"Line {n} of the paragraph text here") for n in range(6)]
        annotation = (40 + 12 * 6, "a b c d e f g h i j k l")
        gibberish = (40 + 12 * 6, "THe, IOS 62 HARI SIME: IZRIRETAD BASRA")
        (_a, apple), (_t, tess) = self._pages(body + [annotation], body + [gibberish])
        texts = [l["text"] for l in scan_pipeline.ocr_lines(apple, tess)]
        self.assertIn("Line 0 of the paragraph text here", texts)
        self.assertFalse(any("IZRIRETAD" in t for t in texts), texts)

    def test_number_only_apple_line_allows_backup_body(self):
        body = [(40 + 16 * index, "Normal body text") for index in range(6)]
        sentence = "8. In particular, the ICJ read into them"
        (_, apple), (_, backup) = self._pages(body + [(136, "8.")], body + [(136, sentence)])
        self.assertIn(sentence, [line["text"] for line in scan_pipeline.ocr_lines(apple, backup)])

    def test_tall_text_survives_same_row_fragments_and_special_layouts(self):
        rectangle = scan_pipeline.pymupdf.Rect
        rows = [{"bbox": rectangle(30, top, 300, top + 10), "text": "Body text"} for top in (40, 60, 90, 110)]
        for text, box in [("竖排文字", rectangle(40, 35, 50, 75)), ("E = mc²", rectangle(40, 35, 150, 75)),
                          ("Large heading", rectangle(30, 32, 300, 52))]:
            candidate = {"text": text, "bbox": box}
            fragment = {"text": "Part", "bbox": rectangle(80, 40, 110, 50)}
            self.assertIn(candidate, scan_pipeline._drop_ocr_artifacts([*rows, fragment, candidate]))

    def test_tall_apple_ocr_line_across_several_rows_is_dropped(self):
        Rect = scan_pipeline.pymupdf.Rect  # noqa: N806 - reads like the class
        body = [{"bbox": Rect(50, 70 + 14 * n, 500, 82 + 14 * n), "text": f"Row {n}"} for n in range(4)]
        phantom = {"bbox": Rect(350, 68, 500, 120), "text": "« a number of judge As sum-"}
        kept = scan_pipeline._drop_ocr_artifacts(body + [phantom])
        self.assertEqual([l["text"] for l in kept], [l["text"] for l in body])
        heading = {"bbox": Rect(50, 150, 300, 171), "text": "A large heading on its own"}
        self.assertIn(heading, scan_pipeline._drop_ocr_artifacts(body + [heading]))


if __name__ == "__main__":
    unittest.main()
