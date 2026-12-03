package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

type preparedPDF struct {
	Owner, Path, Name, Hash string
	Pages                   int
	Expires                 time.Time
	// Scanned marks an image-only PDF; it is ordered normally but may need manual work.
	Scanned bool
}

type preparedFiles struct {
	sync.Mutex
	files map[string]preparedPDF
}

// Credentials are process-local. Reclaim only our preparation files on restart;
// independent .order-* links remain owned by the durable order store.
func cleanupPreparedFiles(dir string) error {
	entries, err := os.ReadDir(dir)
	if err != nil {
		return err
	}
	for _, entry := range entries {
		if !entry.IsDir() && strings.HasPrefix(entry.Name(), ".prepare-") && strings.HasSuffix(entry.Name(), ".pdf") {
			if err := os.Remove(filepath.Join(dir, entry.Name())); err != nil {
				return err
			}
		}
	}
	return nil
}

func (s *Server) checkEngine(ctx context.Context, engine string) error {
	settings, ok := availableEngines()[engine]
	if !ok {
		return errors.New("engine not configured")
	}
	body, _ := json.Marshal(map[string]any{"translate_engine_settings": settings})
	ctx, cancel := context.WithTimeout(ctx, defaultSubmitTimeout)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, s.pdf2zh.BaseURL+"/v1/engine/check", bytes.NewReader(body))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	resp, err := s.pdf2zh.HTTP.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return errors.New("engine unavailable")
	}
	return nil
}

func (s *Server) handleEngineCheck(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeError(w, 405, "method not allowed")
		return
	}
	var input struct {
		Engine string `json:"engine"`
	}
	if json.NewDecoder(http.MaxBytesReader(w, r.Body, 4096)).Decode(&input) != nil {
		writeError(w, 400, "invalid settings")
		return
	}
	if s.checkEngine(r.Context(), input.Engine) != nil {
		writeError(w, 503, "翻译引擎暂不可用")
		return
	}
	writeJSON(w, 200, map[string]bool{"ready": true})
}

