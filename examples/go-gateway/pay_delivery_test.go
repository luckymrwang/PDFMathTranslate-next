package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

func paidOrderFixture(t *testing.T, s *Server, id, taskID string, attempts int) PayOrder {
	t.Helper()
	path := filepath.Join(s.pay.store.dir, "uploads", id+".pdf")
	content := []byte("%PDF-1.4 test")
	if err := os.WriteFile(path, content, 0600); err != nil {
		t.Fatal(err)
	}
	sum := sha256.Sum256(content)
	order := PayOrder{ID: id, OpenID: "owner", State: "submitted", Engine: "Bing", LangIn: "en", LangOut: "zh",
		FilePath: path, FileHash: hex.EncodeToString(sum[:]), Name: "a.pdf", TaskID: taskID, Attempts: attempts}
	if err := s.pay.store.add(order); err != nil {
		t.Fatal(err)
	}
	s.tasks.set(taskID, "owner")
	return order
}

func TestPaidResultSurvivesWorkerLoss(t *testing.T) {
	s := testPayServer(t)
	var mu sync.Mutex
	var keys []string
	python := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodPost && r.URL.Path == "/v1/translate":
			_, _ = io.Copy(io.Discard, r.Body)
			mu.Lock()
			keys = append(keys, r.Header.Get("X-Idempotency-Key"))
			mu.Unlock()
			writeJSON(w, 200, map[string]string{"id": "task-2"})
		case r.URL.Path == "/v1/translate/task-2" && r.Method == http.MethodGet:
			writeJSON(w, 200, map[string]any{"state": "finished"})
		case r.URL.Path == "/v1/translate/task-2/mono":
			_, _ = io.WriteString(w, "%PDF-mono")
		default:
			// task-1 was lost by a worker restart; dual output is disabled.
			http.NotFound(w, r)
		}
	}))
	s.pdf2zh = NewPdf2zhClient(python.URL)
	order := paidOrderFixture(t, s, "Tpaid1", "task-1", 0)

	if err := s.advancePaidOrder(context.Background(), order.ID, true); err != nil {
		t.Fatal(err)
	}
	queued, _ := s.pay.store.get(order.ID)
	if queued.Delivery != "" || queued.TaskID != "task-1" || queued.Attempts != 1 ||
		queued.RetryCount != 1 || queued.RetryAt <= time.Now().Unix() || len(keys) != 0 {
		t.Fatalf("lost task was not durably queued: %+v %v", queued, keys)
	}
	if err := s.pay.store.update(order.ID, func(o *PayOrder) error {
		o.RetryAt = time.Now().Add(-time.Second).Unix()
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	if err := s.advancePaidOrder(context.Background(), order.ID, true); err != nil {
		t.Fatal(err)
	}
	retried, _ := s.pay.store.get(order.ID)
	if retried.TaskID != "task-2" || retried.Attempts != 1 || retried.RetryAt != 0 ||
		len(keys) != 1 || keys[0] != "virtualpay:Tpaid1:1" {
		t.Fatalf("lost task not resubmitted under a new key: %+v %v", retried, keys)
	}
	if len(retried.TaskHistory) != 1 || retried.TaskHistory[0] != "task-1" {
		t.Fatalf("previous task id not kept for polling: %v", retried.TaskHistory)
	}
	if err := s.advancePaidOrder(context.Background(), order.ID, true); err != nil {
		t.Fatal(err)
	}
	python.Close()

	if err := s.pay.store.db.Close(); err != nil {
		t.Fatal(err)
	}
	reloaded, err := openOrderStore(s.pay.store.dir)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { reloaded.db.Close() })
	s.pay.store = reloaded
	s.pay.referrals = &ReferralStore{db: reloaded.db}
	done, _ := reloaded.get(order.ID)
	if done.Delivery != "archived" || done.MonoFile == "" || done.DualFile != "" {
		t.Fatalf("result not durably archived: %+v", done)
	}

	// The worker is gone; both the old and new task ids are served from the archive.
	w := httptest.NewRecorder()
	s.handleTranslateTask(w, ownRequest("GET", "/api/translate/task-1", "owner", nil))
	var status map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &status)
	if w.Code != 200 || status["state"] != "finished" || status["mono_url"] == nil {
		t.Fatalf("archived status not served: %d %s", w.Code, w.Body.String())
	}
	w = httptest.NewRecorder()
	s.handleTranslateTask(w, ownRequest("GET", "/api/translate/task-2/mono", "owner", nil))
	if w.Code != 200 || w.Body.String() != "%PDF-mono" {
		t.Fatalf("archived PDF not served: %d", w.Code)
	}
	w = httptest.NewRecorder()
	s.handleTranslateTask(w, ownRequest("GET", "/api/translate/task-2/mono", "other", nil))
	if w.Code != 404 {
		t.Fatal("archived PDF exposed to another account")
	}
	w = httptest.NewRecorder()
	s.handleTranslateTask(w, ownRequest("DELETE", "/api/translate/task-2", "owner", nil))
	if w.Code != http.StatusConflict {
		t.Fatal("paid task must not be cancellable by the client")
	}
}

