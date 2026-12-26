package main

import (
	"math"
	"testing"
)

func almostEqual(left, right float64) bool {
	return math.Abs(left-right) < 1e-9
}

// TestCostForPriceTable mirrors all 35 rows of COST_CASES in ci/test_pricing_model.py.
func TestCostForPriceTable(t *testing.T) {
	const million = 1_000_000
	cases := []struct {
		name     string
		model    string
		usage    Usage
		expected float64
	}{
		{"fable-5-2-mix", "claude-fable-5-2", Usage{InputTokens: 1000, CacheReadTokens: million, OutputTokens: 1000}, 0.248},
		{"mythos-5.1-read", "claude-mythos-5.1", Usage{CacheReadTokens: million}, 0.25},
		{"fable-5-family-read", "claude-fable-5", Usage{CacheReadTokens: million}, 1.0},
		{"opus-5-5-input", "claude-opus-5-5", Usage{InputTokens: million}, 4.0},
		{"opus-5-5-read", "claude-opus-5-5", Usage{CacheReadTokens: million}, 0.2},
		{"opus-5-6-input", "claude-opus-5-6", Usage{InputTokens: million}, 4.0},
		{"opus-5-6-read", "claude-opus-5-6", Usage{CacheReadTokens: million}, 0.2},
		{"opus-4-dated", "claude-opus-4-20250514", Usage{InputTokens: million}, 15.0},
		{"opus-4-1", "claude-opus-4-1", Usage{InputTokens: million}, 15.0},
		{"opus-4-1-bedrock", "claude-opus-4-1-v1:0", Usage{InputTokens: million}, 15.0},
		{"opus-4-bracket", "claude-opus-4[1m]", Usage{InputTokens: million}, 15.0},
		{"opus-4-5-family", "claude-opus-4-5", Usage{InputTokens: million}, 5.0},
		{"opus-4-8-family", "claude-opus-4-8", Usage{InputTokens: million}, 5.0},
		{"sonnet-5", "claude-sonnet-5", Usage{InputTokens: million}, 2.0},
		{"sonnet-5-5-read", "claude-sonnet-5-5", Usage{CacheReadTokens: million}, 0.1},
		{"sonnet-5-6-read", "claude-sonnet-5-6", Usage{CacheReadTokens: million}, 0.1},
		{"sonnet-4-5", "claude-sonnet-4-5", Usage{InputTokens: million}, 3.0},
		{"haiku-5-5-low-boundary", "claude-haiku-5-5", Usage{InputTokens: 100_000}, 0.01},
		{"haiku-5-5-high-boundary", "claude-haiku-5-5", Usage{InputTokens: 100_001}, 0.0500005},
		{"haiku-5-5-prompt-includes-read", "claude-haiku-5-5", Usage{InputTokens: 1, CacheReadTokens: 100_000}, 0.0050005},
		{"haiku-3-5", "claude-3-5-haiku-20241022", Usage{InputTokens: million}, 0.8},
		{"haiku-4-5-family", "claude-haiku-4-5", Usage{InputTokens: million}, 1.0},
		{"carbon", "carbon-1", Usage{InputTokens: million}, 8.0},
		{"gemini-3.5-pro", "gemini-3.5-pro", Usage{InputTokens: million}, 3.0},
		{"gemini-space-pro", "gemini 3 pro", Usage{InputTokens: million}, 3.0},
		{"gemini-pro", "gemini-pro", Usage{InputTokens: million}, 3.0},
		{"neon", "neon", Usage{InputTokens: million}, 3.0},
		{"argon", "argon-2", Usage{InputTokens: million}, 2.0},
		{"gemini-flash", "gemini-3-flash", Usage{InputTokens: million}, 0.5},
		{"unknown-sonnet-default", "mystery-model", Usage{InputTokens: million}, 3.0},
		{"write-1h", "claude-sonnet-4-6", Usage{CacheWrite1hTokens: million}, 6.0},
		{"write-5m", "claude-sonnet-4-6", Usage{CacheWrite5mTokens: million}, 3.75},
		{"write-flat", "claude-sonnet-4-6", Usage{CacheWriteTokens: million}, 3.75},
		{"write-split-wins", "claude-sonnet-4-6", Usage{CacheWriteTokens: million, CacheWrite1hTokens: 400_000}, 2.4},
		{"web-searches", "claude-sonnet-4-6", Usage{WebSearchRequests: 3}, 0.03},
	}

	for _, testCase := range cases {
		t.Run(testCase.name, func(t *testing.T) {
			got := costFor(testCase.usage, testCase.model)
			if !almostEqual(got, testCase.expected) {
				t.Fatalf("costFor(%q, %+v) = %.9f; want %.9f", testCase.model, testCase.usage, got, testCase.expected)
			}
		})
	}
}

