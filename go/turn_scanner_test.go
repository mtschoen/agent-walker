package main

import (
	"bytes"
	"testing"
)

// The reference decoder below is the nested UnmarshalJSON chain readTurn used
// before the single-pass scanner. The differential tests hold the scanner to
// it on every input, malformed and mistyped lines included.

type referenceCacheCreation struct {
	Ephemeral5mInputTokens lenientCount `json:"ephemeral_5m_input_tokens"`
	Ephemeral1hInputTokens lenientCount `json:"ephemeral_1h_input_tokens"`
}

func (creation *referenceCacheCreation) UnmarshalJSON(raw []byte) error {
	*creation = referenceCacheCreation{}
	type alias referenceCacheCreation
	var parsed alias
	if err := transcriptJSON.Unmarshal(raw, &parsed); err == nil {
		*creation = referenceCacheCreation(parsed)
	}
	return nil
}

type referenceServerToolUse struct {
	WebSearchRequests lenientCount `json:"web_search_requests"`
}

func (toolUse *referenceServerToolUse) UnmarshalJSON(raw []byte) error {
	*toolUse = referenceServerToolUse{}
	type alias referenceServerToolUse
	var parsed alias
	if err := transcriptJSON.Unmarshal(raw, &parsed); err == nil {
		*toolUse = referenceServerToolUse(parsed)
	}
	return nil
}

type referenceUsageFields struct {
	InputTokens              lenientCount           `json:"input_tokens"`
	OutputTokens             lenientCount           `json:"output_tokens"`
	CacheReadInputTokens     lenientCount           `json:"cache_read_input_tokens"`
	CacheCreationInputTokens lenientCount           `json:"cache_creation_input_tokens"`
	CacheCreation            referenceCacheCreation `json:"cache_creation"`
	ServerToolUse            referenceServerToolUse `json:"server_tool_use"`
}

type referenceUsage Usage

