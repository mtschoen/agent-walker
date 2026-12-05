// Price model and turn line parser shared across cost, events, and pace-hourly.
// Mirrors SPEC.md "Pricing" / "Antigravity lines", shared/pricing_model.py, cpp/pricing.hpp, and cpp/turn.hpp.
package main

import (
	"bytes"
	"math"
	"math/bits"
	"regexp"
	"strconv"
	"strings"

	"github.com/bytedance/sonic"
)

const (
	webSearchCostUSD    = 0.01
	cacheReadMultiplier = 0.10
	writeMultiplier5m   = 1.25
	writeMultiplier1h   = 2.0
	haiku55TierTokens   = 100_000
)

// transcriptJSON is the one decoder configuration for transcript lines (cost,
// events, pace-hourly and every custom UnmarshalJSON below). SPEC keys match
// exactly, so CaseSensitive stops "Message" or "INPUT_TOKENS" from filling the
// real fields; sonic honours it only on its native path (sonic_native_test.go).
var transcriptJSON = sonic.Config{CaseSensitive: true}.Froze()

// PriceRow holds per-MTok rates and the cache-read multiplier for a model tier.
type PriceRow struct {
	InputRate           float64
	OutputRate          float64
	CacheReadMultiplier float64
}

// Usage holds per-turn token and server-side tool counts.
type Usage struct {
	InputTokens        uint64
	OutputTokens       uint64
	CacheReadTokens    uint64
	CacheWriteTokens   uint64
	CacheWrite5mTokens uint64
	CacheWrite1hTokens uint64
	WebSearchRequests  uint64
}

// lenientString unmarshals a JSON string; any other type resets the field to absent.
type lenientString string

func (target *lenientString) UnmarshalJSON(raw []byte) error {
	*target = ""
	var value string
	if err := transcriptJSON.Unmarshal(raw, &value); err == nil {
		*target = lenientString(value)
	}
	return nil
}

// lenientCount accepts any JSON number truncated toward zero in [0, math.MaxUint64];
// out-of-range numbers and non-number tokens reset the field to 0.
type lenientCount uint64

func (target *lenientCount) UnmarshalJSON(raw []byte) error {
	*target = 0
	var whole uint64
	if err := transcriptJSON.Unmarshal(raw, &whole); err == nil {
		*target = lenientCount(whole)
		return nil
	}
	var numeric float64
	if err := transcriptJSON.Unmarshal(raw, &numeric); err == nil && numeric >= 0 && numeric < 18446744073709551616.0 {
		*target = lenientCount(uint64(numeric))
	}
	return nil
}

type cacheCreationJSON struct {
	Ephemeral5mInputTokens lenientCount `json:"ephemeral_5m_input_tokens"`
	Ephemeral1hInputTokens lenientCount `json:"ephemeral_1h_input_tokens"`
}

func (creation *cacheCreationJSON) UnmarshalJSON(raw []byte) error {
	*creation = cacheCreationJSON{}
	type alias cacheCreationJSON
	var parsed alias
	if err := transcriptJSON.Unmarshal(raw, &parsed); err == nil {
		*creation = cacheCreationJSON(parsed)
	}
	return nil
}

type serverToolUseJSON struct {
	WebSearchRequests lenientCount `json:"web_search_requests"`
}

func (toolUse *serverToolUseJSON) UnmarshalJSON(raw []byte) error {
	*toolUse = serverToolUseJSON{}
	type alias serverToolUseJSON
	var parsed alias
	if err := transcriptJSON.Unmarshal(raw, &parsed); err == nil {
		*toolUse = serverToolUseJSON(parsed)
	}
	return nil
}

type usageJSON struct {
	InputTokens              lenientCount      `json:"input_tokens"`
	OutputTokens             lenientCount      `json:"output_tokens"`
	CacheReadInputTokens     lenientCount      `json:"cache_read_input_tokens"`
	CacheCreationInputTokens lenientCount      `json:"cache_creation_input_tokens"`
	CacheCreation            cacheCreationJSON `json:"cache_creation"`
	ServerToolUse            serverToolUseJSON `json:"server_tool_use"`
}

// UnmarshalJSON decodes a message.usage object leniently per field; non-object
// values reset Usage to all zeros without failing the enclosing line.
func (usageValue *Usage) UnmarshalJSON(raw []byte) error {
	*usageValue = Usage{}
	var parsed usageJSON
	if err := transcriptJSON.Unmarshal(raw, &parsed); err == nil {
		*usageValue = Usage{
			InputTokens:        uint64(parsed.InputTokens),
			OutputTokens:       uint64(parsed.OutputTokens),
			CacheReadTokens:    uint64(parsed.CacheReadInputTokens),
			CacheWriteTokens:   uint64(parsed.CacheCreationInputTokens),
			CacheWrite5mTokens: uint64(parsed.CacheCreation.Ephemeral5mInputTokens),
			CacheWrite1hTokens: uint64(parsed.CacheCreation.Ephemeral1hInputTokens),
			WebSearchRequests:  uint64(parsed.ServerToolUse.WebSearchRequests),
		}
	}
	return nil
}