func TestPriceRowBranchesAndMatchers(t *testing.T) {
	branchCases := []struct {
		name   string
		model  string
		tokens uint64
		want   PriceRow
	}{
		{"uppercase-folded", "CLAUDE-OPUS-5-5", 0, PriceRow{4.0, 20.0, 0.05}},
		{"kelvin-not-ascii-k", "claude-hai\u212au", 0, PriceRow{3.0, 15.0, 0.10}},
		{"haiku-5.5-dotted-high", "claude-haiku-5.5", 100_001, PriceRow{0.50, 2.50, 0.10}},
		{"haiku-5.5-dotted-low", "claude-haiku-5.5", 100_000, PriceRow{0.10, 0.50, 0.10}},
		{"later-versioned-occurrence", "haiku-5x haiku-5-5", 0, PriceRow{0.10, 0.50, 0.10}},
		{"version-stem-at-end", "haiku-5-", 0, PriceRow{1.0, 5.0, 0.10}},
		{"version-stem-other-minor", "haiku-5-6", 0, PriceRow{1.0, 5.0, 0.10}},
		{"version-stem-other-separator", "haiku-5_5", 0, PriceRow{1.0, 5.0, 0.10}},
		{"mythos-5-2", "mythos-5-2", 0, PriceRow{8.0, 40.0, 0.025}},
		{"fable-5.1-dotted", "fable-5.1", 0, PriceRow{10.0, 50.0, 0.025}},
		{"opus-5.5-dotted", "opus-5.5", 0, PriceRow{4.0, 20.0, 0.05}},
		{"sonnet-5.5-dotted", "sonnet-5.5", 0, PriceRow{2.0, 10.0, 0.05}},
		{"opus-5.6-dotted", "claude-opus-5.6", 0, PriceRow{4.0, 20.0, 0.05}},
		{"opus-5-6-dated", "claude-opus-5-6-20261201", 0, PriceRow{4.0, 20.0, 0.05}},
		{"opus-5-6-bracket", "claude-opus-5-6[1m]", 0, PriceRow{4.0, 20.0, 0.05}},
		{"sonnet-5.6-dotted", "claude-sonnet-5.6", 0, PriceRow{2.0, 10.0, 0.05}},
		{"sonnet-5-6-dated", "claude-sonnet-5-6-20261201", 0, PriceRow{2.0, 10.0, 0.05}},
		{"sonnet-5-6-bracket", "claude-sonnet-5-6[1m]", 0, PriceRow{2.0, 10.0, 0.05}},
		{"sonnet-5-bracket", "sonnet-5[1m]", 0, PriceRow{2.0, 10.0, 0.10}},
		{"sonnet-5-dash", "sonnet-5-20260101", 0, PriceRow{2.0, 10.0, 0.10}},
		{"sonnet-5-trailing-newline", "sonnet-5\n", 0, PriceRow{2.0, 10.0, 0.10}},
		{"sonnet-5-interior-newline-rejected", "sonnet-5\nx", 0, PriceRow{3.0, 15.0, 0.10}},
		{"sonnet-50-rejected", "sonnet-50", 0, PriceRow{3.0, 15.0, 0.10}},
		{"sonnet-5-second-occurrence", "sonnet-50 sonnet-5", 0, PriceRow{2.0, 10.0, 0.10}},
		{"haiku-3-5-prefix-form", "claude-haiku-3-5", 0, PriceRow{0.8, 4.0, 0.10}},
		{"orchestrator", "orchestrator-1", 0, PriceRow{3.0, 15.0, 0.10}},
		{"hydrogen", "hydrogen", 0, PriceRow{0.50, 2.50, 0.10}},
		{"fable-family", "claude-fable-4", 0, PriceRow{10.0, 50.0, 0.10}},
		{"mythos-family", "claude-mythos", 0, PriceRow{10.0, 50.0, 0.10}},
		{"opus-family", "claude-opus-4-1-5", 0, PriceRow{5.0, 25.0, 0.10}},
		{"haiku-family", "claude-3-haiku", 0, PriceRow{1.0, 5.0, 0.10}},
	}
	for _, testCase := range branchCases {
		t.Run(testCase.name, func(t *testing.T) {
			got := priceRow(testCase.model, testCase.tokens)
			if got != testCase.want {
				t.Fatalf("priceRow(%q, %d) = %+v; want %+v", testCase.model, testCase.tokens, got, testCase.want)
			}
		})
	}

	opus4Accepted := []string{
		"claude-opus-4",
		"claude-opus-4-1",
		"claude-opus-4-20250514",
		"claude-opus-4-1-20250805",
		"claude-opus-4-1-v1:0",
		"claude-opus-4@20250514",
		"claude-opus-4[1m]",
		"anthropic.claude-opus-4-20250514-v1:0",
		"claude-opus-4-v2",
		"claude-opus-4-5 claude-opus-4",
		"claude-opus-4\n",
		"claude-opus-4.1",
		"claude-opus-4.1-thinking",
		"claude-opus-4-thinking",
	}
	for _, model := range opus4Accepted {
		if got := priceRow(model, 0).InputRate; got != 15.0 {
			t.Errorf("expected opus-4 exact rate 15.0 for %q, got %v", model, got)
		}
	}

	opus4Rejected := []string{
		"claude-opus-4-5",
		"claude-opus-4-6",
		"claude-opus-4-1-5",
		"claude-opus-40",
		"claude-opus-4-",
		"claude-opus-4-2025",
		"claude-opus-4-202505141",
		"claude-opus-4-v",
		"claude-opus-4-v1:",
		"claude-opus-4-1x",
		"claude-opus-4-5 claude-opus-4-5",
		"claude-opus-4\nx",
		"claude-opus-4.5",
		"claude-opus-4.10",
		"claude-opus-4-thinkingx",
	}
	for _, model := range opus4Rejected {
		if got := priceRow(model, 0).InputRate; got == 15.0 {
			t.Errorf("expected opus-4 exact matcher to reject %q, got 15.0", model)
		}
	}

	geminiProAccepted := []string{
		"gemini-pro",
		"gemini pro",
		"gemini\vpro",
		"gemini-3-pro",
		"gemini 3.5 pro",
		"gemini-3.5-pro",
		"gemini3pro",
		"gemini--  3 -pro",
		"gemini-x gemini-pro",
		"gemini-10.25pro",
	}
	for _, model := range geminiProAccepted {
		if !geminiProPattern.MatchString(model) {
			t.Errorf("expected geminiProPattern to match %q", model)
		}
	}

	geminiProRejected := []string{
		"gemini",
		"gemini-",
		"gemini-3",
		"gemini-3.",
		"gemini-3.pro",
		"gemini-3.5.pro",
		"gemini-ultra",
		"gemini-3-flash",
	}
	for _, model := range geminiProRejected {
		if geminiProPattern.MatchString(model) {
			t.Errorf("expected geminiProPattern to reject %q", model)
		}
	}
}

