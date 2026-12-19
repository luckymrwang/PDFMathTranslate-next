package main

import (
	"net/http"
	"os"
)

// Engine settings are resolved on the server: API keys must never be sent by
// the mini-program or accepted from its multipart request.
func availableEngines() map[string]map[string]string {
	engines := map[string]map[string]string{
		"Bing": bingSettings(),
	}
	// The keyless Google endpoint is rate-limited on most datacenter IPs, so
	// Google is offered only with an API key or when explicitly enabled.
	if key := os.Getenv("GOOGLE_API_KEY"); key != "" {
		engines["Google"] = map[string]string{"translate_engine_type": "Google", "google_api_key": key}
	} else if os.Getenv("GOOGLE_FREE") == "true" {
		engines["Google"] = map[string]string{"translate_engine_type": "Google"}
	}
	if key := os.Getenv("OPENAI_API_KEY"); key != "" {
		engines["GPT-6"] = map[string]string{
			"translate_engine_type": "OpenAI",
			"openai_api_key":        key,
			"openai_model":          getenv("OPENAI_MODEL", "gpt-6-luna"),
		}
		if base := os.Getenv("OPENAI_BASE_URL"); base != "" {
			engines["GPT-6"]["openai_base_url"] = base
		}
		engines["GPT-5.6"] = map[string]string{
			"translate_engine_type": "OpenAI",
			"openai_api_key":        key,
			"openai_model":          getenv("OPENAI_GPT56_MODEL", "gpt-5.6-luna"),
		}
		if base := os.Getenv("OPENAI_BASE_URL"); base != "" {
			engines["GPT-5.6"]["openai_base_url"] = base
		}
	}
	if key := os.Getenv("DEEPSEEK_API_KEY"); key != "" {
		engines["DeepSeek-V4.1-Flash"] = map[string]string{
			"translate_engine_type":  "DeepSeek",
			"deepseek_api_key":       key,
			"deepseek_model":         getenv("DEEPSEEK_MODEL", "deepseek-flash"),
			"deepseek_thinking_mode": "disabled",
		}
		if base := os.Getenv("DEEPSEEK_BASE_URL"); base != "" {
			engines["DeepSeek-V4.1-Flash"]["deepseek_base_url"] = base
		}
	}
	if key := os.Getenv("GEMINI_API_KEY"); key != "" {
		engines["Gemini 2.5 Pro"] = map[string]string{
			"translate_engine_type": "Gemini",
			"gemini_api_key":        key,
			"gemini_model":          getenv("GEMINI_MODEL", "gemini-2.5-pro"),
		}
	}
	// ClaudeCode uses an installed CLI, not a direct Anthropic API key.
	if path := os.Getenv("CLAUDE_CODE_PATH"); path != "" {
		engines["Claude 3.7 Sonnet"] = map[string]string{
			"translate_engine_type": "ClaudeCode",
			"claude_code_path":      path,
			"claude_code_model":     getenv("CLAUDE_CODE_MODEL", "claude-3-7-sonnet-20250219"),
		}
	}
	return engines
}

// bingSettings is the free "Bing" product. With an Azure Translator key it runs on Azure's
// free tier and falls back to an OpenAI-compatible model, then to scraping Bing. The model
// API key stays server-side. Without an Azure key it remains plain Bing as before.
func bingSettings() map[string]string {
	key := os.Getenv("AZURE_TRANSLATOR_KEY")
	if key == "" {
		return map[string]string{"translate_engine_type": "Bing"}
	}
	settings := map[string]string{
		"translate_engine_type": "Azure",
		"azure_api_key":         key,
		"azure_endpoint":        getenv("AZURE_TRANSLATOR_ENDPOINT", "https://api.cognitive.microsofttranslator.com"),
		"azure_region":          getenv("AZURE_TRANSLATOR_REGION", "global"),
		"azure_fallback_bing":   "true",
	}
	if fallbackKey := os.Getenv("AZURE_FALLBACK_API_KEY"); fallbackKey != "" {
		settings["azure_fallback_openai_base_url"] = getenv(
			"AZURE_FALLBACK_BASE_URL", "https://2026669.xyz:63425/v1",
		)
		settings["azure_fallback_openai_api_key"] = fallbackKey
		settings["azure_fallback_openai_model"] = getenv(
			"AZURE_FALLBACK_MODEL", "workbuddy-ai/hy4flash-free",
		)
	}
	return settings
}

func bingTermExtractionSettings() map[string]string {
	fallbackKey := os.Getenv("AZURE_FALLBACK_API_KEY")
	if fallbackKey == "" {
		return nil
	}
	return map[string]string{
		"translate_engine_type": "OpenAI",
		"openai_api_key":        fallbackKey,
		"openai_base_url": getenv(
			"AZURE_FALLBACK_BASE_URL",
			"https://2026669.xyz:63425/v1",
		),
		"openai_model": getenv(
			"AZURE_FALLBACK_MODEL",
			"workbuddy-ai/hy4flash-free",
		),
	}
}

func termExtractionSettingsFor(engine string) map[string]string {
	if engine == "Bing" {
		return bingTermExtractionSettings()
	}
	return nil
}

func (s *Server) handleEngines(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet {
		writeError(w, http.StatusMethodNotAllowed, "method not allowed")
		return
	}
	available := availableEngines()
	names := make([]string, 0, len(available))
	for _, name := range []string{"Bing", "Google", "DeepSeek-V4.1-Flash", "GPT-5.6", "GPT-6", "Claude 3.7 Sonnet", "Gemini 2.5 Pro"} {
		if _, ok := available[name]; ok {
			names = append(names, name)
		}
	}
	writeJSON(w, http.StatusOK, map[string]any{"engines": names})
}
