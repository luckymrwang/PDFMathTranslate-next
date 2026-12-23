package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"log"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"strings"
	"time"
)

const (
	paidFastReminderDelay = 5
)

func (order PayOrder) hasPaidReminder() bool {
	return !order.Trial && order.Total > 0
}

func (s *Server) addReminderStatus(out map[string]any, order PayOrder) {
	out["reminder_template"] = s.scanTemplate(order, time.Now().Unix())
	out["reminder_enabled"] = order.ScanReminder != ""
	out["reminder_before_ads"] = order.hasPaidReminder()
}

func (s *Server) scanTemplate(order PayOrder, now int64) string {
	start, delay := order.TranslationStartedAt, int64(45)
	if order.Scanned || order.ScanWorker {
		delay = 60
		if start == 0 {
			start = order.ScanQueuedAt
		}
	}
	// Any paid order gets the quick reminder. Trial and zero-total orders keep
	// the normal delay so the existing free-flow behavior is unchanged.
	if order.hasPaidReminder() {
		delay = paidFastReminderDelay
	}
	if order.State != "submitted" || order.CreditReturned || order.Delivery != "" || start <= 0 || now-start < delay {
		return ""
	}
	if msg := s.scanMessage.Load(); msg != nil {
		return msg.id
	}
	return ""
}

func (s *Server) subscribeScan(w http.ResponseWriter, r *http.Request, order PayOrder) {
	var input struct {
		Template string `json:"template"`
	}
	if json.NewDecoder(io.LimitReader(r.Body, 1024)).Decode(&input) != nil || input.Template == "" {
		writeError(w, 400, "提醒模板不可用")
		return
	}
	err := s.pay.store.update(order.ID, func(current *PayOrder) error {
		if input.Template != s.scanTemplate(*current, time.Now().Unix()) || current.TaskID != order.TaskID {
			return errors.New("任务已结束")
		}
		current.ScanReminder = input.Template
		return nil
	})
	if err != nil {
		writeError(w, 409, "无法开启提醒，请刷新任务状态")
		return
	}
	writeJSON(w, 200, map[string]bool{"enabled": true})
}

const defaultScanTemplate = "dDQ8eaz1SplebR4bYg1CVY0g6Y9cz2rYcoRPQEwfsOs"

type scanMessage struct {
	id     string
	fields map[string]string
}

var scanField = regexp.MustCompile(`(文档名字|翻译状态|时间|备注)\s*[:：]?\s*\{\{([a-z]+[0-9]+)\.DATA\}\}`)

func (s *Server) initScanReminder() {
	id, set := os.LookupEnv("WECHAT_SCAN_TEMPLATE_ID")
	if !set && s.cfg.AppID == defaultAppID {
		id = defaultScanTemplate
	}
	id = strings.TrimSpace(id)
	if id == "" {
		return
	}
	for {
		msg, err := s.pay.client.loadScanMessage(id)
		if err == nil {
			s.scanMessage.Store(msg)
			log.Print("scan reminder template ready")
			return
		}
		log.Printf("scan reminder unavailable: %v", err)
		time.Sleep(5 * time.Minute)
	}
}

func (client *XPayClient) loadScanMessage(id string) (*scanMessage, error) {
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	token, err := client.accessToken(ctx)
	if err != nil {
		return nil, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, client.BaseURL+"/wxaapi/newtmpl/gettemplate?access_token="+url.QueryEscape(token), nil)
	if err != nil {
		return nil, errors.New("invalid template request")
	}
	resp, err := client.HTTP.Do(req)
	if err != nil {
		return nil, errors.New("template service unavailable")
	}
	defer resp.Body.Close()
	var out struct {
		Code int `json:"errcode"`
		Data []struct {
			ID      string `json:"priTmplId"`
			Content string
			Type    int
		}
	}
	if resp.StatusCode != 200 || json.NewDecoder(io.LimitReader(resp.Body, 1<<20)).Decode(&out) != nil {
		return nil, errors.New("invalid template response")
	}
	if out.Code != 0 {
		return nil, &wechatAPIError{Operation: "gettemplate", Code: out.Code}
	}
	for _, item := range out.Data {
		if item.ID != id || item.Type != 2 {
			continue
		}
		fields := map[string]string{}
		for _, pair := range scanField.FindAllStringSubmatch(item.Content, -1) {
			fields[pair[1]] = pair[2]
		}
		if len(fields) != 4 || strings.Count(item.Content, "{{") != 4 {
			return nil, errors.New("unexpected translation template fields")
		}
		return &scanMessage{id, fields}, nil
	}
	return nil, errors.New("one-time template not found")
}

func (m *scanMessage) data(o PayOrder) map[string]map[string]string {
	name := []rune(strings.TrimSpace(o.Name))
	if len(name) == 0 {
		name = []rune("PDF 文档")
	}
	if len(name) > 20 {
		name = append(name[:19], '…')
	}
	delivered := time.Unix(o.DeliveredAt, 0).In(time.FixedZone("CST", 8*3600))
	return map[string]map[string]string{
		m.fields["文档名字"]: {"value": string(name)},
		m.fields["翻译状态"]: {"value": "翻译完成"},
		m.fields["时间"]:   {"value": delivered.Format("2006-01-02 15:04")},
		m.fields["备注"]:   {"value": "译文已生成，点击查看并下载"},
	}
}

func (s *Server) notifyTranslationReady(id string) {
	// Re-read after commit: the user may have subscribed during the download.
	if order, ok := s.pay.store.get(id); ok && order.ScanReminder != "" && order.Delivery == "archived" && order.State == "submitted" && !order.CreditReturned {
		go s.sendScanReminder(order)
	}
}

func (s *Server) sendScanReminder(o PayOrder) { s.sendResultReminder(o, "") }
func (s *Server) sendResultReminder(o PayOrder, remark string) {
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	client := s.pay.client
	msg := s.scanMessage.Load()
	if msg == nil || msg.id != o.ScanReminder {
		var err error
		msg, err = client.loadScanMessage(o.ScanReminder)
		if err != nil {
			log.Printf("scan reminder template unavailable order=%s", o.ID)
			return
		}
	}
	token, err := client.accessToken(ctx)
	if err != nil {
		log.Printf("scan reminder token unavailable order=%s", o.ID)
		return
	}
	data := msg.data(o)
	if remark != "" {
		data[msg.fields["备注"]]["value"] = remark
		if strings.HasPrefix(remark, "优化评估") {
			data[msg.fields["翻译状态"]]["value"] = "评估完成"
		}
	}
	body, _ := json.Marshal(map[string]any{"touser": o.OpenID, "template_id": o.ScanReminder, "page": "pages/history/history?tab=orders", "data": data})
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, client.BaseURL+"/cgi-bin/message/subscribe/send?access_token="+url.QueryEscape(token), bytes.NewReader(body))
	if err != nil {
		return
	}
	req.Header.Set("Content-Type", "application/json")
	resp, err := client.HTTP.Do(req)
	if err != nil {
		log.Printf("scan reminder request failed order=%s", o.ID)
		return
	}
	defer resp.Body.Close()
	var result struct {
		Code *int `json:"errcode"`
	}
	if resp.StatusCode != 200 || json.NewDecoder(io.LimitReader(resp.Body, 65536)).Decode(&result) != nil || result.Code == nil {
		log.Printf("invalid scan reminder response order=%s", o.ID)
		return
	}
	if *result.Code != 0 {
		log.Printf("scan reminder rejected order=%s code=%d", o.ID, *result.Code)
	}
}
