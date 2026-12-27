package main

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestSubmitResolvesEngineOnServer(t *testing.T) {
	t.Setenv("OPENAI_API_KEY", "server-only-secret")
	t.Setenv("OPENAI_MODEL", "gpt-6-luna")
	t.Setenv("OPENAI_BASE_URL", "https://example.test/v1")
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/translate" {
			t.Errorf("unexpected upstream path: %s", r.URL.Path)
		}
		var data map[string]any
		if err := json.Unmarshal([]byte(r.FormValue("data")), &data); err != nil {
			t.Errorf("invalid forwarded data: %v", err)
		}
		settings, _ := data["translate_engine_settings"].(map[string]any)
		if settings["openai_api_key"] != "server-only-secret" || settings["openai_model"] != "gpt-6-luna" || settings["openai_base_url"] != "https://example.test/v1" {
			t.Errorf("wrong server-side settings: %v", settings)
		}
		if _, present := data["engine"]; present {
			t.Error("client-only engine field forwarded")
		}
		if data["skip_image_translation"] != true {
			t.Error("image protection must default to enabled")
		}
		_, _ = io.WriteString(w, `{"id":"job-1"}`)
	}))
	defer upstream.Close()

	var body bytes.Buffer
	mw := multipart.NewWriter(&body)
	part, _ := mw.CreateFormFile("file", "sample.pdf")
	_, _ = part.Write([]byte("%PDF-1.7\n"))
	_ = mw.WriteField("data", `{"lang_in":"en","lang_out":"zh","engine":"GPT-6","translate_engine_settings":{"translate_engine_type":"Google","openai_api_key":"client-secret"}}`)
	_ = mw.Close()

	req := httptest.NewRequest(http.MethodPost, "/api/translate", &body)
	req.Header.Set("Content-Type", mw.FormDataContentType())
	req = req.WithContext(context.WithValue(req.Context(), ctxKeyOpenID, "openid-1"))
	w := httptest.NewRecorder()
	srv := &Server{pdf2zh: NewPdf2zhClient(upstream.URL), tasks: newTaskRegistry()}
	srv.handleTranslateSubmit(w, req)
	if w.Code != http.StatusOK || !srv.tasks.owns("job-1", "openid-1") {
		t.Fatalf("submit failed: status=%d body=%s", w.Code, w.Body.String())
	}
}

func TestEnginesDoNotExposeSecrets(t *testing.T) {
	t.Setenv("OPENAI_API_KEY", "server-only-secret")
	w := httptest.NewRecorder()
	(&Server{}).handleEngines(w, httptest.NewRequest(http.MethodGet, "/api/engines", nil))
	if w.Code != http.StatusOK || !bytes.Contains(w.Body.Bytes(), []byte("GPT-6")) || bytes.Contains(w.Body.Bytes(), []byte("server-only-secret")) {
		t.Fatalf("unsafe catalog response: status=%d body=%s", w.Code, w.Body.String())
	}
}

func TestDeepSeekBaseUrlForwarded(t *testing.T) {
	t.Setenv("DEEPSEEK_API_KEY", "deepseek-secret")
	t.Setenv("DEEPSEEK_BASE_URL", "https://proxy.example.com/v1")
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var data map[string]any
		if err := json.Unmarshal([]byte(r.FormValue("data")), &data); err != nil {
			t.Errorf("invalid forwarded data: %v", err)
		}
		settings, _ := data["translate_engine_settings"].(map[string]any)
		if settings["deepseek_base_url"] != "https://proxy.example.com/v1" || settings["deepseek_api_key"] != "deepseek-secret" {
			t.Errorf("wrong server-side settings: %v", settings)
		}
		_, _ = io.WriteString(w, `{"id":"job-1"}`)
	}))
	defer upstream.Close()

	var body bytes.Buffer
	mw := multipart.NewWriter(&body)
	part, _ := mw.CreateFormFile("file", "sample.pdf")
	_, _ = part.Write([]byte("%PDF-1.7\n"))
	_ = mw.WriteField("data", `{"lang_in":"en","lang_out":"zh","engine":"DeepSeek-V4.1-Flash"}`)
	_ = mw.Close()

	req := httptest.NewRequest(http.MethodPost, "/api/translate", &body)
	req.Header.Set("Content-Type", mw.FormDataContentType())
	req = req.WithContext(context.WithValue(req.Context(), ctxKeyOpenID, "openid-1"))
	w := httptest.NewRecorder()
	srv := &Server{pdf2zh: NewPdf2zhClient(upstream.URL), tasks: newTaskRegistry()}
	srv.handleTranslateSubmit(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("submit failed: status=%d body=%s", w.Code, w.Body.String())
	}
}

