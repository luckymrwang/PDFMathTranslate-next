package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"mime/multipart"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"
)

type PayService struct {
	cfg       *PayConfig
	store     *OrderStore
	client    *XPayClient
	sessions  *paySessions
	createMu  sync.Mutex
	locks     orderLocks
	referrals *ReferralStore
}

func (s *Server) payEnabled() bool { return s.pay != nil && s.pay.cfg.Enabled }

// Points and historical orders stay available when cash payment is disabled.
func (s *Server) ordersEnabled() bool {
	return s.pay != nil
}

func orderView(order PayOrder) map[string]any {
	return map[string]any{"id": order.ID, "state": order.State, "quantity": order.Quantity,
		"pages":          order.PageCount(),
		"document_pages": order.DocumentPages, "trial_credit_pages": order.TrialCredit, "upgrade_from": order.UpgradeFrom,
		"credit_pages": order.CreditPages, "points_covered_pages": order.CreditPages, "points_spent": order.CreditPoints,
		"scan_free_pages": order.ScanFreePages, "scan_discount_fen": order.ScanDiscount, "scanned": order.Scanned,
		"unit_price_fen": order.UnitPrice, "total_fen": order.Total,
		"engine": order.Engine, "name": order.Name, "lang_in": order.LangIn, "lang_out": order.LangOut,
		"task_id": paidStatusTaskID(order), "delivery": order.Delivery, "created_at": order.CreatedAt, "trial": order.Trial,
		"output": outputOrDefault(order.Output), "translate_figures": order.TranslateFigures}
}

// paidStatusTaskID is the opaque id the customer polls. Before the first
// upstream task exists, the durable order id fills that role.
func paidStatusTaskID(order PayOrder) string {
	if order.TaskID != "" {
		return order.TaskID
	}
	if order.State == "paid" || order.State == "submitted" {
		return order.ID
	}
	return ""
}

// Result formats a client may ask for. Translation runs once either way; "both"
// only renders and stores one more PDF, so all formats cost the same.
var outputModes = map[string]bool{"dual": true, "mono": true, "both": true}

// parseOutput validates a client's output mode; empty (older clients) means dual.
func parseOutput(value string) (string, bool) {
	if value == "" {
		return "dual", true
	}
	return value, outputModes[value]
}

func outputOrDefault(value string) string {
	if value == "" {
		return "dual"
	}
	return value
}

// outputParams sets the pdf2zh flags that pick which PDFs are generated.
func outputParams(params map[string]any, output string) {
	output = outputOrDefault(output)
	params["no_mono"] = output == "dual"
	params["no_dual"] = output == "mono"
}

// trialPages is how many leading pages a free trial translates.
const trialPages = 3

// trialEngine is the free engine used for trials; it is always configured.
const trialEngine = "Bing"

func paymentData(order PayOrder, appKey, sessionKey string) map[string]string {
	return map[string]string{"mode": "short_series_goods", "signData": order.SignData,
		"paySig":    payHMAC(appKey, "requestVirtualPayment&"+order.SignData),
		"signature": payHMAC(sessionKey, order.SignData)}
}

func (s *Server) handlePayConfig(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet {
		writeError(w, 405, "method not allowed")
		return
	}
	if !s.ordersEnabled() {
		writeJSON(w, 200, map[string]any{"enabled": false})
		return
	}
	enginePrices := map[string]int{}
	for engine, p := range s.pay.cfg.EngineProducts {
		enginePrices[engine] = p.Price
	}
	scanPrices := map[string]int{}
	for engine, p := range s.pay.cfg.ScanProducts {
		scanPrices[engine] = p.Price
	}
	openid, _ := r.Context().Value(ctxKeyOpenID).(string)
	wallet, err := s.pay.referrals.wallet(openid, time.Now())
	if err != nil {
		writeError(w, 500, "积分信息暂不可用")
		return
	}
	config := map[string]any{"enabled": s.payEnabled(), "trial_enabled": false, "standard_price_fen": s.pay.cfg.StandardPrice,
		"enhanced_price_fen": s.pay.cfg.EnhancedPrice, "engine_prices_fen": enginePrices,
		"scan_prices_fen": scanPrices, "scan_discount_percent": scanDiscountPercent, "scan_discount_cap_fen": scanDiscountCapFen,
		"ios_unit_fen": s.pay.cfg.IOSUnit, "ios_min_fen": iosMinFen,
		"trial_available": false, "trial_pages": trialPages, "trial_engine": trialEngine,
		"credit_pages": s.pay.referrals.credit(openid) / pointsPerPage}
	for key, value := range wallet {
		config[key] = value
	}
	writeJSON(w, 200, config)
}