var (
	// RE2 `$` matches only at end-of-text; `\n?$` matches end-of-text or right
	// before a final trailing newline, matching Python re `$` and C++ at_end.
	opus4ExactPattern = regexp.MustCompile(`opus-4(?:-1)?(?:[-@]\d{8})?(?:-v\d+(?::\d+)?)?(?:\[|\n?$)`)
	// RE2 `\s` excludes vertical tab `\v`; `[\s\v-]` matches ASCII whitespace + `-`.
	geminiProPattern = regexp.MustCompile(`gemini[\s\v-]*(?:\d+(?:\.\d+)?[\s\v-]*)?pro`)

	thirdPartyPoolSubstrings = [...]string{"claude", "opus", "sonnet", "haiku", "fable", "mythos"}
	geminiPoolSubstrings     = [...]string{"gemini", "orchestrator", "carbon", "neon", "argon", "hydrogen", "flash"}
)

func lowercaseASCII(text string) string {
	lowered := make([]byte, len(text))
	for index := 0; index < len(text); index++ {
		character := text[index]
		if character >= 'A' && character <= 'Z' {
			character += 'a' - 'A'
		}
		lowered[index] = character
	}
	return string(lowered)
}

func saturatingAdd(left, right uint64) uint64 {
	sum, carry := bits.Add64(left, right, 0)
	if carry != 0 {
		return math.MaxUint64
	}
	return sum
}

func usagePromptTokens(usage Usage) uint64 {
	write := usage.CacheWriteTokens
	if write == 0 {
		write = saturatingAdd(usage.CacheWrite5mTokens, usage.CacheWrite1hTokens)
	}
	return saturatingAdd(saturatingAdd(usage.InputTokens, usage.CacheReadTokens), write)
}

func containsVersioned(id, stem, minor string) bool {
	return strings.Contains(id, stem+"-"+minor) || strings.Contains(id, stem+"."+minor)
}

func isFableVersion(id, minor string) bool {
	return containsVersioned(id, "fable-5", minor) || containsVersioned(id, "mythos-5", minor)
}

func isSonnet5(id string) bool {
	return strings.Contains(id, "sonnet-5-") ||
		strings.Contains(id, "sonnet-5[") ||
		strings.HasSuffix(id, "sonnet-5") ||
		strings.HasSuffix(id, "sonnet-5\n")
}

// priceRow returns the (inputRate, outputRate, cacheReadMultiplier) row for model.
// First match wins, in the order of SPEC.md "Pricing".
func priceRow(model string, promptTokens uint64) PriceRow {
	id := lowercaseASCII(model)
	haiku55 := containsVersioned(id, "haiku-5", "5")
	switch {
	case haiku55 && promptTokens > haiku55TierTokens:
		return PriceRow{0.50, 2.50, cacheReadMultiplier}
	case isFableVersion(id, "2"):
		return PriceRow{8.0, 40.0, 0.025}
	case isFableVersion(id, "1"):
		return PriceRow{10.0, 50.0, 0.025}
	case containsVersioned(id, "opus-5", "5"):
		return PriceRow{4.0, 20.0, 0.05}
	case opus4ExactPattern.MatchString(id):
		return PriceRow{15.0, 75.0, cacheReadMultiplier}
	case containsVersioned(id, "sonnet-5", "5"):
		return PriceRow{2.0, 10.0, 0.05}
	case isSonnet5(id):
		return PriceRow{2.0, 10.0, cacheReadMultiplier}
	case haiku55:
		return PriceRow{0.10, 0.50, cacheReadMultiplier}
	case strings.Contains(id, "haiku-3-5") || strings.Contains(id, "3-5-haiku"):
		return PriceRow{0.8, 4.0, cacheReadMultiplier}
	case strings.Contains(id, "carbon"):
		return PriceRow{8.0, 40.0, cacheReadMultiplier}
	case strings.Contains(id, "neon") || strings.Contains(id, "orchestrator") || geminiProPattern.MatchString(id):
		return PriceRow{3.0, 15.0, cacheReadMultiplier}
	case strings.Contains(id, "argon"):
		return PriceRow{2.0, 10.0, cacheReadMultiplier}
	case strings.Contains(id, "hydrogen") || strings.Contains(id, "flash"):
		return PriceRow{0.50, 2.50, cacheReadMultiplier}
	case strings.Contains(id, "fable") || strings.Contains(id, "mythos"):
		return PriceRow{10.0, 50.0, cacheReadMultiplier}
	case strings.Contains(id, "opus"):
		return PriceRow{5.0, 25.0, cacheReadMultiplier}
	case strings.Contains(id, "haiku"):
		return PriceRow{1.0, 5.0, cacheReadMultiplier}
	default:
		return PriceRow{3.0, 15.0, cacheReadMultiplier}
	}
}

