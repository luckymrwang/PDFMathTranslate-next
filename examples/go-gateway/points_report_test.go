package main

import (
	"crypto/sha256"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"time"
	"unicode/utf8"
)

func TestPointsReportTotals(t *testing.T) {
	day := pointsReportMidnight(time.Date(2026, 11, 26, 16, 20, 0, 0, time.UTC))
	if date := day.Format(pointsReportDate); date != "2026-11-27" {
		t.Fatalf("Beijing day = %s", date)
	}
	order := PayOrder{OpenID: "user-a", Delivery: "archived", Name: "原稿.pdf", CreditPages: 3, CreditPoints: 9, DeliveredAt: day.Unix()}
	first, second, cash, trial, pending, midnight, refunded, failed, other := order, order, order, order, order, order, order, order, order
	first.ID, first.MonoKey, first.DualKey = "A", "results/user-a/A-mono.pdf", "results/user-a/A-dual.pdf"
	second.ID, second.CreditPages = "B", 2
	cash.Total = 1
	trial.Trial = true
	pending.Delivery = ""
	midnight.DeliveredAt = day.AddDate(0, 0, 1).Unix()
	refunded.CreditReturned, refunded.CreditReturnedAt = true, day.Unix()+1
	failed.Delivery, failed.CreditReturned, failed.CreditReturnedAt = "failed", true, day.Unix()+2
	failed.DeliveredAt = 0
	other.ID, other.OpenID, other.CreditReturned, other.CreditReturnedAt = "C", "user-b", true, midnight.DeliveredAt

	summary, details := pointsReportText([]PayOrder{second, cash, trial, pending, midnight, refunded, failed, other, first}, day)
	if !strings.Contains(summary, "2 位用户，3 单，扣积分 8 页") || !strings.Contains(summary, "返还：2 单，6 页，18 积分") {
		t.Fatalf("wrong totals: %s", summary)
	}
	text := strings.Join(details, "\n")
	hash := sha256.Sum256([]byte("user-a"))
	short := fmt.Sprintf("%x", hash[:4])
	if !strings.Contains(text, "2 单，5 页") || !strings.Contains(text, "原稿.pdf") ||
		!strings.Contains(text, "results/"+short+"/｜A-mono.pdf、A-dual.pdf") ||
		strings.Contains(text, "user-a") || strings.Index(text, "• A") >= strings.Index(text, "• B") {
		t.Fatalf("wrong breakdown: %s", text)
	}
	if summary, details := pointsReportText([]PayOrder{cash, trial, pending}, day); summary != "" || details != nil {
		t.Fatalf("orders without points must not add a section: %q", summary)
	}
}

func TestDailyReportCarriesThePointsDigest(t *testing.T) {
	s := testPayServer(t)
	s.cfg.JWTSecret = []byte("points-report-test-only")
	yesterday := pointsReportMidnight(time.Now()).AddDate(0, 0, -1)
	order := PayOrder{ID: "Tpoints", OpenID: "user-a", Name: "论文.pdf", Delivery: "archived",
		CreditPages: 4, CreditPoints: 8, DeliveredAt: yesterday.Unix(), CreatedAt: yesterday.Unix(),
		MonoKey: "results/user-a/Tpoints-mono.pdf", DualKey: "results/user-a/Tpoints-dual.pdf"}
	if err := s.pay.store.add(order); err != nil {
		t.Fatal(err)
	}
	title, body := s.dailyReport(time.Now())
	hash := sha256.Sum256([]byte("user-a"))
	short := fmt.Sprintf("%x", hash[:4])
	if !strings.Contains(body, "💰 纯积分交付（昨日）") || !strings.Contains(body, "1 位用户，1 单，扣积分 4 页") ||
		!strings.Contains(body, "论文.pdf") || !strings.Contains(body, "results/"+short+"/｜Tpoints-mono.pdf、Tpoints-dual.pdf") ||
		strings.Contains(body, "user-a") {
		t.Fatalf("daily report lacks the points digest: %s\n%s", title, body)
	}
	if len(notifyPrefix+title+"\n"+body) > maxBotTextBytes {
		t.Fatal("daily report with one points order should fit a bot message")
	}
}

func TestLongPointsDigestFallsBackToSignedLink(t *testing.T) {
	s := testPayServer(t)
	s.cfg.JWTSecret = []byte("points-report-test-only")
	s.pay.store.orders = map[string]PayOrder{}
	yesterday := pointsReportMidnight(time.Now()).AddDate(0, 0, -1)
	for i := 0; i < 12; i++ {
		id := fmt.Sprintf("order-%02d", i)
		s.pay.store.orders[id] = PayOrder{ID: id, OpenID: id, Name: strings.Repeat("长", 120) + ".pdf",
			DeliveredAt: yesterday.Unix(), CreatedAt: yesterday.Unix(), CreditPages: 1, CreditPoints: 2, Delivery: "archived"}
	}
	t.Setenv("POINTS_REPORT_BASE_URL", "https://example.com")
	title, body := s.dailyReport(time.Now())
	message := notifyPrefix + title + "\n" + body
	if len(message) > maxBotTextBytes || !utf8.ValidString(message) {
		t.Fatalf("daily report overflows a bot message (%d bytes)", len(message))
	}
	link := pointsReportLink("https://example.com", s.cfg.JWTSecret, yesterday.Format(pointsReportDate))
	if !strings.Contains(body, link) {
		t.Fatalf("truncated digest has no detail link: %s", body)
	}
	rr := httptest.NewRecorder()
	s.handlePointsReport(rr, httptest.NewRequest(http.MethodGet, link, nil))
	for i := 0; i < 12; i++ {
		if rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), fmt.Sprintf("order-%02d", i)) {
			t.Fatalf("signed report missing order %d, HTTP %d", i, rr.Code)
		}
	}
	u, err := url.Parse(link)
	if err != nil {
		t.Fatal(err)
	}
	stale := pointsReportLink("https://example.com", s.cfg.JWTSecret, yesterday.AddDate(0, 0, -pointsReportDays).Format(pointsReportDate))
	for _, denied := range []string{u.Path, stale} {
		rr = httptest.NewRecorder()
		s.handlePointsReport(rr, httptest.NewRequest(http.MethodGet, denied, nil))
		if rr.Code != http.StatusNotFound {
			t.Fatalf("unauthorized detail request returned HTTP %d", rr.Code)
		}
	}
}