func TestPaidRetryBackoffIsBoundedAndJittered(t *testing.T) {
	for retry, base := range map[int]time.Duration{
		1: paidRetryInitialDelay,
		2: paidRetrySecondDelay,
		3: paidRetryMaxDelay,
		6: paidRetryMaxDelay,
	} {
		got := paidRetryDelay("Tbackoff", retry)
		if got < base || got >= base+5*time.Minute {
			t.Fatalf("retry %d delay %s outside [%s,%s)", retry, got, base, base+5*time.Minute)
		}
		if again := paidRetryDelay("Tbackoff", retry); again != got {
			t.Fatalf("jitter is not stable for order/retry %d: %s != %s", retry, got, again)
		}
	}
}

func TestIncompleteTranslationStopsAfterSixRetries(t *testing.T) {
	s := testPayServer(t)
	submitted := 0
	python := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodPost && r.URL.Path == "/v1/translate":
			_, _ = io.Copy(io.Discard, r.Body)
			submitted++
			writeJSON(w, 200, map[string]string{"id": fmt.Sprintf("task-%d", submitted)})
		case r.Method == http.MethodGet && strings.HasPrefix(r.URL.Path, "/v1/translate/task-"):
			writeJSON(w, 200, map[string]any{"state": "finished", "untranslated_paragraphs": 1})
		default:
			http.NotFound(w, r)
		}
	}))
	defer python.Close()
	s.pdf2zh = NewPdf2zhClient(python.URL)
	order := paidOrderFixture(t, s, "Tretrylimit", "task-0", 0)

	for retry := 0; retry < maxPaidTranslationRetries; retry++ {
		if err := s.advancePaidOrder(context.Background(), order.ID, true); err != nil {
			t.Fatalf("retry %d queue: %v", retry+1, err)
		}
		if err := s.pay.store.update(order.ID, func(o *PayOrder) error {
			o.RetryAt = time.Now().Add(-time.Second).Unix()
			return nil
		}); err != nil {
			t.Fatal(err)
		}
		if err := s.advancePaidOrder(context.Background(), order.ID, true); err != nil {
			t.Fatalf("retry %d submit: %v", retry+1, err)
		}
	}
	current, _ := s.pay.store.get(order.ID)
	if current.RetryCount != maxPaidTranslationRetries || submitted != maxPaidTranslationRetries {
		t.Fatalf("wrong retry count: retries=%d submitted=%d", current.RetryCount, submitted)
	}
	if err := s.advancePaidOrder(context.Background(), order.ID, true); err != errPaidFailed {
		t.Fatalf("expected retry exhaustion, got %v", err)
	}
	final, _ := s.pay.store.get(order.ID)
	if final.Delivery != "failed" || final.RetryAt != 0 || submitted != maxPaidTranslationRetries {
		t.Fatalf("order kept retrying after the limit: %+v submitted=%d", final, submitted)
	}
}

