package main

import (
	"crypto/hmac"
	"crypto/sha256"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/url"
	"os"
	"path"
	"sort"
	"strings"
	"time"
	"unicode"
)

// The points-only digest rides along with the 9:00 daily report: who used points
// alone, how many pages that cost, and which file each order came from. The
// per-order detail can outgrow a chat message, so it is kept for a week in SQLite
// and linked from the message when the gateway has a public HTTPS address.

const (
	pointsReportDate = "2006-01-02"
	pointsReportKey  = "points-report:"
	pointsReportPath = "/operator/points-report/"
	pointsReportDays = 7
)

func pointsReportMidnight(now time.Time) time.Time {
	local := now.In(reportZone)
	return time.Date(local.Year(), local.Month(), local.Day(), 0, 0, 0, 0, reportZone)
}

// pointsReportText sums the orders paid entirely with points and delivered in
// [day, day+1). Returned points are counted separately, by the day of the return.
func pointsReportText(orders []PayOrder, day time.Time) (string, []string) {
	from, to := day.Unix(), day.AddDate(0, 0, 1).Unix()
	users := make(map[string][]PayOrder)
	var ownerIDs []string
	count, pages, returnedOrders, returnedPages, returnedPoints := 0, 0, 0, 0, 0
	for _, o := range orders {
		if o.Trial || o.Total != 0 || o.CreditPages <= 0 {
			continue
		}
		if o.CreditReturnedAt >= from && o.CreditReturnedAt < to {
			returnedOrders++
			returnedPages += o.CreditPages
			returnedPoints += o.CreditPoints
		}
		returnedByCutoff := o.CreditReturned && o.CreditReturnedAt < to
		if o.Delivery != "archived" || o.DeliveredAt < from || o.DeliveredAt >= to || returnedByCutoff ||
			(o.State == "refunded" && o.CreditReturnedAt == 0) {
			continue
		}
		if len(users[o.OpenID]) == 0 {
			ownerIDs = append(ownerIDs, o.OpenID)
		}
		users[o.OpenID] = append(users[o.OpenID], o)
		count++
		pages += o.CreditPages
	}
	if count == 0 && returnedOrders == 0 {
		return "", nil
	}
	summary := fmt.Sprintf("%d 位用户，%d 单，扣积分 %d 页", len(users), count, pages)
	if returnedOrders > 0 {
		summary += fmt.Sprintf("\n返还：%d 单，%d 页，%d 积分", returnedOrders, returnedPages, returnedPoints)
	}
	sort.Strings(ownerIDs)
	var details []string
	for _, owner := range ownerIDs {
		userOrders := users[owner]
		sort.Slice(userOrders, func(i, j int) bool { return userOrders[i].ID < userOrders[j].ID })
		userPages := 0
		for _, o := range userOrders {
			userPages += o.CreditPages
		}
		id := sha256.Sum256([]byte(owner))
		// The stored report can be opened from a message link, so the openid in
		// the R2 path is replaced by the same short hash shown above.
		short := fmt.Sprintf("%x", id[:4])
		details = append(details, fmt.Sprintf("用户 %s：%d 单，%d 页", short, len(userOrders), userPages))
		for _, o := range userOrders {
			var folder string
			var objects []string
			for _, key := range []string{o.MonoKey, o.DualKey} {
				if key == "" {
					continue
				}
				key = strings.ReplaceAll(key, owner, short)
				if dir := path.Dir(key); folder == "" || folder == dir {
					folder = dir
					objects = append(objects, pointsReportField(path.Base(key)))
				} else {
					objects = append(objects, pointsReportField(key))
				}
			}
			archive := "暂无归档记录"
			if len(objects) > 0 {
				archive = pointsReportField(folder) + "/｜" + strings.Join(objects, "、")
			}
			details = append(details, fmt.Sprintf("• %s｜%d 页｜原文件：%s\n  对象存储：%s",
				o.ID, o.CreditPages, pointsReportField(o.Name), archive))
		}
	}
	return summary, details
}