// uploadFile is also used for server-side PDF inspection. Never send local
// file paths, translation credentials or detailed upstream errors to clients.
func (s *Server) uploadFile(ctx context.Context, endpoint, path, name string, params map[string]any, idempotencyKey string) ([]byte, error) {
	file, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer file.Close()
	reader, writer := io.Pipe()
	defer reader.Close()
	mw := multipart.NewWriter(writer)
	done := make(chan error, 1)
	go func() {
		part, err := mw.CreateFormFile("file", name)
		if err == nil {
			_, err = io.Copy(part, file)
		}
		if err == nil && params != nil {
			body, marshalErr := json.Marshal(params)
			if marshalErr != nil {
				err = marshalErr
			} else {
				err = mw.WriteField("data", string(body))
			}
		}
		if err == nil {
			err = mw.Close()
		}
		_ = writer.CloseWithError(err)
		done <- err
	}()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, s.pdf2zh.BaseURL+endpoint, reader)
	if err != nil {
		reader.Close()
		<-done
		return nil, err
	}
	req.Header.Set("Content-Type", mw.FormDataContentType())
	if idempotencyKey != "" {
		req.Header.Set("X-Idempotency-Key", idempotencyKey)
	}
	resp, err := s.pdf2zh.HTTP.Do(req)
	reader.Close()
	streamErr := <-done
	if err != nil {
		return nil, errors.New("python service unavailable")
	}
	defer resp.Body.Close()
	if streamErr != nil {
		return nil, errors.New("PDF transfer failed")
	}
	if resp.StatusCode == http.StatusConflict {
		return nil, errSubmitConflict
	}
	if resp.StatusCode == http.StatusUnprocessableEntity {
		var body struct {
			Detail any `json:"detail"`
		}
		if json.NewDecoder(io.LimitReader(resp.Body, 1<<16)).Decode(&body) == nil && body.Detail == alreadyTranslated {
			return nil, errAlreadyTranslated
		}
	}
	if resp.StatusCode != 200 {
		if resp.StatusCode >= 400 && resp.StatusCode < 500 {
			return nil, fmt.Errorf("%w: python rejected PDF or translation settings", errSubmitRejected)
		}
		return nil, errors.New("python service response uncertain")
	}
	return io.ReadAll(io.LimitReader(resp.Body, 1<<20))
}

