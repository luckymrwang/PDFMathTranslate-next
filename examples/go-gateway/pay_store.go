package main

import (
	"crypto/rand"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"strconv"
	"sync"
	"time"
)

type PayConfig struct {
	Enabled                                   bool
	TrialEnabled                              bool
	OfferID, AppKey, NotifyToken, AESKey, Dir string
	StandardProduct, EnhancedProduct          string
	StandardPrice, EnhancedPrice              int
	// Engines priced separately; others use the standard or enhanced product.
	EngineProducts map[string]enginePrice
	// ScanProducts are the discounted (8 折) per-page products GPT orders are bought as
	// (see scanDeal); an engine without one falls back to free pages.
	ScanProducts map[string]enginePrice
	// iOS (Apple) rejects orders under iosMinFen. With an iOS unit product configured,
	// iOS orders are rounded up to whole units of IOSUnit fen and bought as that product.
	IOSProduct string
	IOSUnit    int
}

// iosMinFen is Apple payment's minimum order amount.
const iosMinFen = 100

type enginePrice struct {
	Product string
	Price   int
}

// scanProductEnv maps a scan engine to its VIRTUALPAY_SCAN_<PREFIX>_PRODUCT_ID / _PRICE_FEN
// pair: the 8 折 product scanned PDFs are bought as.
var scanProductEnv = map[string]string{"GPT-5.6": "ENHANCED", "GPT-6": "GPT"}

// engineProductEnv maps an engine to its optional VIRTUALPAY_<PREFIX>_PRODUCT_ID / _PRICE_FEN pair.
var engineProductEnv = map[string]string{"Google": "GOOGLE", "GPT-6": "GPT", "DeepSeek-V4.1-Flash": "DEEPSEEK"}

// deepSeekPriceFen is DeepSeek-V4.1-Flash's per-page price. It differs from the
// enhanced product, so cash-payment deployments need a dedicated WeChat product
// (VIRTUALPAY_DEEPSEEK_PRODUCT_ID); without one the engine is still quoted at this price.
const deepSeekPriceFen = 20