func pointsReportField(value string) string {
	return strings.Map(func(r rune) rune {
		if unicode.IsSpace(r) || unicode.IsControl(r) {
			return ' '
		}
		return r
	}, value)
}

// pointsSection renders the digest under the rest of the daily report, dropping
// the tail of the detail list into the stored report when a bot message would
// not hold it.
func (s *Server) pointsSection(orders []PayOrder, day time.Time, head string) []string {
	summary, details := pointsReportText(orders, day)
	if summary == "" {
		return nil
	}
	section := []string{"", "💰 纯积分交付（昨日）", summary}
	used := len(head) + 1 + len(strings.Join(section, "\n"))
	var shown []string
	for _, detail := range details {
		if used+1+len(detail) > maxBotTextBytes-200 { // leave room for the footer
			break
		}
		shown = append(shown, detail)
		used += 1 + len(detail)
	}
	section = append(section, shown...)
	if len(shown) == len(details) {
		return section
	}
	s.storePointsReport(day, strings.Join(append([]string{summary}, details...), "\n"))
	footer := "明细较长，完整记录已保存在网关。"
	if link := pointsReportLink(strings.TrimSpace(os.Getenv("POINTS_REPORT_BASE_URL")), s.cfg.JWTSecret, day.Format(pointsReportDate)); link != "" {
		footer = "完整明细（7 天内有效）：" + link
	}
	return append(section, footer)
}

// storePointsReport keeps the full digest for the signed detail page. It never
// blocks the report: a failed write only means the message has no link.
func (s *Server) storePointsReport(day time.Time, full string) {
	date := day.Format(pointsReportDate)
	oldest := pointsReportKey + day.AddDate(0, 0, 1-pointsReportDays).Format(pointsReportDate)
	if _, err := s.pay.store.db.Exec("DELETE FROM metadata WHERE key >= ? AND key < ?", pointsReportKey, oldest); err != nil {
		log.Printf("points report %s not stored: %v", date, err)
		return
	}
	if _, err := s.pay.store.db.Exec("INSERT INTO metadata(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
		pointsReportKey+date, full); err != nil {
		log.Printf("points report %s not stored: %v", date, err)
	}
}

func pointsReportLink(base string, secret []byte, date string) string {
	if base == "" {
		return ""
	}
	u, err := url.Parse(base)
	if err != nil || u.Scheme != "https" || u.Host == "" || u.User != nil || u.RawQuery != "" || u.Fragment != "" {
		return ""
	}
	u.Path = strings.TrimRight(u.Path, "/") + pointsReportPath + date
	u.RawQuery = url.Values{"key": {sign(secret, pointsReportKey+date)}}.Encode()
	if link := u.String(); len(link) <= 600 {
		return link
	}
	return ""
}

func (s *Server) handlePointsReport(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet {
		w.Header().Set("Allow", http.MethodGet)
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
		return
	}
	date := strings.TrimPrefix(r.URL.Path, pointsReportPath)
	day, err := time.ParseInLocation(pointsReportDate, date, reportZone)
	today := pointsReportMidnight(time.Now())
	if err != nil || !day.Before(today) || day.Before(today.AddDate(0, 0, -pointsReportDays)) ||
		!hmac.Equal([]byte(r.URL.Query().Get("key")), []byte(sign(s.cfg.JWTSecret, pointsReportKey+date))) {
		http.NotFound(w, r)
		return
	}
	var body string
	if err := s.pay.store.db.QueryRowContext(r.Context(), "SELECT value FROM metadata WHERE key=?", pointsReportKey+date).Scan(&body); err != nil {
		http.NotFound(w, r)
		return
	}
	w.Header().Set("Content-Type", "text/plain; charset=utf-8")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.Header().Set("Cache-Control", "private, no-store")
	w.Header().Set("Referrer-Policy", "no-referrer")
	_, _ = io.WriteString(w, body)
}