func (s *Server) handlePayOrder(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeError(w, 405, "method not allowed")
		return
	}
	if !s.ordersEnabled() {
		writeError(w, 503, "订单服务暂未开放")
		return
	}
	sessionKey := s.pay.sessions.get(strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer "))
	openid, _ := r.Context().Value(ctxKeyOpenID).(string)
	if s.pay.store.recentOrderCount(openid) >= 10 {
		w.Header().Set("Retry-After", "60")
		writeError(w, 429, "操作过于频繁，请一分钟后重试")
		return
	}
	r.Body = http.MaxBytesReader(w, r.Body, maxPDFBytes+1<<20)
	if err := r.ParseMultipartForm(8 << 20); err != nil {
		if isBodyTooLarge(err) {
			s.logOversize(r, "upload", r.ContentLength)
		}
		writeError(w, 400, "PDF 最大 50 MB")
		return
	}
	defer r.MultipartForm.RemoveAll()
	file, header, err := r.FormFile("file")
	if err != nil {
		writeError(w, 400, "请选择 PDF 文件")
		return
	}
	defer file.Close()
	if header.Size > maxPDFBytes {
		s.logOversize(r, "upload", header.Size)
	}
	if header.Size <= 0 || header.Size > maxPDFBytes || !strings.EqualFold(filepath.Ext(header.Filename), ".pdf") {
		writeError(w, 400, "请选择不超过 50 MB 的 PDF")
		return
	}
	var data struct {
		Engine   string `json:"engine"`
		LangIn   string `json:"lang_in"`
		LangOut  string `json:"lang_out"`
		Platform string `json:"platform"`
		Trial    bool   `json:"trial"`
		Output   string `json:"output"`
		// TranslateFigures also translates text inside charts and diagrams.
		TranslateFigures bool `json:"translate_figures"`
	}
	if json.Unmarshal([]byte(r.FormValue("data")), &data) != nil {
		writeError(w, 400, "invalid settings")
		return
	}
	output, ok := parseOutput(data.Output)
	if !ok {
		writeError(w, 400, "输出格式无效")
		return
	}
	if data.Trial {
		writeError(w, 400, "免费试译已停用，请使用积分翻译")
		return
	}
	if _, ok := availableEngines()[data.Engine]; !ok {
		writeError(w, 400, "翻译引擎未配置")
		return
	}
	validLanguages := map[string]bool{"zh": true, "en": true, "ja": true, "ko": true, "fr": true, "de": true, "es": true}
	if !validLanguages[data.LangIn] || !validLanguages[data.LangOut] || data.LangIn == data.LangOut {
		writeError(w, 400, "请选择不同的源语言与目标语言")
		return
	}
	staged, err := os.CreateTemp(filepath.Join(s.pay.store.dir, "uploads"), ".upload-*.pdf")
	if err != nil {
		writeError(w, 500, "无法保存文件")
		return
	}
	stagedPath := staged.Name()
	saved := false
	defer func() {
		staged.Close()
		if !saved {
			os.Remove(stagedPath)
		}
	}()
	hash := sha256.New()
	_, err = io.Copy(io.MultiWriter(staged, hash), file)
	if err == nil {
		err = staged.Sync()
	}
	if err == nil {
		err = staged.Close()
	}
	if err != nil {
		writeError(w, 500, "无法保存文件")
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), defaultSubmitTimeout)
	defer cancel()
	raw, err := s.uploadFile(ctx, "/v1/pdf/inspect", stagedPath, header.Filename,
		map[string]any{"lang_in": data.LangIn, "lang_out": data.LangOut, "translate_engine_settings": availableEngines()[data.Engine]}, "")
	var inspected struct {
		Pages   int  `json:"page_count"`
		Scanned bool `json:"scanned"`
	}
	if err != nil || json.Unmarshal(raw, &inspected) != nil || inspected.Pages <= 0 || inspected.Pages > 1000 {
		if errors.Is(err, errAlreadyTranslated) {
			writeError(w, 422, msgAlreadyTranslated)
			return
		}
		writeError(w, 422, "PDF 无法读取或翻译引擎暂不可用，请检查文件及引擎配置")
		return
	}
	id, err := newTradeNo()
	if err != nil {
		writeError(w, 500, "无法创建订单")
		return
	}
	order := PayOrder{ID: id, OpenID: openid,
		Pages: inspected.Pages, Engine: data.Engine,
		LangIn: data.LangIn, LangOut: data.LangOut, FilePath: stagedPath,
		FileHash: hex.EncodeToString(hash.Sum(nil)), Name: filepath.Base(header.Filename),
		State: "pending", CreatedAt: time.Now().Unix(), Attach: id, Output: output, Scanned: inspected.Scanned,
		TranslateFigures: data.TranslateFigures}
	free := s.scanDiscountFor(order.Engine, inspected.Pages)
	if err := s.pay.store.addPurchase(&order, inspected.Pages, free, func(o *PayOrder, remaining int) error {
		return s.pricePurchase(o, remaining, data.Platform, sessionKey)
	}); err != nil {
		writePurchaseError(w, err)
		return
	}
	saved = true
	logScannedOrder(order)
	out := map[string]any{"order": orderView(order)}
	if order.Total != 0 {
		out["payData"] = paymentData(order, s.pay.cfg.AppKey, sessionKey)
	}
	addScanHint(out, order.Scanned)
	writeJSON(w, 200, out)
}