func loadPayConfig() (*PayConfig, error) {
	c := &PayConfig{Enabled: os.Getenv("VIRTUALPAY_ENABLED") == "true",
		TrialEnabled: os.Getenv("TRIAL_ENABLED") == "true",
		OfferID:      os.Getenv("VIRTUALPAY_OFFER_ID"), AppKey: os.Getenv("VIRTUALPAY_APP_KEY"),
		NotifyToken: os.Getenv("VIRTUALPAY_NOTIFY_TOKEN"), AESKey: os.Getenv("VIRTUALPAY_ENCODING_AES_KEY"),
		Dir:             getenv("VIRTUALPAY_DATA_DIR", "./data/virtualpay"),
		StandardProduct: os.Getenv("VIRTUALPAY_STANDARD_PRODUCT_ID"),
		EnhancedProduct: os.Getenv("VIRTUALPAY_ENHANCED_PRODUCT_ID"),
		EngineProducts:  map[string]enginePrice{}, ScanProducts: map[string]enginePrice{}}
	c.StandardPrice, _ = strconv.Atoi(os.Getenv("VIRTUALPAY_STANDARD_PRICE_FEN"))
	c.EnhancedPrice, _ = strconv.Atoi(os.Getenv("VIRTUALPAY_ENHANCED_PRICE_FEN"))
	// Engine prices are parsed with cash payment disabled too, so quotes (and the
	// DeepSeek default below) reach clients in points-only deployments.
	for engine, prefix := range engineProductEnv {
		product := os.Getenv("VIRTUALPAY_" + prefix + "_PRODUCT_ID")
		rawPrice := os.Getenv("VIRTUALPAY_" + prefix + "_PRICE_FEN")
		if product == "" && rawPrice == "" {
			if engine == "DeepSeek-V4.1-Flash" {
				c.EngineProducts[engine] = enginePrice{"", deepSeekPriceFen}
			}
			continue
		}
		price, err := strconv.Atoi(rawPrice)
		if err != nil || price <= 0 || price > 100000 {
			return nil, fmt.Errorf("VIRTUALPAY_%s_PRODUCT_ID and VIRTUALPAY_%s_PRICE_FEN must be set together with a valid fen price", prefix, prefix)
		}
		if c.Enabled && product == "" {
			return nil, fmt.Errorf("VIRTUALPAY_%s_PRODUCT_ID is required when virtual payment is enabled", prefix)
		}
		c.EngineProducts[engine] = enginePrice{product, price}
	}
	for engine, prefix := range scanProductEnv {
		product := os.Getenv("VIRTUALPAY_SCAN_" + prefix + "_PRODUCT_ID")
		rawPrice := os.Getenv("VIRTUALPAY_SCAN_" + prefix + "_PRICE_FEN")
		if product == "" && rawPrice == "" {
			continue
		}
		price, err := strconv.Atoi(rawPrice)
		if product == "" || err != nil || price <= 0 || price > 100000 {
			return nil, fmt.Errorf("VIRTUALPAY_SCAN_%s_PRODUCT_ID and VIRTUALPAY_SCAN_%s_PRICE_FEN must be set together with a valid fen price", prefix, prefix)
		}
		c.ScanProducts[engine] = enginePrice{product, price}
	}
	if !c.Enabled {
		return c, nil
	}
	if p := c.EngineProducts["DeepSeek-V4.1-Flash"]; p.Product == "" {
		return nil, errors.New("virtual payment enabled but VIRTUALPAY_DEEPSEEK_PRODUCT_ID is missing: DeepSeek has its own 20-fen price and cannot use the enhanced product")
	}
	if c.OfferID == "" || c.AppKey == "" || c.NotifyToken == "" || c.StandardProduct == "" || c.EnhancedProduct == "" {
		return nil, errors.New("virtual payment enabled but required configuration is missing")
	}
	if c.StandardPrice <= 0 || c.EnhancedPrice <= 0 || c.StandardPrice > 100000 || c.EnhancedPrice > 100000 {
		return nil, errors.New("virtual payment product prices must be valid integer fen")
	}
	if _, err := decodeAESKey(c.AESKey); err != nil {
		return nil, err
	}
	c.IOSProduct = os.Getenv("VIRTUALPAY_IOS_PRODUCT_ID")
	if rawUnit := os.Getenv("VIRTUALPAY_IOS_PRICE_FEN"); c.IOSProduct != "" || rawUnit != "" {
		unit, err := strconv.Atoi(rawUnit)
		if c.IOSProduct == "" || err != nil || unit <= 0 || unit > iosMinFen {
			return nil, errors.New("VIRTUALPAY_IOS_PRODUCT_ID and VIRTUALPAY_IOS_PRICE_FEN must be set together (unit price in fen, at most 100)")
		}
		c.IOSUnit = unit
	}
	return c, nil
}

// productFor returns the virtual-payment product and per-page price for an engine.
func (c *PayConfig) productFor(engine string) (string, int) {
	if p, ok := c.EngineProducts[engine]; ok {
		return p.Product, p.Price
	}
	if standardEngine(engine) {
		return c.StandardProduct, c.StandardPrice
	}
	return c.EnhancedProduct, c.EnhancedPrice
}

// scanDeal prices a GPT order (scanned or not) of pages on engine. With a discounted product
// whose saving stays within scanDiscountCapFen, the order is bought as that product
// (free == 0). Otherwise the discount is taken as whole free pages at the normal
// price, which also applies the cap. Engines that cannot read scans get nothing.
func (c *PayConfig) scanDeal(engine string, pages int) (product string, unit, free int) {
	if !isScanEngine(engine) || pages <= 0 {
		return "", 0, 0
	}
	_, full := c.productFor(engine)
	if p, ok := c.ScanProducts[engine]; ok && p.Price < full && pages*(full-p.Price) <= scanDiscountCapFen {
		return p.Product, p.Price, 0
	}
	return "", 0, scanDiscountPages(pages, full)
}

// orderAmounts returns the product, per-unit price, units bought and total (fen)
// for an order. Without an iOS unit product the amount is simply pages x price.
func (c *PayConfig) orderAmounts(engine string, pages int, ios bool) (product string, unit, quantity, total int) {
	product, unit = c.productFor(engine)
	return c.amounts(product, unit, pages, ios)
}

