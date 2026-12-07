// Single-pass turn line reader shared by cost, events and pace-hourly.
// Mirrors SPEC.md "Pricing" / "Antigravity lines": every field is lenient, and
// a repeated key replaces the earlier value whole, so each field is a pure
// function of the last raw token seen for its key. sonic checks the line once
// using its own parser acceptance rules (preserving sonic's existing leniency,
// not strict JSON syntax); the walk below then slices member tokens out of
// that sonic-accepted input and decodes the handful of fields a turn needs.

package main

import (
	"bytes"
	"unsafe"
)

// skipEveryMember gives sonic a target with no fields, so checking a line
// skips every member with the same acceptance rules the field decoders used to
// apply.
type skipEveryMember struct{}

// validTurnLine reports whether sonic accepts line as one JSON value. The
// string view shares line's bytes without copying; sonic reads it only for
// this call and the discarded error is never formatted.
func validTurnLine(line []byte) bool {
	var sink skipEveryMember
	return transcriptJSON.UnmarshalFromString(unsafe.String(unsafe.SliceData(line), len(line)), &sink) == nil
}

func isJSONWhitespace(character byte) bool {
	return character == ' ' || character == '\t' || character == '\n' || character == '\r'
}

func skipJSONWhitespace(data []byte, position int) int {
	for isJSONWhitespace(data[position]) {
		position++
	}
	return position
}

// jsonStringEnd returns the index just past the closing quote of the string
// whose opening quote is at start.
func jsonStringEnd(data []byte, start int) int {
	position := start + 1
	for {
		quote := position + bytes.IndexByte(data[position:], '"')
		backslashes := 0
		for data[quote-1-backslashes] == '\\' {
			backslashes++
		}
		if backslashes%2 == 0 {
			return quote + 1
		}
		position = quote + 1
	}
}

// jsonValueEnd returns the index just past the value that starts at start.
func jsonValueEnd(data []byte, start int) int {
	switch data[start] {
	case '"':
		return jsonStringEnd(data, start)
	case '{', '[':
		depth := 0
		position := start
		for {
			switch data[position] {
			case '"':
				position = jsonStringEnd(data, position)
				continue
			case '{', '[':
				depth++
			case '}', ']':
				depth--
				if depth == 0 {
					return position + 1
				}
			}
			position++
		}
	default:
		position := start
		for position < len(data) {
			switch character := data[position]; {
			case character == ',' || character == '}' || character == ']' || isJSONWhitespace(character):
				return position
			}
			position++
		}
		return position
	}
}

// forEachMember visits the name and raw value token of every member of the
// sonic-accepted JSON object in object, in order. A name with escapes is decoded
// first; the name slice is only valid for that call. It returns false, after
// visiting the members before it, at a name whose escapes sonic rejects: the
// struct decode this replaces failed the whole object there.
func forEachMember(object []byte, visit func(name, value []byte)) bool {
	position := skipJSONWhitespace(object, 1)
	if object[position] == '}' {
		return true
	}
	for {
		keyEnd := jsonStringEnd(object, position)
		name := object[position+1 : keyEnd-1]
		if bytes.IndexByte(name, '\\') >= 0 {
			var decoded string
			if transcriptJSON.Unmarshal(object[position:keyEnd], &decoded) != nil {
				return false
			}
			name = []byte(decoded)
		}
		position = skipJSONWhitespace(object, keyEnd)
		valueStart := skipJSONWhitespace(object, position+1)
		valueEnd := jsonValueEnd(object, valueStart)
		visit(name, object[valueStart:valueEnd])
		position = skipJSONWhitespace(object, valueEnd)
		if object[position] == '}' {
			return true
		}
		position = skipJSONWhitespace(object, position+1)
	}
}

// decodeJSONText returns the text of a JSON string token, or "" for any other
// token (null included), as lenientString does. A string without escapes is
// its own bytes; an escaped one goes through sonic.
func decodeJSONText(raw []byte) string {
	if len(raw) == 0 || raw[0] != '"' {
		return ""
	}
	if bytes.IndexByte(raw, '\\') < 0 {
		return string(raw[1 : len(raw)-1])
	}
	var text lenientString
	_ = text.UnmarshalJSON(raw)
	return string(text)
}

// jsonTextEquals compares a token's text with want without allocating when
// the token has no escapes.
func jsonTextEquals(raw []byte, want string) bool {
	if len(raw) > 0 && raw[0] == '"' && bytes.IndexByte(raw, '\\') < 0 {
		return string(raw[1:len(raw)-1]) == want
	}
	return decodeJSONText(raw) == want
}

// maximumPlainCountDigits is the longest digit run that always fits a uint64.
const maximumPlainCountDigits = 19

// decodeCount applies lenientCount to a raw token; an absent member is 0. A
// plain run of up to 19 digits is parsed inline, anything else goes through
// lenientCount itself.
func decodeCount(raw []byte) uint64 {
	if len(raw) == 0 {
		return 0
	}
	if len(raw) <= maximumPlainCountDigits {
		var whole uint64
		plain := true
		for _, character := range raw {
			if character < '0' || character > '9' {
				plain = false
				break
			}
			whole = whole*10 + uint64(character-'0')
		}
		if plain {
			return whole
		}
	}
	var count lenientCount
	_ = count.UnmarshalJSON(raw)
	return uint64(count)
}

