package main

import (
	"context"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"
)

func TestOptimizationRules(t *testing.T) {
	t.Setenv("SCAN_WORKER_TOKEN", testScanToken)
	t.Setenv("OPTIMIZATION_MIN_FEN", "1000")
	o := PayOrder{Scanned: true, Total: 999, Pages: 60, State: "submitted", Delivery: "archived", DeliveredAt: time.Now().Unix(), FilePath: "source"}
	if canOptimize(o) {
		t.Fatal("under threshold")
	}
	o.Total++
	if !canOptimize(o) {
		t.Fatal("threshold")
	}
	o.DeliveredAt -= 72 * 3600
	if canOptimize(o) {
		t.Fatal("expired")
	}
	for n, v := range map[int]int{1: 1, 5: 5, 6: 5, 20: 5, 21: 10, 50: 10, 51: 15, 100: 15, 101: 20, 200: 20, 201: 30} {
		if optimizationLimit(n) != v {
			t.Fatal(n)
		}
	}
	for _, p := range [][]int{nil, {0}, {2, 2}, {5, 4}, {7}, {1, 2, 3, 4, 5, 6}} {
		if validOptimizationPages(p, 6) {
			t.Fatal(p)
		}
	}
}
func TestOptimizationFlow(t *testing.T) {
	t.Run("regular", func(t *testing.T) { testOptimizationFlow(t, 1000, "") })
	t.Run("tester", func(t *testing.T) { testOptimizationFlow(t, 168, "other, owner ") })
}
func testOptimizationFlow(t *testing.T, total int, testers string) {
	t.Setenv("OPTIMIZATION_TEST_OPENIDS", testers)
	t.Setenv("SCAN_WORKER_TOKEN", testScanToken)
	t.Setenv("OPTIMIZATION_MIN_FEN", "1000")
	s := testPayServer(t)
	o := scanOrderFixture(t, s, "GPT-5.6", "both")
	if err := s.pay.store.update(o.ID, func(c *PayOrder) error {
		c.State = "submitted"
		c.TaskID = "opt-test"
		c.Total = total
		c.Delivery = "archived"
		c.DeliveredAt = time.Now().Unix()
		c.DualFile = o.FilePath
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	call := func(user, method, path string) *httptest.ResponseRecorder {
		w := httptest.NewRecorder()
		s.handleTranslateTask(w, ownRequest(method, "/api/translate/opt-test/"+path, user, strings.NewReader(`{"pages":[2],"issues":["ocr"]}`)))
		return w
	}
	if call("other", "POST", "optimization").Code != 404 {
		t.Fatal("owner")
	}
	if w := call("owner", "POST", "optimization"); w.Code != 200 {
		t.Fatal(w.Code, w.Body.String())
	}
	if call("owner", "POST", "optimization").Code != 409 {
		t.Fatal("duplicate")
	}
	s.pay.store.update(o.ID, func(c *PayOrder) error { c.CreatedAt = 1; c.DeliveredAt = 1; return nil })
	s.expireOrder(context.Background(), o.ID)
	admin := "/worker/scan/" + o.ID + "/optimization/"
	if workerCall(s, "POST", admin+"start", nil, "").Code != 200 {
		t.Fatal("start")
	}
	body, ct := pdfUpload(t, map[string]string{"dual": "%PDF-new", "mono": "%PDF-mono"})
	if w := workerCall(s, "POST", admin+"publish", body, ct); w.Code != 200 {
		t.Fatal(w.Code, w.Body.String())
	}
	s.expireOrder(context.Background(), o.ID)
	if call("owner", "GET", "optimized-dual").Body.String() != "%PDF-new" || call("owner", "GET", "dual").Body.String() != "%PDF-scanned source "+o.ID {
		t.Fatal("versions")
	}
	fresh, _ := s.pay.store.get(o.ID)
	if fresh.Total != total || fresh.Optimization.State != "ready" || fresh.CreditPoints != 0 {
		t.Fatal("changed")
	}
	s.pay.store.update(o.ID, func(c *PayOrder) error { c.Optimization.Finished = 1; return nil })
	s.expireOrder(context.Background(), o.ID)
	if _, err := os.Stat(fresh.Optimization.Dual); !os.IsNotExist(err) {
		t.Fatal("cleanup")
	}
}

func TestOptimizationAssessmentAndReset(t *testing.T) {
	t.Setenv("SCAN_WORKER_TOKEN", testScanToken)
	t.Setenv("OPTIMIZATION_MIN_FEN", "1000")
	s := testPayServer(t)
	o := scanOrderFixture(t, s, "GPT-5.6", "mono")
	err := s.pay.store.update(o.ID, func(c *PayOrder) error {
		c.State = "submitted"
		c.Total = 1000
		c.Delivery = "archived"
		c.TaskID = "review"
		c.DeliveredAt = time.Now().Unix()
		c.ScanReminder = "old"
		c.Optimization = Optimization{State: "pending"}
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	admin := "/worker/scan/" + o.ID + "/optimization/"
	if workerCall(s, "POST", admin+"reset", nil, "").Code != 200 {
		t.Fatal("reset")
	}
	fresh, _ := s.pay.store.get(o.ID)
	if !canOptimize(fresh) {
		t.Fatal("not restored")
	}
	w := httptest.NewRecorder()
	s.handleTranslateTask(w, ownRequest("POST", "/api/translate/review/optimization", "owner", strings.NewReader(`{"pages":[1],"issues":["layout"],"similar":true}`)))
	if w.Code != 200 {
		t.Fatal(w.Body.String())
	}
	if workerCall(s, "POST", admin+"close", strings.NewReader("{}"), "").Code != 400 {
		t.Fatal("empty reason")
	}
	if workerCall(s, "POST", admin+"close", strings.NewReader(`{"reason":"原文件较模糊。" }`), "").Code != 200 {
		t.Fatal("close")
	}
	fresh, _ = s.pay.store.get(o.ID)
	if fresh.Optimization.Reason != "原文件较模糊。" || !fresh.Optimization.Similar || fresh.Optimization.Template != "" || canOptimize(fresh) || fresh.Optimization.State != "closed" {
		t.Fatal("assessment")
	}
	if workerCall(s, "POST", admin+"reset", nil, "").Code != 409 {
		t.Fatal("closed request reopened")
	}
}

func TestOptimizationTesterOnlyWaivesPrice(t *testing.T) {
	t.Setenv("SCAN_WORKER_TOKEN", testScanToken)
	t.Setenv("OPTIMIZATION_MIN_FEN", "1000")
	o := PayOrder{OpenID: "TestOwner", Scanned: true, Total: 168, Pages: 7, State: "submitted", Delivery: "archived", DeliveredAt: time.Now().Unix(), FilePath: "source"}
	for _, ids := range []string{"", ", ,", "Owner", "testowner", "TestOwner2", "*"} {
		t.Setenv("OPTIMIZATION_TEST_OPENIDS", ids)
		if canOptimize(o) {
			t.Fatal(ids)
		}
	}
	t.Setenv("OPTIMIZATION_TEST_OPENIDS", "TestOwner")
	if !canOptimize(o) {
		t.Fatal("tester")
	}
	for _, change := range []func(*PayOrder){func(p *PayOrder) { p.Total = 0 }, func(p *PayOrder) { p.Trial = true }, func(p *PayOrder) { p.Scanned = false }, func(p *PayOrder) { p.State = "refunded" }, func(p *PayOrder) { p.DeliveredAt -= 72 * 3600 }, func(p *PayOrder) { p.Optimization.State = "ready" }} {
		c := o
		change(&c)
		if canOptimize(c) {
			t.Fatal("unexpected eligibility")
		}
	}
	for _, v := range []string{"0", "invalid"} {
		t.Setenv("OPTIMIZATION_MIN_FEN", v)
		if canOptimize(o) {
			t.Fatal(v)
		}
	}
}
