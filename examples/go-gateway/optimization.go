package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"strconv"
	"strings"
	"time"
)

// Keep the paid delivery and its original subscription independent.
type Optimization struct {
	State, Pages, Issues, Note, Template, Reason, Mono, Dual string
	Similar                                                  bool
	Requested, Finished                                      int64
}

func (a Optimization) active() bool { return a.State == "pending" || a.State == "processing" }
func optimizationLimit(n int) int {
	switch {
	case n <= 5:
		return n
	case n <= 20:
		return 5
	case n <= 50:
		return 10
	case n <= 100:
		return 15
	case n <= 200:
		return 20
	}
	return 30
}
func validOptimizationPages(p []int, n int) bool {
	if len(p) == 0 || len(p) > optimizationLimit(n) {
		return false
	}
	prev := 0
	for _, v := range p {
		if v <= prev || v > n {
			return false
		}
		prev = v
	}
	return true
}
func optimizationPaid(o PayOrder) bool {
	return o.State == "submitted" && o.Delivery == "archived" && !o.Trial && !o.CreditReturned && o.Total > 0
}

// Only the minimum amount is waived. Match the full owner ID from the stored order.
func optimizationTester(owner string) bool {
	if owner == "" {
		return false
	}
	for _, id := range strings.Split(os.Getenv("OPTIMIZATION_TEST_OPENIDS"), ",") {
		if strings.TrimSpace(id) == owner {
			return true
		}
	}
	return false
}