// amounts converts pages at a per-page price into what WeChat is asked to charge.
// iOS orders are rounded up to whole units of the iOS product.
func (c *PayConfig) amounts(product string, unit, pages int, ios bool) (string, int, int, int) {
	if !ios || c.IOSProduct == "" {
		return product, unit, pages, pages * unit
	}
	ceil := func(amount int) int { return (amount + c.IOSUnit - 1) / c.IOSUnit }
	units := ceil(pages * unit)
	if minUnits := ceil(iosMinFen); units < minUnits {
		units = minUnits
	}
	return c.IOSProduct, c.IOSUnit, units, units * c.IOSUnit
}

// Internal disk record. Only orderView may be returned to a client.
type PayOrder struct {
	ID, OpenID, ProductID      string
	Quantity, UnitPrice, Total int
	// Pages is the document page count; Quantity is the number of units bought and
	// differs from it for iOS rounded orders. Zero on orders created before Pages existed.
	Pages                                                               int
	Engine, LangIn, LangOut, FilePath, FileHash, Name, Attach, SignData string
	State, WxOrderID, TaskID                                            string
	Provided                                                            bool
	// DocumentPages preserves the full source length for a trial-to-paid upgrade.
	DocumentPages int
	// UpgradeFrom is the trial order whose translated pages were credited; TrialCredit
	// is how many pages were left out of Quantity. Pages still covers the whole document.
	UpgradeFrom string
	TrialCredit int
	// ReferredBy is the inviter of a trial's new user. CreditPages are referral pages
	// spent on this order, given back once (CreditReturned) if it closes unpaid or is refunded.
	ReferredBy       string
	CreditPages      int
	CreditPoints     int
	BonusPointsSpent int `json:",omitempty"`
	CreditReturned   bool
	CreditReturnedAt int64 `json:",omitempty"`
	// PaymentClosed records a platform-confirmed terminal unpaid order.
	PaymentClosed bool
	// Trial orders are free and never touch WeChat payment.
	Trial bool
	// Output is the requested result format ("dual", "mono" or "both"); empty means dual.
	Output string
	// TranslateFigures translates the text inside detected charts and diagrams;
	// false (the default) keeps them as they are (skip_image_translation).
	TranslateFigures bool
	// Scanned marks an image-only PDF. It is still sold; if automatic translation
	// fails, an operator finishes it manually instead of refunding by default.
	Scanned bool
	// PaidAt is when the platform confirmed the cash payment (0 before it existed).
	PaidAt int64
	// ScanFreePages are pages left out of Quantity: the GPT 8 折 discount
	// when no discounted scan product applies (see scanDeal).
	ScanFreePages int
	// ScanDiscount is what the GPT 8 折 discount saved (fen, at the normal list price),
	// whether as free pages or as a cheaper scan product.
	ScanDiscount int
	// ScanWorker routes the order to the Mac scan worker instead of the Python API.
	// ScanLease is when the worker's claim expires (0 while waiting); ScanStage and
	// ScanProgress mirror the worker's progress for the client.
	TranslationStartedAt int64
	Optimization         Optimization
	ScanReminder         string // Stored under the original key for existing subscriptions.
	ScanWorker           bool
	ScanQueuedAt         int64
	ScanLease            int64
	ScanStage            string
	ScanProgress         float64
	// ScanHeld keeps a finished result undelivered for operator review (too many
	// pages failed quality control); ScanReport is the worker's quality report.
	ScanTimeouts int // leases that expired (worker died mid-order)
	ScanHeld     bool
	ScanHeldAt   int64
	ScanReport   string
	// DeliveredAt starts the result retention period (falls back to CreatedAt).
	DeliveredAt          int64
	CreatedAt, LastQuery int64
	// Untranslated is how many paragraphs the delivered result kept in the source
	// language because the translation service failed on them.
	Untranslated int
	// RetryAt is when a failed translation may be submitted again. RetryCount
	// bounds operational retries; Attempts is also part of the Python
	// idempotency key and is not incremented for an uncertain submission.
	RetryAt        int64
	RetryReason    string
	RetryAlertedAt int64
	RetryCount     int
	// Delivery is "" while translating, "archived" once results are durable,
	// "failed" when retries are exhausted.
	Delivery           string
	FailReason         string
	Attempts           int
	TaskHistory        []string
	MonoFile, DualFile string
	MonoKey, DualKey   string
	// FirstDownloadAt/LastDownloadAt (unix seconds) and Downloads record when the customer
	// fetched the result, so support can tell whether a delivered order was ever taken.
	// Zero means never. Previews are not downloads.
	FirstDownloadAt, LastDownloadAt int64
	Downloads                       int
}

