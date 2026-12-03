package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"net/http"
	"time"
)

const maxPDFBytes = 30 << 20

// oversizeKeepDays is how long rejected uploads stay queryable for the daily report.
const oversizeKeepDays = 30

// logOversize emits one greppable line per rejected upload (grep "oversize_pdf") and
// keeps it in SQLite, so the daily report can say how many files the limit turned
// away and how big they were. The store is best effort: it never fails an upload.
func (s *Server) logOversize(r *http.Request, source string, size int64) {
	openid, _ := r.Context().Value(ctxKeyOpenID).(string)
	sum := sha256.Sum256([]byte(openid))
	user := hex.EncodeToString(sum[:4])
	log.Printf("oversize_pdf source=%s size_mb=%.1f user=%s", source, float64(size)/(1<<20), user)
	if s == nil || s.pay == nil || s.pay.store == nil || s.pay.store.db == nil {
		return
	}
	now := time.Now()
	db := s.pay.store.db
	if _, err := db.Exec("INSERT INTO oversize_rejects(at,source,size,user) VALUES(?,?,?,?)", now.Unix(), source, size, user); err != nil {
		log.Printf("oversize reject not stored: %v", err)
		return
	}
	db.Exec("DELETE FROM oversize_rejects WHERE at < ?", now.AddDate(0, 0, -oversizeKeepDays).Unix())
}

// oversizeSection lists the uploads the size limit rejected in [from, to). It is
// empty when nothing was rejected, so a quiet day adds nothing to the report.
func (s *Server) oversizeSection(from, to time.Time) []string {
	if s.pay == nil || s.pay.store == nil || s.pay.store.db == nil {
		return nil
	}
	rows, err := s.pay.store.db.Query("SELECT size,user FROM oversize_rejects WHERE at >= ? AND at < ? ORDER BY size DESC", from.Unix(), to.Unix())
	if err != nil {
		log.Printf("oversize report: %v", err)
		return nil
	}
	defer rows.Close()
	var lines []string
	users := make(map[string]bool)
	count := 0
	for rows.Next() {
		var size int64
		var user string
		if rows.Scan(&size, &user) != nil {
			continue
		}
		count++
		users[user] = true
		if len(lines) < reportListLimit {
			lines = append(lines, fmt.Sprintf("• %.1f MB｜用户 %s", float64(size)/(1<<20), user))
		}
	}
	if count == 0 {
		return nil
	}
	head := fmt.Sprintf("📏 超过 %d MB 被拒（昨日）：%d 次｜%d 位用户", maxPDFBytes>>20, count, len(users))
	if count > len(lines) {
		lines = append(lines, fmt.Sprintf("…另有 %d 次", count-len(lines)))
	}
	return append([]string{"", head}, lines...)
}

func isBodyTooLarge(err error) bool {
	var tooLarge *http.MaxBytesError
	return errors.As(err, &tooLarge)
}

// handleOversize records files the mini-program refused locally, which never reach an upload route.
func (s *Server) handleOversize(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeError(w, 405, "method not allowed")
		return
	}
	var input struct {
		Size int64 `json:"size"`
	}
	if json.NewDecoder(http.MaxBytesReader(w, r.Body, 256)).Decode(&input) != nil || input.Size <= maxPDFBytes {
		writeError(w, 400, "invalid size")
		return
	}
	s.logOversize(r, "client", input.Size)
	w.WriteHeader(http.StatusNoContent)
}