func (s *Server) handlePreparePDF(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeError(w, 405, "method not allowed")
		return
	}
	if !s.ordersEnabled() {
		writeError(w, 503, "虚拟支付尚未配置")
		return
	}
	owner, _ := r.Context().Value(ctxKeyOpenID).(string)
	r.Body = http.MaxBytesReader(w, r.Body, maxPDFBytes+1<<20)
	if err := r.ParseMultipartForm(8 << 20); err != nil {
		if isBodyTooLarge(err) {
			s.logOversize(r, "upload", r.ContentLength)
		}
		writeError(w, 400, "PDF 最大 30 MB")
		return
	}
	defer r.MultipartForm.RemoveAll()
	file, header, err := r.FormFile("file")
	if err != nil {
		writeError(w, 400, "请选择 PDF 文件")
		return
	}
	defer file.Close()
	// wx.uploadFile uses a temporary basename; preserve the original display name separately.
	displayName := filepath.Base(header.Filename)
	if raw := r.FormValue("data"); raw != "" {
		var metadata struct {
			FileName string `json:"file_name"`
		}
		if len(raw) > 4096 || json.Unmarshal([]byte(raw), &metadata) != nil {
			writeError(w, 400, "invalid file metadata")
			return
		}
		if metadata.FileName != "" {
			displayName = filepath.Base(strings.ReplaceAll(metadata.FileName, "\\", "/"))
			if len(displayName) > 1024 || strings.ContainsAny(displayName, "\r\n\x00") || !strings.EqualFold(filepath.Ext(displayName), ".pdf") {
				writeError(w, 400, "invalid PDF name")
				return
			}
		}
	}
	if header.Size > maxPDFBytes {
		s.logOversize(r, "upload", header.Size)
	}
	if header.Size <= 0 || header.Size > maxPDFBytes || !strings.EqualFold(filepath.Ext(header.Filename), ".pdf") {
		writeError(w, 400, "请选择不超过 30 MB 的 PDF")
		return
	}
	// Reserve a slot before disk/network work to bound concurrent uploads per user.
	var random [32]byte
	if _, err = rand.Read(random[:]); err != nil {
		writeError(w, 500, "无法准备文件")
		return
	}
	id := hex.EncodeToString(random[:])
	s.prepared.Lock()
	if s.prepared.files == nil {
		s.prepared.files = make(map[string]preparedPDF)
	}
	count := 0
	oldestID := ""
	var oldestExpiry time.Time
	for key, f := range s.prepared.files {
		if f.Owner == owner {
			count++
			// Completed preparations are replaceable cache entries, not active uploads.
			if f.Path != "" && (oldestID == "" || f.Expires.Before(oldestExpiry)) {
				oldestID, oldestExpiry = key, f.Expires
			}
		}
	}
	if count >= 5 && oldestID != "" {
		// Paid orders have their own hard links; eviction cannot remove their PDFs.
		old := s.prepared.files[oldestID]
		if err := os.Remove(old.Path); err == nil || os.IsNotExist(err) {
			delete(s.prepared.files, oldestID)
			count--
		}
	}
	if count >= 5 || len(s.prepared.files) >= 100 {
		s.prepared.Unlock()
		writeError(w, 429, "同时上传的文件过多，请等待当前上传完成后重试")
		return
	}
	s.prepared.files[id] = preparedPDF{Owner: owner}
	s.prepared.Unlock()
	keep := false
	defer func() {
		if !keep {
			s.prepared.Lock()
			delete(s.prepared.files, id)
			s.prepared.Unlock()
		}
	}()
	staged, err := os.CreateTemp(filepath.Join(s.pay.store.dir, "uploads"), ".prepare-*.pdf")
	if err != nil {
		log.Printf("prepare: cannot create staging file: %v", err)
		writeError(w, 500, "无法保存文件")
		return
	}
	defer func() {
		staged.Close()
		if !keep {
			os.Remove(staged.Name())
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
		log.Printf("prepare: cannot write staging file: %v", err)
		writeError(w, 500, "无法保存文件")
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), defaultSubmitTimeout)
	defer cancel()
	// No engine settings: inspecting a file only reads its page count.
	raw, err := s.uploadFile(ctx, "/v1/pdf/inspect", staged.Name(), header.Filename, nil, "")
	var result struct {
		Pages   int  `json:"page_count"`
		Scanned bool `json:"scanned"`
	}
	if err != nil || json.Unmarshal(raw, &result) != nil || result.Pages < 1 || result.Pages > 1000 {
		log.Printf("prepare: page inspection failed (pages=%d): %v", result.Pages, err)
		if errors.Is(err, errAlreadyTranslated) {
			writeError(w, 422, msgAlreadyTranslated)
			return
		}
		if err != nil && err.Error() == "python service unavailable" {
			writeError(w, 503, "翻译服务暂不可用，请稍后重试")
			return
		}
		writeError(w, 422, "无法读取 PDF 页数")
		return
	}
	expires := time.Now().Add(30 * time.Minute)
	s.prepared.Lock()
	s.prepared.files[id] = preparedPDF{owner, staged.Name(), displayName,
		hex.EncodeToString(hash.Sum(nil)), result.Pages, expires, result.Scanned}
	s.prepared.Unlock()
	keep = true
	time.AfterFunc(30*time.Minute, func() {
		s.prepared.Lock()
		defer s.prepared.Unlock()
		if f, ok := s.prepared.files[id]; ok {
			os.Remove(f.Path)
			delete(s.prepared.files, id)
		}
	})
	out := map[string]any{"file_token": id, "page_count": result.Pages, "expires_at": expires.Unix()}
	addScanHint(out, result.Scanned)
	if result.Scanned {
		// The client sizes the discount for the engine it is quoting; the order
		// recomputes it server-side, so a client cannot grant itself a bigger one.
		out["scan_discount_percent"] = scanDiscountPercent
		out["scan_discount_cap_fen"] = scanDiscountCapFen
	}
	writeJSON(w, 200, out)
}

// A distinct hard link lets each order retain its file after the preparation expires.
func (s *Server) reusePrepared(id, owner string) (preparedPDF, error) {
	s.prepared.Lock()
	defer s.prepared.Unlock()
	f, ok := s.prepared.files[id]
	if !ok || f.Owner != owner || f.Path == "" || !time.Now().Before(f.Expires) {
		return preparedPDF{}, errors.New("file expired")
	}
	var random [16]byte
	if _, err := rand.Read(random[:]); err != nil {
		return preparedPDF{}, err
	}
	path := filepath.Join(s.pay.store.dir, "uploads", ".order-"+hex.EncodeToString(random[:])+".pdf")
	if err := os.Link(f.Path, path); err != nil {
		return preparedPDF{}, err
	}
	f.Path = path
	return f, nil
}