// PageCount returns the document's page count, falling back to Quantity for older orders.
func (o PayOrder) PageCount() int {
	if o.Pages > 0 {
		return o.Pages
	}
	return o.Quantity
}

type OrderStore struct {
	mu     sync.Mutex
	dir    string
	orders map[string]PayOrder
	db     *sql.DB
}

func openOrderStore(dir string) (*OrderStore, error) {
	db, err := openDatabase(dir)
	if err != nil {
		return nil, err
	}
	store := &OrderStore{dir: dir, db: db, orders: make(map[string]PayOrder)}
	rows, err := db.Query("SELECT record FROM orders")
	if err != nil {
		db.Close()
		return nil, err
	}
	defer rows.Close()
	for rows.Next() {
		var data []byte
		if err := rows.Scan(&data); err != nil {
			db.Close()
			return nil, err
		}
		var order PayOrder
		if err := json.Unmarshal(data, &order); err != nil {
			db.Close()
			return nil, err
		}
		store.orders[order.ID] = order
	}
	if err := rows.Err(); err != nil {
		db.Close()
		return nil, err
	}
	return store, nil
}

// The mutex serializes callbacks; publish the in-memory snapshot only after commit.
func (s *OrderStore) saveLocked(order PayOrder) error {
	tx, err := beginDatabaseTx(s.db)
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if order.Delivery == "archived" && s.orders[order.ID].Delivery != "archived" &&
		(order.State == "submitted" || order.State == "paid") && order.DeliveredAt > 0 {
		if err := rewardFirstTranslationTx(tx, order.OpenID, time.Unix(order.DeliveredAt, 0)); err != nil {
			return err
		}
	}
	if err := settleOrderTx(tx, &order); err != nil {
		return err
	}
	if err := writeOrder(tx, order); err != nil {
		return err
	}
	if err := tx.Commit(); err != nil {
		return err
	}
	s.orders[order.ID] = order
	return nil
}

func (s *OrderStore) add(order PayOrder) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if _, ok := s.orders[order.ID]; ok {
		return errors.New("duplicate order")
	}
	if order.UpgradeFrom != "" && order.TrialCredit > 0 {
		for _, existing := range s.orders {
			if existing.UpgradeFrom == order.UpgradeFrom && existing.TrialCredit > 0 && !existing.creditReleased() {
				return errors.New("trial credit already reserved")
			}
		}
	}
	return s.saveLocked(order)
}