func (usageValue *referenceUsage) UnmarshalJSON(raw []byte) error {
	*usageValue = referenceUsage{}
	var parsed referenceUsageFields
	if err := transcriptJSON.Unmarshal(raw, &parsed); err == nil {
		*usageValue = referenceUsage{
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

type referenceMessage struct {
	Role  lenientString  `json:"role"`
	ID    lenientString  `json:"id"`
	Model lenientString  `json:"model"`
	Usage referenceUsage `json:"usage"`
}

func (messageValue *referenceMessage) UnmarshalJSON(raw []byte) error {
	*messageValue = referenceMessage{}
	type alias referenceMessage
	var parsed alias
	if err := transcriptJSON.Unmarshal(raw, &parsed); err == nil {
		*messageValue = referenceMessage(parsed)
	}
	return nil
}

type referenceTurnLine struct {
	Timestamp           lenientString    `json:"timestamp"`
	Message             referenceMessage `json:"message"`
	Type                lenientString    `json:"type"`
	CreatedAt           lenientString    `json:"created_at"`
	StepIndex           stepIndexField   `json:"step_index"`
	Model               lenientString    `json:"model"`
	InputTokens         lenientCount     `json:"input_tokens"`
	CacheReadTokens     lenientCount     `json:"cache_read_tokens"`
	CacheCreationTokens lenientCount     `json:"cache_creation_tokens"`
	OutputTokens        lenientCount     `json:"output_tokens"`
}

// referenceReadTurn is the former readTurn, except that a non-assistant
// Claude turn reports only isAssistant false, as readTurn now does.
func referenceReadTurn(line []byte) (turnFields, bool) {
	trimmed := bytes.TrimSpace(line)
	if len(trimmed) == 0 || trimmed[0] != '{' {
		return turnFields{}, false
	}
	var raw referenceTurnLine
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
	if raw.Message.Role != "assistant" {
		return turnFields{}, true
	}
	return turnFields{
		messageID:   string(raw.Message.ID),
		timestamp:   string(raw.Timestamp),
		model:       string(raw.Message.Model),
		usage:       Usage(raw.Message.Usage),
		isAssistant: true,
	}, true
}

// turnScannerCases covers each lenient rule, repeated keys, escapes,
// whitespace and malformed JSON at every nesting level.
var turnScannerCases = []string{
	`{"timestamp":"2026-05-10T11:30:00Z","message":{"role":"assistant","id":"msg-1","model":"claude-opus-4-8","usage":{"input_tokens":5,"output_tokens":7,"cache_read_input_tokens":11,"cache_creation_input_tokens":13,"cache_creation":{"ephemeral_5m_input_tokens":2,"ephemeral_1h_input_tokens":6},"server_tool_use":{"web_search_requests":1}}}}`,
	` { "timestamp" : "t" , "message" : { "role" : "assistant" , "id" : "a" , "usage" : { "input_tokens" : 3 } } } `,
	"{\t\"message\":\r\n{\"role\":\"assistant\",\"usage\":{\"output_tokens\":4}}}",
	`{"message":{"role":"assistant","id":"a","id":null,"model":"m","model":5}}`,
	`{"message":{"role":"assistant","usage":{"input_tokens":5},"usage":{"output_tokens":3}}}`,
	`{"message":{"role":"assistant","usage":{"input_tokens":5},"usage":null}}`,
	`{"message":{"role":"assistant","id":"first"},"message":{"role":"assistant","model":"second"}}`,
	`{"message":{"role":"assistant","id":"first"},"message":null}`,
	`{"message":{"role":"assistant","id":"first"},"message":[1,2]}`,
	`{"message":"assistant"}`,
	`{"message":{"role":"user","id":"u"}}`,
	`{"message":{"role":"assist\u0061nt","id":"esc\"aped\\","model":"\u00e9\ud800x"}}`,
	`{"message":{"\u0072ole":"assistant","i\u0064":"escaped-key"}}`,
	`{"message":{"Role":"assistant"}}`,
	`{"message":{"role":"assistant","usage":{"input_tokens":1.9,"output_tokens":2e2,"cache_read_input_tokens":-0,"cache_creation_input_tokens":-1}}}`,
	`{"message":{"role":"assistant","usage":{"input_tokens":18446744073709551615,"output_tokens":18446744073709551616,"cache_read_input_tokens":9999999999999999999,"cache_creation_input_tokens":99999999999999999999}}}`,
	`{"message":{"role":"assistant","usage":{"input_tokens":"5","output_tokens":true,"cache_read_input_tokens":null,"cache_creation_input_tokens":[1]}}}`,
	`{"message":{"role":"assistant","usage":{"cache_creation":{"ephemeral_5m_input_tokens":5},"cache_creation":3,"server_tool_use":{"web_search_requests":2},"server_tool_use":{}}}}`,
	`{"message":{"role":"assistant","usage":{"input_tokens":1E3,"output_tokens":0.5e1,"cache_read_input_tokens":1e400}}}`,
	`{"message":{"role":"assistant","content":[{"type":"text","text":"a \"quoted\" } ] { [ string\\"},{"nested":{"deep":[[],{}]}}],"usage":{"input_tokens":9}}}`,
	`{"type":"PLANNER_RESPONSE","step_index":3,"created_at":"2026-05-10T11:30:00Z","model":"carbon","input_tokens":1,"cache_read_tokens":2,"cache_creation_tokens":3,"output_tokens":4}`,
	`{"type":"PLANNER_RESPONSE","step_index":"7","step_index":null,"created_at":5,"model":null}`,
	`{"type":"PLANNER_\u0052ESPONSE","step_index":-2,"input_tokens":2.9}`,
	`{"type":"PLANNER_RESPONSE","step_index":1.5,"message":{"role":"user"}}`,
	`{"type":5,"message":{"role":"assistant"}}`,
	`{}`, `{ }`, `{"a":{}}`, `{"a":[]}`, `{"a":true,"b":false,"c":null,"d":-1.5e-3}`,
	``, `   `, `[1]`, `null`, `"text"`, `{garbage`, `{"a":1}x`, `{"a":1,}`, `{"a" 1}`,
	`{"a":01}`, `{"a":1.}`, `{"a":-}`, `{"a":"unterminated}`, `{"a":"bad \x escape"}`,
	`{"message":{"role":"assistant","usage":{"input_tokens":01}}}`,
	`{"message":{"role":"assistant","usage":{"input_tokens":5}}`,
	`{"message":{"role":"assistant","usage":{"input_tokens":5}}}}`,
	"{\"a\":\"raw\tcontrol\"}",
	"{\"a\":1}\n",
	"{\"a\":1}\v",
	"\v{\"a\":1}",
	`{"a":tru}`, `{"a":nul}`, `{"a":[1 2]}`, `{"a":{"b"}}`,
	`{"\0":[0]}`, `{"ok":1,"\q":2}`, `{"content":{"\0":1}}`,
	`{"message":{"role":"assistant","id":"kept","\0":1}}`,
	`{"message":{"role":"assistant","usage":{"input_tokens":5,"\0":1}}}`,
	`{"message":{"role":"assistant","usage":{"input_tokens":5,"cache_creation":{"ephemeral_5m_input_tokens":2,"\0":1},"server_tool_use":{"web_search_requests":3,"\0":1}}}}`,
}

func TestReadTurnMatchesReference(t *testing.T) {
	for _, line := range turnScannerCases {
		assertReadTurnMatchesReference(t, []byte(line))
	}
}

func FuzzReadTurnMatchesReference(f *testing.F) {
	for _, line := range turnScannerCases {
		f.Add([]byte(line))
	}
	f.Fuzz(func(t *testing.T, line []byte) {
		assertReadTurnMatchesReference(t, line)
	})
}

func assertReadTurnMatchesReference(t *testing.T, line []byte) {
	t.Helper()
	got, gotOK := readTurn(line)
	want, wantOK := referenceReadTurn(line)
	if got != want || gotOK != wantOK {
		t.Fatalf("readTurn(%q) = (%+v, %v); reference (%+v, %v)", line, got, gotOK, want, wantOK)
	}
}

func TestDecodeCountPlainDigits(t *testing.T) {
	cases := map[string]uint64{"": 0, "0": 0, "42": 42, "9999999999999999999": 9999999999999999999, "18446744073709551615": 18446744073709551615}
	for raw, want := range cases {
		if got := decodeCount([]byte(raw)); got != want {
			t.Errorf("decodeCount(%q) = %d; want %d", raw, got, want)
		}
	}
}

func TestJSONValueEndScalarAtEndOfInput(t *testing.T) {
	if end := jsonValueEnd([]byte("12345"), 0); end != 5 {
		t.Fatalf("jsonValueEnd = %d; want 5", end)
	}
}