func TestUsagePromptTokensAndSaturation(t *testing.T) {
	splitOnly := Usage{
		InputTokens:        1,
		CacheReadTokens:    2,
		OutputTokens:       1000,
		CacheWrite5mTokens: 4,
		CacheWrite1hTokens: 8,
	}
	if got := usagePromptTokens(splitOnly); got != 15 {
		t.Fatalf("usagePromptTokens(splitOnly) = %d; want 15", got)
	}
	splitOnly.CacheWriteTokens = 16
	if got := usagePromptTokens(splitOnly); got != 19 {
		t.Fatalf("usagePromptTokens(totalWins) = %d; want 19", got)
	}
	splitOnly.InputTokens = math.MaxUint64
	if got := usagePromptTokens(splitOnly); got != math.MaxUint64 {
		t.Fatalf("usagePromptTokens(saturated input) = %d; want MaxUint64", got)
	}
	hugeSplit := Usage{CacheWrite5mTokens: math.MaxUint64, CacheWrite1hTokens: 1}
	if got := usagePromptTokens(hugeSplit); got != math.MaxUint64 {
		t.Fatalf("usagePromptTokens(saturated split) = %d; want MaxUint64", got)
	}
	if got := priceRow("haiku-5-5", usagePromptTokens(hugeSplit)).InputRate; got != 0.50 {
		t.Fatalf("saturated prompt tokens should hit haiku-5-5 high tier, got %v", got)
	}
}