func (s *Server) handlePreparedOrder(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeError(w, 405, "method not allowed")
		return
	}
	if !s.ordersEnabled() {
		writeError(w, 503, "虚拟支付尚未配置")
		return
	}
	owner, _ := r.Context().Value(ctxKeyOpenID).(string)
	var input struct {
		FileToken string `json:"file_token"`
		Engine    string `json:"engine"`
		LangIn    string `json:"lang_in"`
		LangOut   string `json:"lang_out"`
		Platform  string `json:"platform"`
		Trial     bool   `json:"trial"`
		// UpgradeFrom names the trial order of this file whose pages are not charged again.
		UpgradeFrom string `json:"upgrade_from"`
		// Ref is the invite code a new user arrived with; it only counts on their trial.
		Ref string `json:"ref"`
		// Output picks the result PDFs: "dual" (default), "mono" or "both".
		Output string `json:"output"`
		// TranslateFigures also translates text inside charts and diagrams.
		TranslateFigures bool `json:"translate_figures"`
	}
	if json.NewDecoder(http.MaxBytesReader(w, r.Body, 4096)).Decode(&input) != nil {
		writeError(w, 400, "invalid settings")
		return
	}
	output, ok := parseOutput(input.Output)
	if !ok {
		writeError(w, 400, "输出格式无效")
		return
	}
	if input.Trial {
		writeError(w, 400, "免费试译已停用，请使用积分翻译")
		return
	}
	session := s.pay.sessions.get(strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer "))
	languages := map[string]bool{"zh": true, "en": true, "ja": true, "ko": true, "fr": true, "de": true, "es": true}
	if !languages[input.LangIn] || !languages[input.LangOut] || input.LangIn == input.LangOut {
		writeError(w, 400, "请选择不同的源语言与目标语言")
		return
	}
	if _, ok := availableEngines()[input.Engine]; !ok {
		writeError(w, 400, "翻译引擎未配置")
		return
	}
	file, err := s.reusePrepared(input.FileToken, owner)
	if err != nil {
		writeError(w, 410, "文件凭证已失效，请重新选择文件")
		return
	}
	saved := false
	defer func() {
		if !saved {
			os.Remove(file.Path)
		}
	}()
	if s.checkEngine(r.Context(), input.Engine) != nil {
		writeError(w, 503, "翻译引擎暂不可用，请稍后重试")
		return
	}
	// Serialize quota check and order creation across prepared requests.
	s.pay.createMu.Lock()
	defer s.pay.createMu.Unlock()
	if s.pay.store.recentOrderCount(owner) >= 10 {
		w.Header().Set("Retry-After", "60")
		writeError(w, 429, "操作过于频繁，请一分钟后重试")
		return
	}
	billed, credit := file.Pages, 0
	if input.UpgradeFrom != "" {
		pages, ok := s.pay.store.trialCredit(input.UpgradeFrom, owner, file.Hash)
		if !ok {
			writeError(w, 409, "试译抵扣已失效，请重新打开报价")
			return
		}
		if credit = pages; credit >= file.Pages {
			writeError(w, 409, "试译已覆盖全文，无需升级")
			return
		}
		billed -= credit
	}
	id, err := newTradeNo()
	if err != nil {
		writeError(w, 500, "无法创建订单")
		return
	}
	order := PayOrder{ID: id, OpenID: owner, Pages: file.Pages, Engine: input.Engine,
		LangIn: input.LangIn, LangOut: input.LangOut, FilePath: file.Path, FileHash: file.Hash,
		Name: file.Name, State: "pending", CreatedAt: time.Now().Unix(), Attach: id,
		UpgradeFrom: input.UpgradeFrom, TrialCredit: credit, Output: output, Scanned: file.Scanned,
		TranslateFigures: input.TranslateFigures}
	free := s.scanDiscountFor(order.Engine, billed)
	err = s.pay.store.addPurchase(&order, billed, free, func(o *PayOrder, remaining int) error { return s.pricePurchase(o, remaining, input.Platform, session) })
	if err != nil {
		writePurchaseError(w, err)
		return
	}
	saved = true
	logScannedOrder(order)
	if order.Total == 0 {
		writeJSON(w, 200, map[string]any{"order": orderView(order)})
		return
	}
	writeJSON(w, 200, map[string]any{"order": orderView(order), "payData": paymentData(order, s.pay.cfg.AppKey, session)})
}

var errOrderAmountLimit = errors.New("订单金额超过限额")