// addPurchase reserves referral pages and inserts the priced order atomically.
func (s *OrderStore) addPurchase(order *PayOrder, billed, free int, price func(*PayOrder, int) error) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if _, exists := s.orders[order.ID]; exists {
		return errors.New("duplicate order")
	}
	if order.UpgradeFrom != "" && order.TrialCredit > 0 {
		for _, existing := range s.orders {
			if existing.UpgradeFrom == order.UpgradeFrom && existing.TrialCredit > 0 && !existing.creditReleased() {
				return errors.New("trial credit already reserved")
			}
		}
	}
	tx, err := beginDatabaseTx(s.db)
	if err != nil {
		return err
	}
	defer tx.Rollback()
	candidate := *order
	// Past the 8 折 cap the discount is taken as whole pages, because WeChat charges a
	// registered price per page; the caller sizes it for this document.
	if free > 0 && !candidate.Trial && billed > free {
		candidate.ScanFreePages = free
		billed -= free
	}
	// Bing and DeepSeek pages can be redeemed with points (Bing 10, DeepSeek 20 per page); the
	// remaining pages are charged at the engine's cash price.
	if per := enginePointsPerPage[candidate.Engine]; per > 0 {
		var balance, bonus int
		err := tx.QueryRow("SELECT credit,bonus_credit FROM referral_users WHERE openid=?", candidate.OpenID).Scan(&balance, &bonus)
		if err != nil && !errors.Is(err, sql.ErrNoRows) {
			return err
		}
		candidate.CreditPages = min(balance/per, billed)
		candidate.CreditPoints = candidate.CreditPages * per
		if candidate.CreditPages > 0 {
			candidate.BonusPointsSpent = max(0, candidate.CreditPoints-(balance-bonus))
			if _, err := tx.Exec("UPDATE referral_users SET credit=credit-?, bonus_credit=bonus_credit-? WHERE openid=?", candidate.CreditPoints, candidate.BonusPointsSpent, candidate.OpenID); err != nil {
				return err
			}
		}
	}
	if candidate.CreditPoints > 0 {
		if _, err := tx.Exec("INSERT INTO points_ledger(event_key,openid,delta,day,kind) VALUES(?,?,?,'','purchase')", "purchase:"+candidate.ID, candidate.OpenID, -candidate.CreditPoints); err != nil {
			return err
		}
	}
	if err := price(&candidate, billed-candidate.CreditPages); err != nil {
		return err
	}
	if err := writeOrder(tx, candidate); err != nil {
		return err
	}
	if err := tx.Commit(); err != nil {
		return err
	}
	*order = candidate
	s.orders[order.ID] = candidate
	return nil
}

// Every GPT-5.6 / GPT-6 order is discounted: scanDiscountPercent off, at most
// scanDiscountCapFen. WeChat bills a registered price per page, so the discount is
// taken as whole pages; ceil() means the real saving is the stated one or better.
const (
	scanDiscountPercent = 20
	scanDiscountCapFen  = 2000
)

// scanDiscountPages is how many pages of a bill are left out for the scan discount.
// unitFen is the engine's per-page price; at least one page is always paid for.
func scanDiscountPages(pages, unitFen int) int {
	if pages <= 1 {
		return 0
	}
	free := (pages*scanDiscountPercent + 99) / 100
	if unitFen > 0 {
		if capped := scanDiscountCapFen / unitFen; free > capped {
			free = capped
		}
	}
	if free > pages-1 {
		free = pages - 1
	}
	return free
}

// creditReleased excludes local cancellation: those orders can still be paid late.
func (o PayOrder) creditReleased() bool {
	return (o.Total == 0 && !o.Trial && o.Delivery == "failed") || o.State == "refunded" || (o.State == "closed" && o.PaymentClosed)
}

// trialUnlimited lifts the one-trial-per-user limit for testing (TRIAL_UNLIMITED=true).
func trialUnlimited() bool { return os.Getenv("TRIAL_UNLIMITED") == "true" }

func (s *OrderStore) hasTrial(owner string) bool {
	if trialUnlimited() {
		return false
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, order := range s.orders {
		if order.Trial && order.OpenID == owner {
			return true
		}
	}
	return false
}

// addTrial atomically enforces one free trial per user.
func (s *OrderStore) addTrial(order PayOrder) error {
	return s.addInvitedTrial(order, "")
}

func (s *OrderStore) addInvitedTrial(order PayOrder, code string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, existing := range s.orders {
		if existing.Trial && existing.OpenID == order.OpenID && !trialUnlimited() {
			return errTrialUsed
		}
	}
	if _, ok := s.orders[order.ID]; ok {
		return errors.New("duplicate order")
	}
	tx, err := beginDatabaseTx(s.db)
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if code != "" {
		newUser := true
		for _, existing := range s.orders {
			if existing.OpenID == order.OpenID {
				newUser = false
				break
			}
		}
		if newUser {
			err := tx.QueryRow("SELECT openid FROM referral_users WHERE code=? AND openid<>?", code, order.OpenID).Scan(&order.ReferredBy)
			if err != nil && !errors.Is(err, sql.ErrNoRows) {
				return err
			}
		}
	}
	if err := writeOrder(tx, order); err != nil {
		return err
	}
	if err := tx.Commit(); err != nil {
		return err
	}
	s.orders[order.ID] = order
	return nil
}

var errTrialUsed = errors.New("trial already used")

// standardEngine reports the machine-translation engines; referral pages only cover these.
func standardEngine(engine string) bool { return engine == "Google" || engine == "Bing" }

// hasOrders reports whether the user has ever created an order; only new users can be invited.
func (s *OrderStore) hasOrders(owner string) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, order := range s.orders {
		if order.OpenID == owner {
			return true
		}
	}
	return false
}