func (s *Server) handlePayOrders(w http.ResponseWriter, r *http.Request) {
	if !s.ordersEnabled() {
		writeError(w, 503, "虚拟支付尚未配置")
		return
	}
	openid, _ := r.Context().Value(ctxKeyOpenID).(string)
	id := strings.TrimPrefix(r.URL.Path, "/pay/orders/")
	if r.URL.Path == "/pay/orders" {
		if r.Method != http.MethodGet {
			writeError(w, 405, "method not allowed")
			return
		}
		orders := make([]map[string]any, 0)
		for _, order := range s.pay.store.all() {
			// Unpaid closed orders (cancelled or abandoned payments) are not shown to users.
			if order.OpenID == openid && !(order.State == "closed" && order.WxOrderID == "") {
				orders = append(orders, orderView(order))
			}
		}
		writeJSON(w, 200, map[string]any{"orders": orders})
		return
	}
	start := strings.HasSuffix(id, "/start")
	if start {
		id = strings.TrimSuffix(id, "/start")
	}
	cancelling := strings.HasSuffix(id, "/cancel")
	if cancelling {
		id = strings.TrimSuffix(id, "/cancel")
	}
	order, ok := s.pay.store.get(id)
	if !ok || order.OpenID != openid {
		writeError(w, 404, "订单不存在")
		return
	}
	if !order.Trial && order.Total > 0 && !s.payEnabled() {
		writeError(w, 503, "付费翻译暂未开放")
		return
	}
	if cancelling && r.Method == http.MethodPost {
		if err := s.closePendingOrder(r.Context(), id); err != nil {
			writeError(w, 502, "暂时无法确认付款状态，请稍后刷新")
			return
		}
		order, _ = s.pay.store.get(id)
		writeJSON(w, 200, orderView(order))
		return
	}
	if start && r.Method == http.MethodPost {
		taskID, err := s.startPaidOrder(r.Context(), id)
		if err != nil {
			log.Printf("paid translation start failed (order=%s, state=%s): %v", id, order.State, err)
			current, _ := s.pay.store.get(id)
			switch {
			case current.Delivery == "failed":
				writeError(w, 409, paidFailureMessage(current))
			case current.State != "paid" && current.State != "submitted":
				writeError(w, 409, "订单尚未支付")
			default:
				// Transient: the client retries, and startPaidOrder is idempotent per order.
				writeError(w, 503, "翻译服务暂不可用，正在重试")
			}
			return
		}
		writeJSON(w, 200, map[string]string{"id": taskID})
		return
	}
	if !start && r.Method == http.MethodGet {
		writeJSON(w, 200, orderView(order))
		return
	}
	writeError(w, 405, "method not allowed")
}

func (s *Server) handlePayQuery(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeError(w, 405, "method not allowed")
		return
	}
	if !s.ordersEnabled() {
		writeError(w, 503, "虚拟支付尚未配置")
		return
	}
	var req struct {
		ID string `json:"order_id"`
	}
	if json.NewDecoder(http.MaxBytesReader(w, r.Body, 4096)).Decode(&req) != nil {
		writeError(w, 400, "invalid order")
		return
	}
	order, ok := s.pay.store.get(req.ID)
	openid, _ := r.Context().Value(ctxKeyOpenID).(string)
	if !ok || order.OpenID != openid {
		writeError(w, 404, "订单不存在")
		return
	}
	if !order.Trial && order.Total > 0 && !s.payEnabled() {
		writeError(w, 503, "付费翻译暂未开放")
		return
	}
	if order.State == "pending" && time.Now().Unix()-order.LastQuery >= 10 {
		if err := s.reconcileOrder(r.Context(), order.ID); err != nil {
			log.Printf("virtual payment query failed (order=%s): %v", order.ID, err)
			var apiErr *wechatAPIError
			switch {
			case errors.As(err, &apiErr) && apiErr.Operation == "/xpay/query_order":
				// The platform has no record of an order the user never paid. Keep it
				// pending (the reconciler closes it on expiry) and throttle re-queries.
				_ = s.pay.store.update(order.ID, func(current *PayOrder) error {
					current.LastQuery = time.Now().Unix()
					return nil
				})
			case errors.As(err, &apiErr):
				writeJSON(w, 502, map[string]any{
					"error":             fmt.Sprintf("微信查单失败（错误码 %d），请检查服务器配置", apiErr.Code),
					"wechat_error_code": apiErr.Code,
				})
				return
			default:
				writeError(w, 502, "微信查单暂不可用，请稍后重试")
				return
			}
		}
	}
	order, _ = s.pay.store.get(order.ID)
	writeJSON(w, 200, orderView(order))
}