func TestIncompleteTranslationIsRetriedBeforeDelivery(t *testing.T) {
	alerts := newAlertSink(t)
	s := testPayServer(t)
	var submitted int
	python := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodPost && r.URL.Path == "/v1/translate":
			_, _ = io.Copy(io.Discard, r.Body)
			submitted++
			writeJSON(w, 200, map[string]string{"id": "task-u2"})
		case r.URL.Path == "/v1/translate/task-u":
			writeJSON(w, 200, map[string]any{"state": "finished", "untranslated_paragraphs": 2})
		case r.URL.Path == "/v1/translate/task-u2":
			writeJSON(w, 200, map[string]any{"state": "finished", "untranslated_paragraphs": 0})
		case r.URL.Path == "/v1/translate/task-u2/mono":
			_, _ = io.WriteString(w, "%PDF-mono")
		default:
			http.NotFound(w, r)
		}
	}))
	s.pdf2zh = NewPdf2zhClient(python.URL)
	order := paidOrderFixture(t, s, "Tuntr", "task-u", 0)

	if err := s.advancePaidOrder(context.Background(), order.ID, true); err != nil {
		t.Fatal(err)
	}
	queued, _ := s.pay.store.get(order.ID)
	if queued.Delivery != "" || queued.TaskID != "task-u" || queued.Attempts != 1 ||
		queued.RetryCount != 1 || queued.RetryAt <= time.Now().Unix() || submitted != 0 {
		t.Fatalf("incomplete result was not durably queued: %+v submitted=%d", queued, submitted)
	}
	if len(queued.TaskHistory) != 0 {
		t.Fatalf("queued task must remain the live polling id: %v", queued.TaskHistory)
	}
	alerts.wait(t, "订单已进入自动重试队列")

	w := httptest.NewRecorder()
	s.handleTranslateTask(w, ownRequest("GET", "/api/translate/task-u", "owner", nil))
	if w.Code != 200 || !strings.Contains(w.Body.String(), "正在翻译文档，请稍候") ||
		strings.Contains(w.Body.String(), "重试") || strings.Contains(w.Body.String(), "Bing") ||
		strings.Contains(w.Body.String(), "Azure") || strings.Contains(w.Body.String(), "段落") {
		t.Fatalf("queued status leaks retry details: %d %s", w.Code, w.Body.String())
	}
	if id, err := s.startPaidOrder(context.Background(), order.ID); err != nil || id != "task-u" || submitted != 0 {
		t.Fatalf("direct resume bypassed retry time: id=%q err=%v submitted=%d", id, err, submitted)
	}

	if err := s.pay.store.update(order.ID, func(o *PayOrder) error {
		o.RetryAt = time.Now().Add(-time.Second).Unix()
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	if err := s.advancePaidOrder(context.Background(), order.ID, true); err != nil {
		t.Fatal(err)
	}
	retried, _ := s.pay.store.get(order.ID)
	if retried.Delivery != "" || retried.TaskID != "task-u2" || retried.Attempts != 1 ||
		retried.RetryCount != 1 || submitted != 1 {
		t.Fatalf("incomplete result was not retried cleanly: %+v submitted=%d", retried, submitted)
	}
	if len(retried.TaskHistory) != 1 || retried.TaskHistory[0] != "task-u" {
		t.Fatalf("incomplete task history not kept: %v", retried.TaskHistory)
	}

	if err := s.advancePaidOrder(context.Background(), order.ID, true); err != nil {
		t.Fatal(err)
	}
	python.Close()
	done, _ := s.pay.store.get(order.ID)
	if done.Delivery != "archived" || done.Untranslated != 0 || done.MonoFile == "" {
		t.Fatalf("completed retry was not archived: %+v", done)
	}
}

func TestIncompleteTranslationExhaustionFailsAndReturnsPoints(t *testing.T) {
	alerts := newAlertSink(t)
	s := testPayServer(t)
	python := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			t.Error("an exhausted incomplete order must not be resubmitted")
		}
		writeJSON(w, 200, map[string]any{"state": "finished", "untranslated_paragraphs": 2})
	}))
	defer python.Close()
	s.pdf2zh = NewPdf2zhClient(python.URL)
	order := paidOrderFixture(t, s, "Tuntrmax", "task-u", maxPaidTranslationRetries)
	if err := s.pay.store.update(order.ID, func(o *PayOrder) error {
		o.RetryCount = maxPaidTranslationRetries
		o.CreditPoints = 20
		o.CreditPages = 2
		return nil
	}); err != nil {
		t.Fatal(err)
	}

	if err := s.advancePaidOrder(context.Background(), order.ID, true); err != errPaidFailed {
		t.Fatalf("expected permanent failure, got %v", err)
	}
	failed, _ := s.pay.store.get(order.ID)
	if failed.Delivery != "failed" || failed.FailReason != "untranslated_paragraphs=2" ||
		failed.RetryAt != 0 || failed.MonoFile != "" || failed.DualFile != "" ||
		!failed.CreditReturned || s.pay.referrals.credit("owner") != 20 {
		t.Fatalf("exhausted incomplete result was not failed and refunded: %+v credit=%d",
			failed, s.pay.referrals.credit("owner"))
	}
	w := httptest.NewRecorder()
	s.handleTranslateTask(w, ownRequest("GET", "/api/translate/task-u", "owner", nil))
	if w.Code != 200 || !strings.Contains(w.Body.String(), `"state":"error"`) ||
		!strings.Contains(w.Body.String(), "积分已退回") {
		t.Fatalf("failed order not reported with refund: %d %s", w.Code, w.Body.String())
	}
	alerts.wait(t, "积分订单翻译失败")
}