func TestBingUsesAzureModelAndBingFallbacksWhenKeyed(t *testing.T) {
	t.Setenv("AZURE_TRANSLATOR_KEY", "azure-secret")
	t.Setenv("AZURE_TRANSLATOR_REGION", "japaneast")
	t.Setenv("AZURE_FALLBACK_API_KEY", "model-secret")
	t.Setenv("AZURE_FALLBACK_BASE_URL", "")
	t.Setenv("AZURE_FALLBACK_MODEL", "")
	settings := availableEngines()["Bing"]
	want := map[string]string{
		"translate_engine_type":          "Azure",
		"azure_api_key":                  "azure-secret",
		"azure_endpoint":                 "https://api.cognitive.microsofttranslator.com",
		"azure_region":                   "japaneast",
		"azure_fallback_bing":            "true",
		"azure_fallback_openai_base_url": "https://2026669.xyz:63425/v1",
		"azure_fallback_openai_api_key":  "model-secret",
		"azure_fallback_openai_model":    "workbuddy-ai/hy4flash-free",
	}
	for k, v := range want {
		if settings[k] != v {
			t.Errorf("%s = %q, want %q", k, settings[k], v)
		}
	}
	w := httptest.NewRecorder()
	(&Server{}).handleEngines(w, httptest.NewRequest(http.MethodGet, "/api/engines", nil))
	if !bytes.Contains(w.Body.Bytes(), []byte("Bing")) ||
		bytes.Contains(w.Body.Bytes(), []byte("azure-secret")) ||
		bytes.Contains(w.Body.Bytes(), []byte("model-secret")) {
		t.Fatalf("catalog must list Bing and hide the key: %s", w.Body.String())
	}
}

func TestBingStaysPlainWithoutAzureKey(t *testing.T) {
	t.Setenv("AZURE_TRANSLATOR_KEY", "")
	settings := availableEngines()["Bing"]
	if len(settings) != 1 || settings["translate_engine_type"] != "Bing" {
		t.Fatalf("unexpected Bing settings: %v", settings)
	}
}

func TestBingSkipsModelFallbackWithoutItsKey(t *testing.T) {
	t.Setenv("AZURE_TRANSLATOR_KEY", "azure-secret")
	t.Setenv("AZURE_FALLBACK_API_KEY", "")
	settings := availableEngines()["Bing"]
	for key := range settings {
		if strings.HasPrefix(key, "azure_fallback_openai_") {
			t.Fatalf("unconfigured model fallback leaked into settings: %v", settings)
		}
	}
}

func TestBingSubmitSkipsAutomaticTermExtraction(t *testing.T) {
	t.Setenv("AZURE_TRANSLATOR_KEY", "")
	t.Setenv("AZURE_FALLBACK_API_KEY", "model-secret")
	t.Setenv("AZURE_FALLBACK_BASE_URL", "")
	t.Setenv("AZURE_FALLBACK_MODEL", "")
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var data map[string]any
		if err := json.Unmarshal([]byte(r.FormValue("data")), &data); err != nil {
			t.Errorf("invalid forwarded data: %v", err)
		}
		if _, exists := data["term_extraction_engine_settings"]; exists {
			t.Error("Bing must not forward a term extraction model")
		}
		_, _ = io.WriteString(w, `{"id":"job-1"}`)
	}))
	defer upstream.Close()

	var body bytes.Buffer
	mw := multipart.NewWriter(&body)
	part, _ := mw.CreateFormFile("file", "sample.pdf")
	_, _ = part.Write([]byte("%PDF-1.7\n"))
	_ = mw.WriteField("data", `{"lang_in":"en","lang_out":"zh","engine":"Bing"}`)
	_ = mw.Close()

	req := httptest.NewRequest(http.MethodPost, "/api/translate", &body)
	req.Header.Set("Content-Type", mw.FormDataContentType())
	req = req.WithContext(context.WithValue(req.Context(), ctxKeyOpenID, "openid-1"))
	w := httptest.NewRecorder()
	srv := &Server{pdf2zh: NewPdf2zhClient(upstream.URL), tasks: newTaskRegistry()}
	srv.handleTranslateSubmit(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("submit failed: status=%d body=%s", w.Code, w.Body.String())
	}
}

func TestGPTReasoningEfforts(t *testing.T) {
	t.Setenv("OPENAI_API_KEY", "test")
	t.Setenv("OPENAI_GPT56_REASONING_EFFORT", "")
	t.Setenv("OPENAI_GPT6_REASONING_EFFORT", "")
	check := func(gpt56, gpt6 string) {
		t.Helper()
		engines := availableEngines()
		for name, want := range map[string]string{"GPT-5.6": gpt56, "GPT-6": gpt6} {
			settings := engines[name]
			if settings["openai_send_reasoning_effort"] != "true" || settings["openai_reasoning_effort"] != want {
				t.Errorf("%s expected effort %s", name, want)
			}
		}
	}
	check("low", "low")
	t.Setenv("OPENAI_GPT6_REASONING_EFFORT", "medium")
	check("low", "medium")
	t.Setenv("OPENAI_GPT56_REASONING_EFFORT", "high")
	check("high", "medium")
}