// Grant only this PDF's translation entitlement. No coins, balance or client
// success flag can grant it. Persist the platform ID before acknowledging.
func (s *Server) grantOrder(id string, verified queriedOrder) error {
	paidNow := false
	err := s.pay.store.update(id, func(order *PayOrder) error {
		if verified.ID != order.ID || verified.EnvType != 1 {
			return errors.New("platform order identity mismatch")
		}
		// An unpaid closed order need not have a platform payment number.
		if verified.Status == 6 && (order.State == "pending" || order.State == "closed") {
			order.State = "closed"
			order.PaymentClosed = true
			return nil
		}
		if verified.WxID == "" {
			return errors.New("missing platform payment identity")
		}
		if order.WxOrderID != "" && order.WxOrderID != verified.WxID {
			return errors.New("platform id changed")
		}
		if verified.Status == 5 || verified.Status == 8 {
			order.State = "refunded"
			order.WxOrderID = verified.WxID
			return nil
		}
		if verified.Status != 2 && verified.Status != 3 && verified.Status != 4 {
			return errors.New("order not paid")
		}
		if verified.OrderFee != order.Total || verified.PaidFee != order.Total {
			return errors.New("payment amount mismatch")
		}
		if order.State == "refunded" || order.PaymentClosed || order.CreditReturned {
			return errors.New("released order cannot be fulfilled")
		}
		order.WxOrderID = verified.WxID
		// A locally closed order the platform reports as paid was paid late; honour it.
		if order.State == "pending" || order.State == "closed" {
			order.State = "paid"
			order.PaidAt = time.Now().Unix()
			paidNow = true
		}
		return nil
	})
	if err == nil && paidNow {
		// Both the payment callback and reconciliation land here; only the first
		// transition to paid reports the sale.
		if order, ok := s.pay.store.get(id); ok {
			s.notify(fmt.Sprintf("新付费订单 ¥%.2f", float64(order.Total)/100), orderSummary(order)+"\n"+s.todaySales(time.Now()))
		}
	}
	return err
}

// closePendingOrder closes an unpaid order after a user cancel or timeout.
// Network failures leave it pending; a later platform payment revives it.
func (s *Server) closePendingOrder(ctx context.Context, id string) error {
	order, ok := s.pay.store.get(id)
	if !ok || order.State != "pending" {
		return nil
	}
	verified, err := s.pay.client.query(ctx, order)
	var apiErr *wechatAPIError
	if err != nil && !(errors.As(err, &apiErr) && apiErr.Operation == "/xpay/query_order") {
		return err
	}
	if err == nil && verified.Status != 0 && verified.Status != 1 && verified.Status != 6 {
		return s.reconcileOrder(ctx, id)
	}
	return s.pay.store.update(id, func(current *PayOrder) error {
		if current.State == "pending" {
			current.State = "closed"
			current.PaymentClosed = err == nil && verified.Status == 6 && verified.ID == current.ID && verified.EnvType == 1
		}
		return nil
	})
}

func (s *Server) reconcileOrder(ctx context.Context, id string) error {
	order, ok := s.pay.store.get(id)
	if !ok {
		return errors.New("order not found")
	}
	if order.Trial || (order.Total == 0 && order.CreditPoints > 0) {
		return nil
	}
	verified, err := s.pay.client.query(ctx, order)
	if err != nil {
		return err
	}
	if verified.ID != order.ID {
		return errors.New("platform order mismatch")
	}
	if err := s.pay.store.update(id, func(current *PayOrder) error { current.LastQuery = time.Now().Unix(); return nil }); err != nil {
		return err
	}
	if verified.Status == 0 || verified.Status == 1 {
		return nil
	}
	if err := s.grantOrder(id, verified); err != nil {
		return err
	}
	order, _ = s.pay.store.get(id)
	if order.State == "refunded" {
		if order.TaskID != "" {
			resp, err := s.pdf2zh.Request(ctx, http.MethodDelete, "/v1/translate/"+order.TaskID)
			if err == nil {
				resp.Body.Close()
			}
		}
		return nil
	}
	if order.State == "closed" {
		return nil
	}
	if !order.Provided {
		if err := s.pay.client.provided(ctx, order); err != nil {
			return err
		}
		if err := s.pay.store.update(id, func(current *PayOrder) error { current.Provided = true; return nil }); err != nil {
			return err
		}
	}
	return nil
}