// costFor computes the USD cost of one assistant turn.
func costFor(usage Usage, model string) float64 {
	row := priceRow(model, usagePromptTokens(usage))
	var weightedWrites float64
	if usage.CacheWrite5mTokens != 0 || usage.CacheWrite1hTokens != 0 {
		weightedWrites = float64(usage.CacheWrite5mTokens)*writeMultiplier5m +
			float64(usage.CacheWrite1hTokens)*writeMultiplier1h
	} else {
		weightedWrites = float64(usage.CacheWriteTokens) * writeMultiplier5m
	}
	tokenCost := (float64(usage.InputTokens)*row.InputRate+
		float64(usage.CacheReadTokens)*(row.InputRate*row.CacheReadMultiplier)+
		float64(usage.OutputTokens)*row.OutputRate)/1_000_000.0 +
		weightedWrites*row.InputRate/1_000_000.0
	return tokenCost + float64(usage.WebSearchRequests)*webSearchCostUSD
}

// poolForModel maps a model id to its Antigravity quota pool ("3p" or "gemini")
// by ASCII case-insensitive substring, or "" when neither list matches.
func poolForModel(model string) string {
	id := lowercaseASCII(model)
	for _, needle := range thirdPartyPoolSubstrings {
		if strings.Contains(id, needle) {
			return "3p"
		}
	}
	for _, needle := range geminiPoolSubstrings {
		if strings.Contains(id, needle) {
			return "gemini"
		}
	}
	return ""
}

// stepIndexField renders an integer or string JSON step_index into text;
// null, floats, booleans, arrays, and objects leave hasValue false.
type stepIndexField struct {
	hasValue bool
	text     string
}

func (field *stepIndexField) UnmarshalJSON(raw []byte) error {
	*field = stepIndexField{}
	trimmed := string(bytes.TrimSpace(raw))
	if strings.HasPrefix(trimmed, "\"") {
		var textValue string
		if err := transcriptJSON.Unmarshal(raw, &textValue); err == nil {
			field.hasValue = true
			field.text = textValue
		}
		return nil
	}
	if signedValue, err := strconv.ParseInt(trimmed, 10, 64); err == nil {
		field.hasValue = true
		field.text = strconv.FormatInt(signedValue, 10)
		return nil
	}
	if unsignedValue, err := strconv.ParseUint(trimmed, 10, 64); err == nil {
		field.hasValue = true
		field.text = strconv.FormatUint(unsignedValue, 10)
	}
	return nil
}

type claudeMessage struct {
	Role  lenientString `json:"role"`
	ID    lenientString `json:"id"`
	Model lenientString `json:"model"`
	Usage Usage         `json:"usage"`
}

func (messageValue *claudeMessage) UnmarshalJSON(raw []byte) error {
	*messageValue = claudeMessage{}
	type alias claudeMessage
	var parsed alias
	if err := transcriptJSON.Unmarshal(raw, &parsed); err == nil {
		*messageValue = claudeMessage(parsed)
	}
	return nil
}

type rawTurnLine struct {
	Timestamp           lenientString  `json:"timestamp"`
	Message             claudeMessage  `json:"message"`
	Type                lenientString  `json:"type"`
	CreatedAt           lenientString  `json:"created_at"`
	StepIndex           stepIndexField `json:"step_index"`
	Model               lenientString  `json:"model"`
	InputTokens         lenientCount   `json:"input_tokens"`
	CacheReadTokens     lenientCount   `json:"cache_read_tokens"`
	CacheCreationTokens lenientCount   `json:"cache_creation_tokens"`
	OutputTokens        lenientCount   `json:"output_tokens"`
}

type turnFields struct {
	messageID     string
	timestamp     string
	model         string
	usage         Usage
	isAssistant   bool
	isAntigravity bool
}

// readTurn parses one JSONL line into turnFields. Returns false when the line
// is empty, malformed, or not a JSON object. A top-level type of
// "PLANNER_RESPONSE" selects the Antigravity turn shape.
func readTurn(line []byte) (turnFields, bool) {
	trimmed := bytes.TrimSpace(line)
	if len(trimmed) == 0 || trimmed[0] != '{' {
		return turnFields{}, false
	}
	var raw rawTurnLine
	if err := transcriptJSON.Unmarshal(trimmed, &raw); err != nil {
		return turnFields{}, false
	}
	if raw.Type == "PLANNER_RESPONSE" {
		messageID := ""
		if raw.StepIndex.hasValue {
			messageID = "agy-step:" + raw.StepIndex.text
		}
		return turnFields{
			messageID: messageID,
			timestamp: string(raw.CreatedAt),
			model:     string(raw.Model),
			usage: Usage{
				InputTokens:      uint64(raw.InputTokens),
				OutputTokens:     uint64(raw.OutputTokens),
				CacheReadTokens:  uint64(raw.CacheReadTokens),
				CacheWriteTokens: uint64(raw.CacheCreationTokens),
			},
			isAssistant:   true,
			isAntigravity: true,
		}, true
	}
	return turnFields{
		messageID:   string(raw.Message.ID),
		timestamp:   string(raw.Timestamp),
		model:       string(raw.Message.Model),
		usage:       raw.Message.Usage,
		isAssistant: raw.Message.Role == "assistant",
	}, true
}