func TestPaidRetryAlertsAreRateLimited(t *testing.T) {
	alerts := newAlertSink(t)
	s := testPayServer(t)
	order := paidOrderFixture(t, s, "Tretryalert", "task-a", 0)

	if err := s.queuePaidRetry(order.ID, "incomplete_translation", true); err != nil {
		t.Fatal(err)
	}
	alerts.wait(t, "订单已进入自动重试队列")
	if err := s.queuePaidRetry(order.ID, "incomplete_translation", true); err != nil {
		t.Fatal(err)
	}
	time.Sleep(100 * time.Millisecond)
	if got := alerts.count("订单已进入自动重试队列"); got != 1 {
		t.Fatalf("retry alert was not rate limited: %d", got)
	}
	if err := s.pay.store.update(order.ID, func(o *PayOrder) error {
		o.RetryAlertedAt = time.Now().Add(-paidRetryAlertEvery - time.Second).Unix()
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	if err := s.queuePaidRetry(order.ID, "incomplete_translation", true); err != nil {
		t.Fatal(err)
	}
	deadline := time.Now().Add(3 * time.Second)
	for alerts.count("订单已进入自动重试队列") < 2 && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	if got := alerts.count("订单已进入自动重试队列"); got != 2 {
		t.Fatalf("repeated retry alert not sent after the interval: %d", got)
	}
}

func TestUncertainSubmissionStaysFriendlyWithOrderStatusID(t *testing.T) {
	s := testPayServer(t)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		w.WriteHeader(http.StatusServiceUnavailable)
	}))
	defer upstream.Close()
	s.pdf2zh = NewPdf2zhClient(upstream.URL)
	order := paidOrderFixture(t, s, "Tuncertainid", "", 0)

	id, err := s.startPaidOrder(context.Background(), order.ID)
	if err != nil || id != order.ID {
		t.Fatalf("queued submission did not return a pollable id: id=%q err=%v", id, err)
	}
	w := httptest.NewRecorder()
	s.handleTranslateTask(w, ownRequest("GET", "/api/translate/"+order.ID, "owner", nil))
	body := w.Body.String()
	if w.Code != 200 || !strings.Contains(body, `"state":"queued"`) ||
		!strings.Contains(body, "正在翻译文档，请稍候") ||
		strings.Contains(body, "重试") || strings.Contains(body, "Bing") ||
		strings.Contains(body, "Azure") || strings.Contains(body, "503") {
		t.Fatalf("queued submission exposed an internal failure: %d %s", w.Code, body)
	}
}