var errSubmitRejected = errors.New("translation submission rejected")

func (s *Server) startPaidOrder(ctx context.Context, id string) (string, error) {
	unlock, _ := s.pay.locks.acquire(id, true)
	defer unlock()
	return s.startPaidOrderLocked(ctx, id)
}

// startPaidOrderLocked requires the caller to hold the order lock.
func (s *Server) startPaidOrderLocked(ctx context.Context, id string) (string, error) {
	for {
		order, ok := s.pay.store.get(id)
		if !ok || order.CreditReturned || (order.State != "paid" && order.State != "submitted") {
			return "", errors.New("unpaid order")
		}
		if order.Delivery == "failed" {
			return "", errors.New("paid translation failed")
		}
		now := time.Now().Unix()
		if order.RetryAt > now {
			return paidStatusTaskID(order), nil
		}
		if order.RetryAt > 0 {
			// A queued retry is due. The old task id stays usable by polling
			// clients while TaskHistory supplies the next idempotency attempt.
			err := s.pay.store.update(id, func(current *PayOrder) error {
				if current.State == "refunded" {
					return errors.New("order refunded")
				}
				if current.TaskID != "" {
					current.TaskHistory = append(current.TaskHistory, current.TaskID)
				}
				current.TaskID = ""
				current.RetryAt = 0
				current.RetryReason = ""
				return nil
			})
			if err != nil {
				return "", err
			}
			continue
		}
		if order.TaskID != "" {
			s.tasks.set(order.TaskID, order.OpenID)
			return order.TaskID, nil
		}
		if routeToScanWorker(order) {
			return s.queueScanOrder(order)
		}
		if order.Scanned && order.Attempts == 0 {
			next := "等它失败后我会再通知你，届时在 Mac 上执行 " + macCommand("adopt "+order.ID) + " 即可。"
			if pointsOnly(order) {
				next = "积分订单失败后会自动退回积分，并提示用户换 GPT 引擎重新下单，无需处理。"
			}
			s.notify("扫描件用 "+order.Engine+" 下单，自动翻译大概率失败（先不用处理）", orderSummary(order)+
				"\n"+order.Engine+" 读不了图片里的文字；"+next)
		}
		taskID, err := s.submitPaidOrder(ctx, order)
		if errors.Is(err, errAlreadyTranslated) {
			return "", s.failPaidOrder(order.ID, alreadyTranslated)
		}
		if errors.Is(err, errSubmitConflict) {
			// The worker confirmed that the task bound to this attempt's key is
			// gone, so the next attempt can safely use a fresh key.
			if err := s.queuePaidRetry(order.ID, "submission_conflict", true); err != nil {
				return "", err
			}
		} else if errors.Is(err, errSubmitRejected) {
			// A confirmed rejection/local preflight failure created no task. Back
			// off durably and use a fresh key on the next submission.
			if err := s.queuePaidRetry(order.ID, "submission_rejected", true); err != nil {
				return "", err
			}
		} else if err != nil {
			// Transport errors, 5xx responses, malformed success and persistence failures
			// may hide a live task. Preserve its key until the worker resolves the outcome.
			if err := s.queuePaidRetry(order.ID, "submission_uncertain", false); err != nil {
				return "", err
			}
		} else {
			return taskID, nil
		}
		current, _ := s.pay.store.get(order.ID)
		return paidStatusTaskID(current), nil
	}
}

