package main

import (
	"bytes"
	"context"
	"log"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"
)

func TestHandleOversizeLogsOnlyOversizedSizes(t *testing.T) {
	var buf bytes.Buffer
	log.SetOutput(&buf)
	defer log.SetOutput(os.Stderr)
	srv := &Server{}
	call := func(body string) int {
		req := httptest.NewRequest(http.MethodPost, "/api/oversize", strings.NewReader(body))
		req = req.WithContext(context.WithValue(req.Context(), ctxKeyOpenID, "openid-1"))
		rec := httptest.NewRecorder()
		srv.handleOversize(rec, req)
		return rec.Code
	}
	if code := call(`{"size": 41943040}`); code != http.StatusNoContent {
		t.Fatalf("oversize report status = %d", code)
	}
	out := buf.String()
	if !strings.Contains(out, "oversize_pdf source=client size_mb=40.0 user=") || strings.Contains(out, "openid-1") {
		t.Fatalf("unexpected log line: %q", out)
	}
	if code := call(`{"size": 1000}`); code != http.StatusBadRequest {
		t.Fatalf("in-limit size must be rejected, got %d", code)
	}
	if code := call(`not json`); code != http.StatusBadRequest {
		t.Fatalf("invalid body must be rejected, got %d", code)
	}
}

func TestDailyReportListsYesterdaysRejectedUploads(t *testing.T) {
	s := testPayServer(t)
	now := time.Date(2026, 12, 4, 9, 0, 0, 0, reportZone)
	add := func(at time.Time, size int64, user string) {
		t.Helper()
		if _, err := s.pay.store.db.Exec("INSERT INTO oversize_rejects(at,source,size,user) VALUES(?,?,?,?)", at.Unix(), "upload", size, user); err != nil {
			t.Fatal(err)
		}
	}
	yesterday := time.Date(2026, 12, 3, 15, 0, 0, 0, reportZone)
	add(yesterday, 41<<20, "aaaa1111")
	add(yesterday, 35<<20, "aaaa1111")
	add(yesterday.AddDate(0, 0, -1), 60<<20, "bbbb2222") // the day before: not listed
	_, body := s.dailyReport(now)
	if !strings.Contains(body, "超过 30 MB 被拒（昨日）：2 次｜1 位用户") || !strings.Contains(body, "41.0 MB") || strings.Contains(body, "60.0 MB") {
		t.Fatalf("report body = %q", body)
	}
	quiet := time.Date(2026, 12, 20, 9, 0, 0, 0, reportZone)
	if _, body := s.dailyReport(quiet); strings.Contains(body, "被拒") {
		t.Fatalf("a day without rejections must add nothing: %q", body)
	}
}

func TestLogOversizeStoresRejectionAndToleratesMissingStore(t *testing.T) {
	req := httptest.NewRequest(http.MethodPost, "/", nil)
	(&Server{}).logOversize(req, "client", 40<<20) // no store: must not panic
	s := testPayServer(t)
	s.logOversize(req, "upload", 50<<20)
	var n int
	if err := s.pay.store.db.QueryRow("SELECT count(*) FROM oversize_rejects WHERE size=?", 50<<20).Scan(&n); err != nil || n != 1 {
		t.Fatalf("stored rejections = %d, err %v", n, err)
	}
}