func TestParseUsageLenient(t *testing.T) {
	fullJSON := `{"input_tokens":1,"output_tokens":2.9,"cache_read_input_tokens":3,` +
		`"cache_creation_input_tokens":4,"extra":"x",` +
		`"cache_creation":{"ephemeral_5m_input_tokens":5,"ephemeral_1h_input_tokens":6,"other":7},` +
		`"server_tool_use":{"web_search_requests":8,"other":9}}`
	full := parseUsage([]byte(fullJSON))
	wantFull := Usage{
		InputTokens:        1,
		OutputTokens:       2,
		CacheReadTokens:    3,
		CacheWriteTokens:   4,
		CacheWrite5mTokens: 5,
		CacheWrite1hTokens: 6,
		WebSearchRequests:  8,
	}
	if full != wantFull {
		t.Fatalf("full usage = %+v; want %+v", full, wantFull)
	}

	lenientJSON := `{"input_tokens":"5","output_tokens":true,"cache_read_input_tokens":-1,` +
		`"cache_creation_input_tokens":1e300,"web":2e2}`
	lenient := parseUsage([]byte(lenientJSON))
	if lenient != (Usage{}) {
		t.Fatalf("lenient usage = %+v; want all zeros", lenient)
	}

	scientific := parseUsage([]byte(`{"input_tokens":1000000.9,"output_tokens":2e2}`))
	if scientific.InputTokens != 1_000_000 || scientific.OutputTokens != 200 {
		t.Fatalf("scientific usage = %+v; want Input=1000000 Output=200", scientific)
	}
	if !almostEqual(costFor(Usage{InputTokens: scientific.InputTokens}, "claude-sonnet-4-6"), 3.0) {
		t.Fatalf("truncated input cost mismatch")
	}

	nonObjectsJSON := `{"cache_creation":{"ephemeral_5m_input_tokens":5},"server_tool_use":{"web_search_requests":2},` +
		`"cache_creation":3,"server_tool_use":"x"}`
	nonObjects := parseUsage([]byte(nonObjectsJSON))
	if nonObjects.CacheWrite5mTokens != 0 || nonObjects.WebSearchRequests != 0 {
		t.Fatalf("later non-object nested fields should reset to zero: %+v", nonObjects)
	}

	nonObjectUsage := parseUsage([]byte(`"not-an-object"`))
	if nonObjectUsage != (Usage{}) {
		t.Fatalf("scalar Usage should reset to zero: %+v", nonObjectUsage)
	}
}

func TestPoolForModel(t *testing.T) {
	cases := []struct {
		model string
		want  string
	}{
		{"Claude-Opus-5-5", "3p"},
		{"Gemini-3-Pro", "gemini"},
		{"gpt-9", ""},
		{"", ""},
		{"mythos", "3p"},
		{"FLASH", "gemini"},
		{"x-neon-y", "gemini"},
		{"gemini-claude", "3p"},
		{"clau", ""},
		{"clauXde", ""},
	}
	for _, testCase := range cases {
		if got := poolForModel(testCase.model); got != testCase.want {
			t.Errorf("poolForModel(%q) = %q; want %q", testCase.model, got, testCase.want)
		}
	}
}

// TestReadTurnKeysMatchExactly pins SPEC's exact key matching: a key that
// differs from the real one only in case is an unknown key, never the field.
func TestReadTurnKeysMatchExactly(t *testing.T) {
	const assistant = `"role":"assistant","id":"m","model":"claude-opus-5-5"`
	cases := []struct {
		name string
		line string
	}{
		{"Message", `{"timestamp":"2026-01-01T00:00:00Z","Message":{` + assistant + `,"usage":{"input_tokens":1000000}}}`},
		{"Usage", `{"timestamp":"2026-01-01T00:00:00Z","message":{` + assistant + `,"Usage":{"input_tokens":1000000}}}`},
		{"INPUT_TOKENS", `{"timestamp":"2026-01-01T00:00:00Z","message":{` + assistant + `,"usage":{"INPUT_TOKENS":1000000}}}`},
	}
	for _, testCase := range cases {
		turn, ok := readTurn([]byte(testCase.line))
		if !ok {
			t.Fatalf("%s: readTurn rejected a valid object", testCase.name)
		}
		if cost := costFor(turn.usage, turn.model); cost != 0 {
			t.Errorf("%s: cost = %v; want 0 (key must not match case-insensitively)", testCase.name, cost)
		}
	}

	timestampTurn, _ := readTurn([]byte(`{"TIMESTAMP":"2026-01-01T00:00:00Z","message":{` + assistant + `}}`))
	if timestampTurn.timestamp != "" {
		t.Errorf("TIMESTAMP filled timestamp: %q", timestampTurn.timestamp)
	}

	plannerTurn, _ := readTurn([]byte(`{"Type":"PLANNER_RESPONSE","created_at":"2026-01-01T00:00:00Z","model":"claude-opus-5-5","input_tokens":1000000}`))
	if plannerTurn.isAntigravity || plannerTurn.isAssistant {
		t.Errorf("Type selected the Antigravity shape: %+v", plannerTurn)
	}

	variantTurn, _ := readTurn([]byte(`{"timestamp":"2026-01-01T00:00:00Z","message":{"role":"assistant","model":"claude-opus-5-5","Model":"x"}}`))
	if variantTurn.model != "claude-opus-5-5" {
		t.Errorf("Model overrode model: %q", variantTurn.model)
	}
}