func (s *Server) submitPaidOrder(ctx context.Context, order PayOrder) (string, error) {
	settings, ok := availableEngines()[order.Engine]
	if !ok {
		return "", fmt.Errorf("%w: engine unavailable", errSubmitRejected)
	}
	file, err := os.Open(order.FilePath)
	if err != nil {
		return "", fmt.Errorf("%w: source unavailable", errSubmitRejected)
	}
	hash := sha256.New()
	_, err = io.Copy(hash, file)
	file.Close()
	if err != nil || hex.EncodeToString(hash.Sum(nil)) != order.FileHash {
		return "", fmt.Errorf("%w: order file changed", errSubmitRejected)
	}
	key := "virtualpay:" + order.ID
	if order.Attempts > 0 {
		key += ":" + strconv.Itoa(order.Attempts)
	}
	ctx, cancel := context.WithTimeout(ctx, defaultSubmitTimeout)
	defer cancel()
	params := map[string]any{"lang_in": order.LangIn, "lang_out": order.LangOut, "qps": 4,
		"skip_image_translation": !order.TranslateFigures, "translate_engine_settings": settings}
	if termSettings := termExtractionSettingsFor(order.Engine); termSettings != nil {
		params["term_extraction_engine_settings"] = termSettings
	}
	outputParams(params, order.Output)
	if order.Trial {
		pages := order.PageCount()
		if pages < 1 || pages > trialPages {
			pages = trialPages
		}
		params["pages"] = "1-" + strconv.Itoa(pages)
		params["only_include_translated_page"] = true
	}
	body, err := s.uploadFile(ctx, "/v1/translate", order.FilePath, order.Name, params, key)
	if err != nil {
		return "", err
	}
	var result struct {
		ID string `json:"id"`
	}
	if json.Unmarshal(body, &result) != nil || result.ID == "" {
		return "", errors.New("invalid task response")
	}
	err = s.pay.store.update(order.ID, func(current *PayOrder) error {
		if current.State == "refunded" {
			return errors.New("order refunded")
		}
		current.State = "submitted"
		current.TaskID = result.ID
		current.RetryAt = 0
		current.RetryReason = ""
		if current.TranslationStartedAt == 0 {
			current.TranslationStartedAt = time.Now().Unix()
		}
		return nil
	})
	if err != nil {
		current, _ := s.pay.store.get(order.ID)
		if current.State == "refunded" {
			s.deleteUpstreamTask(ctx, result.ID)
		}
		return "", err
	}
	s.tasks.set(result.ID, order.OpenID)
	return result.ID, nil
}

// latePaymentWindow bounds how long a closed order is still polled for a late payment.
const latePaymentWindow = 7 * 24 * time.Hour

// onceLogged keeps a retry that can never succeed (an order WeChat no longer knows)
// from writing the same line every few minutes for weeks.
var onceLogged sync.Map

func logOnce(key, format string, args ...any) {
	if _, seen := onceLogged.LoadOrStore(key, true); seen {
		return
	}
	log.Printf(format, args...)
}

func (s *Server) runPayReconciliation(ctx context.Context) {
	round := 0
	reportDay := initialReportDay(time.Now())
	recoverOrders := func() {
		queryWeChat := round%5 == 0
		round++
		for _, order := range s.pay.store.all() {
			if !order.Trial && order.Total > 0 && !s.payEnabled() {
				continue
			}
			if ctx.Err() != nil {
				return
			}
			s.settleReferrals(order)
			if order.Delivery == "archived" && s.storage != nil && order.MonoKey == "" && order.DualKey == "" {
				if unlock, ok := s.pay.locks.acquire(order.ID, false); ok {
					uploadCtx, cancel := context.WithTimeout(ctx, 5*time.Minute)
					if err := s.uploadArchived(uploadCtx, order.ID); err != nil {
						log.Printf("result upload to object storage failed (order=%s): %v", order.ID, err)
					}
					cancel()
					unlock()
				}
			}
			// A closed order is polled for a payment that landed late, but only for a
			// while: WeChat drops old orders and then rejects every query for good.
			if queryWeChat && order.State == "closed" && !order.PaymentClosed && order.Total > 0 &&
				time.Since(time.Unix(order.CreatedAt, 0)) < latePaymentWindow {
				checkCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
				if err := s.reconcileOrder(checkCtx, order.ID); err != nil {
					logOnce("closed:"+order.ID, "closed order reconcile failed (order=%s): %v", order.ID, err)
				}
				cancel()
				order, _ = s.pay.store.get(order.ID)
			}
			if order.Delivery != "" || order.State == "closed" || order.State == "refunded" {
				cleanCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
				if err := s.expireOrder(cleanCtx, order.ID); err != nil {
					log.Printf("retention cleanup failed (order=%s): %v", order.ID, err)
				}
				cancel()
				continue
			}
			if order.State == "pending" && time.Since(time.Unix(order.CreatedAt, 0)) > pendingOrderTTL {
				checkCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
				if err := s.closePendingOrder(checkCtx, order.ID); err != nil {
					log.Printf("virtual payment expiry check failed (order=%s): %v", order.ID, err)
				}
				cancel()
				continue
			}
			// Trials and fully credited orders never went through WeChat payment.
			if queryWeChat && !order.Trial && order.Total > 0 && (order.State == "pending" || order.State == "paid" || order.State == "submitted") {
				checkCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
				if err := s.reconcileOrder(checkCtx, order.ID); err != nil {
					log.Printf("virtual payment reconcile failed (order=%s): %v", order.ID, err)
				}
				cancel()
			}
			fresh, _ := s.pay.store.get(order.ID)
			if fresh.State == "paid" || fresh.State == "submitted" {
				advanceCtx, cancel := context.WithTimeout(ctx, defaultSubmitTimeout)
				if err := s.advancePaidOrder(advanceCtx, fresh.ID, true); err != nil {
					log.Printf("paid translation delivery pending (order=%s): %v", fresh.ID, err)
				}
				cancel()
			}
		}
		s.reconcileScanQueue()
		s.watchAzure(ctx, time.Now())
		reportDay = s.maybeDailyReport(time.Now(), reportDay)
	}
	recoverOrders()
	// Poll often enough to archive results well within the worker's task TTL.
	ticker := time.NewTicker(time.Minute)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			recoverOrders()
		}
	}
}