func TestDocumentTooComplexFailsWithoutRetry(t *testing.T) {
	s := testPayServer(t)
	python := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			t.Error("a PDF rejected by the parser limits must not be resubmitted")
		}
		writeJSON(w, 200, map[string]any{"state": "error", "error_type": documentTooComplex})
	}))
	defer python.Close()
	s.pdf2zh = NewPdf2zhClient(python.URL)
	order := paidOrderFixture(t, s, "Tcomplex", "task-c", 0)

	if err := s.advancePaidOrder(context.Background(), order.ID, true); err != errPaidFailed {
		t.Fatalf("expected immediate failure, got %v", err)
	}
	failed, _ := s.pay.store.get(order.ID)
	if failed.Delivery != "failed" || failed.FailReason != documentTooComplex || failed.Attempts != 0 {
		t.Fatalf("not failed on the first attempt: %+v", failed)
	}
	if msg := paidFailureMessage(failed); !strings.Contains(msg, msgDocumentTooComplex) {
		t.Fatalf("user message does not explain the rejection: %q", msg)
	}
}

func TestUnflaggedScanOnTextEngineFailsWithoutRetry(t *testing.T) {
	alerts := newAlertSink(t)
	s := testPayServer(t)
	python := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			t.Error("a PDF rejected as a scan must not be resubmitted to a text engine")
		}
		writeJSON(w, 200, map[string]any{"state": "error", "error_type": scannedPDF})
	}))
	defer python.Close()
	s.pdf2zh = NewPdf2zhClient(python.URL)
	order := paidOrderFixture(t, s, "Tscan", "task-s", 0)
	if err := s.pay.store.update(order.ID, func(o *PayOrder) error {
		o.Engine, o.CreditPoints = "DeepSeek-V4.1-Flash", 60
		return nil
	}); err != nil {
		t.Fatal(err)
	}

	if err := s.advancePaidOrder(context.Background(), order.ID, true); err != errPaidFailed {
		t.Fatalf("expected immediate failure, got %v", err)
	}
	failed, _ := s.pay.store.get(order.ID)
	if failed.Delivery != "failed" || failed.FailReason != scannedPDF || !failed.Scanned || failed.Attempts != 0 {
		t.Fatalf("not failed as a scan on the first attempt: %+v", failed)
	}
	if msg := paidFailureMessage(failed); msg != msgScanPointsFailed {
		t.Fatalf("user is not told to reorder with a GPT engine: %q", msg)
	}
	alerts.wait(t, "积分订单无法翻译")
}

func TestUnflaggedScanOnGPTGoesToScanWorker(t *testing.T) {
	t.Setenv("SCAN_WORKER_TOKEN", testScanToken)
	s := testPayServer(t)
	python := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			t.Error("a scan for the Mac worker must not be resubmitted to the Python API")
		}
		writeJSON(w, 200, map[string]any{"state": "error", "error_type": scannedPDF})
	}))
	defer python.Close()
	s.pdf2zh = NewPdf2zhClient(python.URL)
	order := paidOrderFixture(t, s, "Tscangpt", "task-g", 0)
	if err := s.pay.store.update(order.ID, func(o *PayOrder) error {
		o.Engine, o.Total = "GPT-5.6", 400
		return nil
	}); err != nil {
		t.Fatal(err)
	}

	if err := s.advancePaidOrder(context.Background(), order.ID, true); err != nil {
		t.Fatal(err)
	}
	queued, _ := s.pay.store.get(order.ID)
	if !queued.Scanned || !queued.ScanWorker || queued.Delivery != "" || !strings.HasPrefix(queued.TaskID, scanTaskPrefix) {
		t.Fatalf("scan not handed to the Mac worker: %+v", queued)
	}
	if len(queued.TaskHistory) != 1 || queued.TaskHistory[0] != "task-g" {
		t.Fatalf("rejected Python task not kept in history: %v", queued.TaskHistory)
	}
}