func isJSONObject(raw []byte) bool {
	return len(raw) > 0 && raw[0] == '{'
}

// lastMember returns the raw value of the last member named name in a
// sonic-accepted JSON object token, or nil when the token is not an object,
// lacks it, or has a name sonic rejects.
func lastMember(raw []byte, name string) []byte {
	if !isJSONObject(raw) {
		return nil
	}
	var found []byte
	if !forEachMember(raw, func(memberName, value []byte) {
		if string(memberName) == name {
			found = value
		}
	}) {
		return nil
	}
	return found
}

// parseUsage decodes a message.usage token leniently per field; a token that
// is not an object, or that has a name sonic rejects, yields all zeros.
func parseUsage(raw []byte) Usage {
	if !isJSONObject(raw) {
		return Usage{}
	}
	var input, output, cacheRead, cacheCreation, cacheBreakdown, serverToolUse []byte
	if !forEachMember(raw, func(name, value []byte) {
		switch string(name) {
		case "input_tokens":
			input = value
		case "output_tokens":
			output = value
		case "cache_read_input_tokens":
			cacheRead = value
		case "cache_creation_input_tokens":
			cacheCreation = value
		case "cache_creation":
			cacheBreakdown = value
		case "server_tool_use":
			serverToolUse = value
		}
	}) {
		return Usage{}
	}
	usage := Usage{
		InputTokens:      decodeCount(input),
		OutputTokens:     decodeCount(output),
		CacheReadTokens:  decodeCount(cacheRead),
		CacheWriteTokens: decodeCount(cacheCreation),
	}
	if isJSONObject(cacheBreakdown) {
		var fiveMinute, oneHour []byte
		if forEachMember(cacheBreakdown, func(name, value []byte) {
			switch string(name) {
			case "ephemeral_5m_input_tokens":
				fiveMinute = value
			case "ephemeral_1h_input_tokens":
				oneHour = value
			}
		}) {
			usage.CacheWrite5mTokens = decodeCount(fiveMinute)
			usage.CacheWrite1hTokens = decodeCount(oneHour)
		}
	}
	usage.WebSearchRequests = decodeCount(lastMember(serverToolUse, "web_search_requests"))
	return usage
}

// turnLineTokens holds the last raw token of each top-level key a turn reads.
type turnLineTokens struct {
	timestamp, message, typeName, createdAt, stepIndex, model       []byte
	inputTokens, cacheReadTokens, cacheCreationTokens, outputTokens []byte
}

// collectTurnLineTokens returns false when the line has a name sonic rejects.
func collectTurnLineTokens(line []byte) (turnLineTokens, bool) {
	var tokens turnLineTokens
	complete := forEachMember(line, func(name, value []byte) {
		switch string(name) {
		case "timestamp":
			tokens.timestamp = value
		case "message":
			tokens.message = value
		case "type":
			tokens.typeName = value
		case "created_at":
			tokens.createdAt = value
		case "step_index":
			tokens.stepIndex = value
		case "model":
			tokens.model = value
		case "input_tokens":
			tokens.inputTokens = value
		case "cache_read_tokens":
			tokens.cacheReadTokens = value
		case "cache_creation_tokens":
			tokens.cacheCreationTokens = value
		case "output_tokens":
			tokens.outputTokens = value
		}
	})
	return tokens, complete
}

func plannerTurn(tokens turnLineTokens) turnFields {
	var stepIndex stepIndexField
	if tokens.stepIndex != nil {
		_ = stepIndex.UnmarshalJSON(tokens.stepIndex)
	}
	messageID := ""
	if stepIndex.hasValue {
		messageID = "agy-step:" + stepIndex.text
	}
	return turnFields{
		messageID: messageID,
		timestamp: decodeJSONText(tokens.createdAt),
		model:     decodeJSONText(tokens.model),
		usage: Usage{
			InputTokens:      decodeCount(tokens.inputTokens),
			OutputTokens:     decodeCount(tokens.outputTokens),
			CacheReadTokens:  decodeCount(tokens.cacheReadTokens),
			CacheWriteTokens: decodeCount(tokens.cacheCreationTokens),
		},
		isAssistant:   true,
		isAntigravity: true,
	}
}

// claudeTurn reads the message object. Only an assistant turn's fields are
// decoded; every caller drops any other turn unread.
func claudeTurn(tokens turnLineTokens) turnFields {
	if !isJSONObject(tokens.message) {
		return turnFields{}
	}
	var role, messageID, model, usage []byte
	if !forEachMember(tokens.message, func(name, value []byte) {
		switch string(name) {
		case "role":
			role = value
		case "id":
			messageID = value
		case "model":
			model = value
		case "usage":
			usage = value
		}
	}) || !jsonTextEquals(role, "assistant") {
		return turnFields{}
	}
	return turnFields{
		messageID:   decodeJSONText(messageID),
		timestamp:   decodeJSONText(tokens.timestamp),
		model:       decodeJSONText(model),
		usage:       parseUsage(usage),
		isAssistant: true,
	}
}