func (s *Server) taskRefunded(taskID string) bool {
	order, ok := s.paidOrderForTask(taskID)
	return ok && order.State == "refunded"
}

func (s *Server) resumePaid(id string) {
	ctx, cancel := context.WithTimeout(context.Background(), defaultSubmitTimeout)
	defer cancel()
	if _, err := s.startPaidOrder(ctx, id); err != nil {
		log.Printf("paid translation submission failed (order=%s)", id)
	}
}

var errCashDisabled = errors.New("付费翻译暂未开放，积分不足以抵扣全文")
var errPaymentSession = errors.New("请重新登录后支付")

// scanDiscountFor is the free pages a GPT order gets when it is not bought as the
// discounted 8 折 product (past the cap). The client's preview uses the same rule.
func (s *Server) scanDiscountFor(engine string, pages int) int {
	_, _, free := s.pay.cfg.scanDeal(engine, pages)
	return free
}

func (s *Server) pricePurchase(o *PayOrder, remaining int, platform, session string) error {
	if remaining == 0 {
		o.State, o.Provided = "paid", true
		return nil
	}
	if !s.payEnabled() {
		return errCashDisabled
	}
	if session == "" {
		return errPaymentSession
	}
	ios := platform == "ios"
	o.ProductID, o.UnitPrice, o.Quantity, o.Total = s.pay.cfg.orderAmounts(o.Engine, remaining, ios)
	if isScanEngine(o.Engine) {
		_, full := s.pay.cfg.productFor(o.Engine)
		// Free pages were already left out of remaining; a scan product is bought instead.
		if product, unit, free := s.pay.cfg.scanDeal(o.Engine, remaining); product != "" && free == 0 && o.ScanFreePages == 0 {
			o.ProductID, o.UnitPrice, o.Quantity, o.Total = s.pay.cfg.amounts(product, unit, remaining, ios)
			o.ScanDiscount = remaining * (full - unit)
		} else {
			o.ScanDiscount = o.ScanFreePages * full
		}
	}
	if o.Total > 10000000 {
		return errOrderAmountLimit
	}
	raw, err := json.Marshal(map[string]any{"offerId": s.pay.cfg.OfferID, "buyQuantity": o.Quantity, "env": 0, "currencyType": "CNY", "productId": o.ProductID, "goodsPrice": o.UnitPrice, "outTradeNo": o.ID, "attach": o.Attach})
	o.SignData = string(raw)
	return err
}
func writePurchaseError(w http.ResponseWriter, err error) {
	switch {
	case errors.Is(err, errCashDisabled):
		writeError(w, 503, err.Error())
	case errors.Is(err, errPaymentSession):
		writeError(w, 401, err.Error())
	case errors.Is(err, errOrderAmountLimit):
		writeError(w, 400, err.Error())
	default:
		writeError(w, 500, "订单保存失败")
	}
}