func TestDownloadsAreRecordedForSupport(t *testing.T) {
	s := testPayServer(t)
	order := paidOrderFixture(t, s, "Tdl", "task-d", 0)
	mono := filepath.Join(s.pay.store.dir, "uploads", "Tdl-mono.pdf")
	if err := os.WriteFile(mono, []byte("%PDF-mono-content"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := s.pay.store.update(order.ID, func(o *PayOrder) error {
		o.Delivery, o.MonoFile = "archived", mono
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	get := func(path, user string, header map[string]string) int {
		req := ownRequest("GET", path, user, nil)
		for k, v := range header {
			req.Header.Set(k, v)
		}
		w := httptest.NewRecorder()
		s.handleTranslateTask(w, req)
		return w.Code
	}
	state := func() PayOrder { o, _ := s.pay.store.get(order.ID); return o }

	if o := state(); o.FirstDownloadAt != 0 || o.Downloads != 0 {
		t.Fatalf("a delivered order nobody fetched must show no download: %+v", o)
	}
	// Looking at the status or at someone else's order is not a download.
	get("/api/translate/task-d", "owner", nil)
	get("/api/translate/task-d/mono", "other", nil)
	if o := state(); o.Downloads != 0 {
		t.Fatalf("non-downloads were counted: %+v", o)
	}

	if code := get("/api/translate/task-d/mono", "owner", nil); code != 200 {
		t.Fatalf("download failed: %d", code)
	}
	first := state()
	if first.Downloads != 1 || first.FirstDownloadAt == 0 || first.LastDownloadAt != first.FirstDownloadAt {
		t.Fatalf("first download not recorded: %+v", first)
	}
	// A resumed range continues the same download; a fresh one counts again and keeps the first time.
	get("/api/translate/task-d/mono", "owner", map[string]string{"Range": "bytes=5-"})
	if o := state(); o.Downloads != 1 {
		t.Fatalf("resumed range counted as a new download: %+v", o)
	}
	if err := s.pay.store.update(order.ID, func(o *PayOrder) error { o.FirstDownloadAt -= 100; return nil }); err != nil {
		t.Fatal(err)
	}
	get("/api/translate/task-d/mono", "owner", nil)
	again := state()
	if again.Downloads != 2 || again.FirstDownloadAt != first.FirstDownloadAt-100 || again.LastDownloadAt < first.LastDownloadAt {
		t.Fatalf("second download changed the first-download time: %+v", again)
	}
	// A failed download (file missing) is not recorded.
	if err := os.Remove(mono); err != nil {
		t.Fatal(err)
	}
	if code := get("/api/translate/task-d/mono", "owner", nil); code != 404 {
		t.Fatalf("expected 404, got %d", code)
	}
	if o := state(); o.Downloads != 2 {
		t.Fatalf("failed download counted: %+v", o)
	}
}

func TestCancelledOrderHiddenButLatePaymentRevives(t *testing.T) {
	s := testPayServer(t)
	var paid sync.Mutex
	status := 0
	wx := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/cgi-bin/stable_token" {
			writeJSON(w, 200, map[string]any{"access_token": "token", "expires_in": 7200})
			return
		}
		paid.Lock()
		defer paid.Unlock()
		if status == 0 {
			writeJSON(w, 200, map[string]any{"errcode": 268490004})
			return
		}
		writeJSON(w, 200, map[string]any{"errcode": 0, "order": map[string]any{"order_id": "Tcancel", "wx_order_id": "wx-9",
			"env_type": 1, "status": status, "order_fee": 50, "paid_fee": 50}})
	}))
	defer wx.Close()
	s.pay.client = &XPayClient{AppKey: "app-key", BaseURL: wx.URL, HTTP: wx.Client()}
	_ = s.pay.store.add(PayOrder{ID: "Tcancel", OpenID: "owner", State: "pending", Total: 50})

	w := httptest.NewRecorder()
	s.handlePayOrders(w, ownRequest("POST", "/pay/orders/Tcancel/cancel", "owner", nil))
	if order, _ := s.pay.store.get("Tcancel"); w.Code != 200 || order.State != "closed" {
		t.Fatalf("cancelled unpaid order not closed: %d %+v", w.Code, order)
	}
	w = httptest.NewRecorder()
	s.handlePayOrders(w, ownRequest("GET", "/pay/orders", "owner", nil))
	if strings.Contains(w.Body.String(), "Tcancel") {
		t.Fatal("unpaid closed order listed")
	}

	paid.Lock()
	status = 2
	paid.Unlock()
	if err := s.reconcileOrder(context.Background(), "Tcancel"); err != nil {
		t.Fatal(err)
	}
	if order, _ := s.pay.store.get("Tcancel"); order.State != "paid" {
		t.Fatalf("late payment not honoured: %+v", order)
	}
}