func canOptimize(o PayOrder) bool {
	minFen, err := strconv.Atoi(getenv("OPTIMIZATION_MIN_FEN", "1000"))
	age := time.Since(time.Unix(o.DeliveredAt, 0))
	return err == nil && minFen > 0 && optimizationPaid(o) &&
		(o.Total >= minFen || optimizationTester(o.OpenID)) &&
		o.Scanned && o.FilePath != "" && o.Pages > 0 && o.Optimization.State == "" &&
		age >= 0 && age < 72*time.Hour && age < resultRetention() && scanWorkerEnabled()
}
func (s *Server) optimization(w http.ResponseWriter, r *http.Request, o PayOrder) {
	a := o.Optimization
	if r.Method == "GET" {
		out := map[string]any{}
		if optimizationPaid(o) && (a.State != "" || canOptimize(o)) {
			out["state"], out["reason"], out["pages"], out["limit"] = a.State, a.Reason, o.Pages, optimizationLimit(o.Pages)
			out["subscribed"] = a.Template != ""
			if a.State == "" {
				out["state"] = "available"
				if msg := s.scanMessage.Load(); msg != nil {
					out["template"] = msg.id
				}
			}
		}
		writeJSON(w, 200, out)
		return
	}
	if r.Method != "POST" {
		writeError(w, 405, "method")
		return
	}
	var in struct {
		Pages          []int
		Issues         []string
		Note, Template string
		Similar        bool
	}
	labels := map[string]string{"ocr": "文字识别不准确", "missing": "部分内容未翻译", "layout": "排版不理想", "translation": "翻译内容不准确", "other": "其他问题"}
	if json.NewDecoder(http.MaxBytesReader(w, r.Body, 8192)).Decode(&in) != nil || !validOptimizationPages(in.Pages, o.Pages) || len(in.Issues) == 0 || len([]rune(in.Note)) > 300 {
		writeError(w, 400, "请检查页码及反馈内容")
		return
	}
	var issues, pages []string
	for _, k := range in.Issues {
		if labels[k] == "" {
			writeError(w, 400, "请检查问题类型")
			return
		}
		issues = append(issues, labels[k])
		delete(labels, k)
	}
	for _, p := range in.Pages {
		pages = append(pages, strconv.Itoa(p))
	}
	if msg := s.scanMessage.Load(); msg == nil || msg.id != in.Template {
		in.Template = ""
	}
	a = Optimization{State: "pending", Requested: time.Now().Unix(), Pages: strings.Join(pages, ","), Issues: strings.Join(issues, "、"), Note: strings.TrimSpace(in.Note), Similar: in.Similar, Template: in.Template}
	unlock, _ := s.pay.locks.acquire(o.ID, true)
	defer unlock()
	err := s.pay.store.update(o.ID, func(c *PayOrder) error {
		if !canOptimize(*c) || c.TaskID != o.TaskID {
			return errors.New("unavailable")
		}
		c.Optimization = a
		return nil
	})
	if err != nil {
		writeError(w, 409, "申请状态已变化，请刷新")
		return
	}
	s.notify("收到免费优化申请", orderSummary(o)+fmt.Sprintf("\n页码：%s\n问题：%s\n多页同类问题：%t\n用户备注：%s", a.Pages, a.Issues, a.Similar, a.Note))
	writeJSON(w, 200, map[string]string{"state": a.State})
}
func (s *Server) optimizationAdmin(w http.ResponseWriter, r *http.Request, id, action string) {
	unlock, _ := s.pay.locks.acquire(id, true)
	defer unlock()
	o, ok := s.pay.store.get(id)
	a := o.Optimization
	if !ok || !optimizationPaid(o) || !a.active() {
		writeError(w, 409, "no open request")
		return
	}
	if r.Method == "GET" {
		switch action {
		case "info":
			writeJSON(w, 200, map[string]any{"state": a.State, "requested": a.Requested, "pages": a.Pages, "count": o.Pages, "issues": a.Issues, "note": a.Note, "similar": a.Similar, "output": outputOrDefault(o.Output), "lang_in": o.LangIn, "lang_out": o.LangOut, "engine": o.Engine})
		case "source":
			http.ServeFile(w, r, o.FilePath)
		case "mono", "dual":
			path, key := o.MonoFile, o.MonoKey
			if action == "dual" {
				path, key = o.DualFile, o.DualKey
			}
			if path != "" {
				http.ServeFile(w, r, path)
				return
			}
			if key == "" || s.storage == nil {
				writeError(w, 404, "missing")
				return
			}
			resp, err := s.storage.GetObject(r.Context(), key)
			if err != nil {
				writeError(w, 502, "download failed")
				return
			}
			defer resp.Body.Close()
			w.Header().Set("Content-Type", "application/pdf")
			io.Copy(w, resp.Body)
		default:
			writeError(w, 404, "unknown action")
		}
		return
	}
	if r.Method != "POST" {
		writeError(w, 405, "method")
		return
	}
	switch action {
	case "start":
		a.State = "processing"
	case "reset":
		a = Optimization{}
	case "close":
		var in struct{ Reason string }
		if json.NewDecoder(io.LimitReader(r.Body, 4096)).Decode(&in) != nil || strings.TrimSpace(in.Reason) == "" || len([]rune(in.Reason)) > 200 {
			writeError(w, 400, "reason required")
			return
		}
		a.State = "closed"
		a.Reason = strings.TrimSpace(in.Reason)
	case "publish":
		if a.State != "processing" {
			writeError(w, 409, "start first")
			return
		}
		copyOrder := o
		copyOrder.ID += "-optimized"
		files, _, ok := s.receiveScanPDFs(w, r, copyOrder, true)
		if !ok {
			return
		}
		a.Mono, a.Dual, a.State = files["mono"], files["dual"], "ready"
	default:
		writeError(w, 404, "unknown action")
		return
	}
	if a.State == "ready" || a.State == "closed" {
		a.Finished = time.Now().Unix()
	}
	err := s.pay.store.update(id, func(c *PayOrder) error {
		if !optimizationPaid(*c) || c.Optimization != o.Optimization {
			return errors.New("changed")
		}
		c.Optimization = a
		return nil
	})
	if err != nil {
		if a.State == "ready" {
			os.Remove(a.Mono)
			os.Remove(a.Dual)
		}
		writeError(w, 409, "order changed")
		return
	}
	if a.Finished > 0 && a.Template != "" {
		o.ScanReminder = a.Template
		o.DeliveredAt = a.Finished
		remark := "译文已优化完成，请点击查看"
		if a.State == "closed" {
			remark = "优化评估已完成，请点击查看详情"
		}
		go s.sendResultReminder(o, remark)
	}
	writeJSON(w, 200, map[string]string{"state": a.State})
}