// trialCredit returns how many already-translated trial pages an upgrade of the same
// file may leave unpaid. Each trial is credited once: pending and locally cancelled upgrades keep their reservation.
func (s *OrderStore) trialCredit(trialID, owner, fileHash string) (int, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	trial, ok := s.orders[trialID]
	if !ok || !trial.Trial || trial.OpenID != owner || trial.FileHash == "" || trial.FileHash != fileHash {
		return 0, false
	}
	for _, order := range s.orders {
		if order.UpgradeFrom == trialID && order.TrialCredit > 0 && !order.creditReleased() {
			return 0, false
		}
	}
	return trial.PageCount(), true
}

func (s *OrderStore) get(id string) (PayOrder, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	order, ok := s.orders[id]
	order.TaskHistory = append([]string(nil), order.TaskHistory...)
	return order, ok
}

func (s *OrderStore) all() []PayOrder {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := make([]PayOrder, 0, len(s.orders))
	for _, order := range s.orders {
		order.TaskHistory = append([]string(nil), order.TaskHistory...)
		out = append(out, order)
	}
	return out
}

// Bound bursts of new orders instead of permanently locking out a user who
// has old unfinished test orders. Historical orders stay available for proof.
func (s *OrderStore) recentOrderCount(owner string) int {
	s.mu.Lock()
	defer s.mu.Unlock()
	cutoff := time.Now().Add(-time.Minute).Unix()
	count := 0
	for _, order := range s.orders {
		if order.OpenID == owner && order.CreatedAt >= cutoff {
			count++
		}
	}
	return count
}

func (s *OrderStore) update(id string, change func(*PayOrder) error) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	order, ok := s.orders[id]
	if !ok {
		return errors.New("order not found")
	}
	order.TaskHistory = append([]string(nil), order.TaskHistory...)
	if err := change(&order); err != nil {
		return err
	}
	// Also protect orders written by older versions before reservations were enforced.
	if order.TrialCredit > 0 && order.UpgradeFrom != "" && !order.creditReleased() && (order.State == "paid" || order.State == "submitted") {
		for otherID, other := range s.orders {
			if otherID != id && other.UpgradeFrom == order.UpgradeFrom && other.TrialCredit > 0 && !other.creditReleased() &&
				(other.State == "paid" || other.State == "submitted") {
				return errors.New("trial credit already consumed")
			}
		}
	}
	if order.WxOrderID != "" {
		for otherID, other := range s.orders {
			if otherID != id && other.WxOrderID == order.WxOrderID {
				return errors.New("platform order already used")
			}
		}
	}
	return s.saveLocked(order)
}

func newTradeNo() (string, error) {
	raw := make([]byte, 15)
	if _, err := rand.Read(raw); err != nil {
		return "", err
	}
	return "T" + hex.EncodeToString(raw), nil
}

type paySessions struct {
	mu   sync.Mutex
	keys map[string]paySession
}
type paySession struct {
	Key     string
	Expires time.Time
}

func (s *paySessions) set(token, key string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for old, session := range s.keys {
		if time.Now().After(session.Expires) {
			delete(s.keys, old)
		}
	}
	s.keys[token] = paySession{Key: key, Expires: time.Now().Add(15 * time.Minute)}
}
func (s *paySessions) get(token string) string {
	s.mu.Lock()
	defer s.mu.Unlock()
	session, ok := s.keys[token]
	if !ok || time.Now().After(session.Expires) {
		return ""
	}
	return session.Key
}