func TestOrderLocksAreIndependent(t *testing.T) {
	var locks orderLocks
	unlockA, _ := locks.acquire("a", true)
	if _, ok := locks.acquire("a", false); ok {
		t.Fatal("same order locked twice")
	}
	unlockB, ok := locks.acquire("b", false)
	if !ok {
		t.Fatal("a busy order blocked another order")
	}
	unlockB()
	unlockA()
	if len(locks.m) != 0 {
		t.Fatal("order locks leaked")
	}
}

func TestPointsSubmissionFailuresBoundedAndReturned(t *testing.T) {
	for _, mode := range []string{"rejected", "engine", "source"} {
		t.Run(mode, func(t *testing.T) {
			s := testPayServer(t)
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { io.Copy(io.Discard, r.Body); w.WriteHeader(422) }))
			defer upstream.Close()
			s.pdf2zh = NewPdf2zhClient(upstream.URL)
			o := paidOrderFixture(t, s, "submit-fail", "", 0)
			if err := s.pay.store.update(o.ID, func(o *PayOrder) error { o.State = "paid"; o.CreditPages = 2; o.CreditPoints = 20; return nil }); err != nil {
				t.Fatal(err)
			}
			if mode == "engine" {
				s.pay.store.update(o.ID, func(o *PayOrder) error { o.Engine = "missing"; return nil })
			}
			if mode == "source" {
				os.Remove(o.FilePath)
			}
			for i := 0; i <= maxPaidTranslationRetries; i++ {
				_, err := s.startPaidOrder(context.Background(), o.ID)
				if i < maxPaidTranslationRetries && err != nil {
					t.Fatalf("retry %d ended early: %v", i+1, err)
				}
				if i == maxPaidTranslationRetries && err != errPaidFailed {
					t.Fatalf("retry limit was not enforced: %v", err)
				}
				if i < maxPaidTranslationRetries {
					if err := s.pay.store.update(o.ID, func(o *PayOrder) error {
						o.RetryAt = time.Now().Add(-time.Second).Unix()
						return nil
					}); err != nil {
						t.Fatal(err)
					}
				}
			}
			current, _ := s.pay.store.get(o.ID)
			if current.Delivery != "failed" || current.RetryCount != maxPaidTranslationRetries ||
				!current.CreditReturned || s.pay.referrals.credit("owner") != 20 {
				t.Fatal(current, s.pay.referrals.credit("owner"))
			}
		})
	}
}

func TestUncertainSubmissionReusesKeyUntilResolved(t *testing.T) {
	s := testPayServer(t)
	var keys []string
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		io.Copy(io.Discard, r.Body)
		keys = append(keys, r.Header.Get("X-Idempotency-Key"))
		if len(keys) <= maxPaidAttempts+1 {
			w.WriteHeader(503)
			return
		}
		writeJSON(w, 200, map[string]string{"id": "possibly-existing-task"})
	}))
	defer upstream.Close()
	s.pdf2zh = NewPdf2zhClient(upstream.URL)
	o := paidOrderFixture(t, s, "uncertain", "", 0)
	for i := 0; i < maxPaidAttempts+1; i++ {
		id, err := s.startPaidOrder(context.Background(), o.ID)
		if err != nil || id != o.ID {
			t.Fatalf("uncertain submission did not stay pollable: id=%q err=%v", id, err)
		}
		if err := s.pay.store.update(o.ID, func(current *PayOrder) error {
			current.RetryAt = time.Now().Add(-time.Second).Unix()
			return nil
		}); err != nil {
			t.Fatal(err)
		}
	}
	current, _ := s.pay.store.get(o.ID)
	if current.Attempts != 0 || current.RetryCount != maxPaidAttempts+1 || current.Delivery != "" {
		t.Fatal("uncertain task abandoned", current)
	}
	id, err := s.startPaidOrder(context.Background(), o.ID)
	if err != nil || id != "possibly-existing-task" {
		t.Fatal(id, err)
	}
	for _, key := range keys {
		if key != "virtualpay:uncertain" {
			t.Fatal("new task key after uncertain result", keys)
		}
	}
}

func TestFailedPointsUpgradeReplacementCanUpdate(t *testing.T) {
	s := testPayServer(t)
	old := PayOrder{ID: "failed-upgrade", OpenID: "owner", State: "paid", Engine: "Bing", CreditPages: 2, CreditPoints: 20, UpgradeFrom: "historical", TrialCredit: 3}
	if err := s.pay.store.add(old); err != nil {
		t.Fatal(err)
	}
	if err := s.pay.store.update(old.ID, func(o *PayOrder) error { o.Delivery = "failed"; return nil }); err != nil {
		t.Fatal(err)
	}
	replacement := PayOrder{ID: "replacement", OpenID: "owner", State: "pending", Engine: "Bing", UpgradeFrom: "historical", TrialCredit: 3}
	if err := s.pay.store.addPurchase(&replacement, 2, 0, func(o *PayOrder, n int) error { return s.pricePurchase(o, n, "", "") }); err != nil {
		t.Fatal(err)
	}
	if err := s.pay.store.update(replacement.ID, func(o *PayOrder) error { o.State = "submitted"; o.TaskID = "replacement-task"; return nil }); err != nil {
		t.Fatal("released upgrade blocked replacement", err)
	}
	if err := s.pay.store.update(replacement.ID, func(o *PayOrder) error { o.Delivery = "archived"; return nil }); err != nil {
		t.Fatal(err)
	}
}

func TestOrdinaryTranslationReminder(t *testing.T) {
	s := testPayServer(t)
	sent := make(chan string, 2)
	wx := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var msg struct {
			User     string `json:"touser"`
			Template string `json:"template_id"`
		}
		if json.NewDecoder(r.Body).Decode(&msg) != nil || msg.Template != "tpl" {
			t.Error("wrong template")
		}
		writeJSON(w, 200, map[string]int{"errcode": 0})
		sent <- msg.User
	}))
	defer wx.Close()
	s.pay.client = &XPayClient{BaseURL: wx.URL, HTTP: wx.Client(), token: "token", expires: time.Now().Add(time.Hour)}
	s.scanMessage.Store(&scanMessage{id: "tpl", fields: map[string]string{"文档名字": "thing1", "翻译状态": "phrase2", "时间": "time3", "备注": "thing4"}})
	python := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/v1/translate/doc":
			writeJSON(w, 200, map[string]string{"state": "running"})
		case "/v1/translate/doc/mono":
			io.WriteString(w, "%PDF-mono")
		default:
			http.NotFound(w, r)
		}
	}))
	defer python.Close()
	s.pdf2zh = NewPdf2zhClient(python.URL)
	order := paidOrderFixture(t, s, "Tnormal", "doc", 0)
	subscribe := func() int {
		w := httptest.NewRecorder()
		s.handleTranslateTask(w, ownRequest("POST", "/api/translate/doc/reminder", "owner", strings.NewReader(`{"template":"tpl"}`)))
		return w.Code
	}
	if subscribe() != 409 {
		t.Fatal("accepted early")
	}
	if err := s.pay.store.update(order.ID, func(o *PayOrder) error { o.TranslationStartedAt = time.Now().Unix() - 45; return nil }); err != nil {
		t.Fatal(err)
	}
	if taskStatus(t, s, "doc")["reminder_template"] != "tpl" || subscribe() != 200 || taskStatus(t, s, "doc")["reminder_enabled"] != true {
		t.Fatal("subscription failed")
	}
	// No further progress polls. Archive with the pre-subscription snapshot.
	unlock, _ := s.pay.locks.acquire(order.ID, true)
	err := s.archivePaidResult(context.Background(), order)
	unlock()
	if err != nil {
		t.Fatal(err)
	}
	select {
	case user := <-sent:
		if user != "owner" {
			t.Fatal(user)
		}
	case <-time.After(time.Second):
		t.Fatal("missing notification")
	}
	if subscribe() != 409 {
		t.Fatal("accepted after delivery")
	}
}
