// SPEC.md "Antigravity model selection": a planner turn that names no model
// takes the latest selection earlier in the same transcript.

package main

import (
	"bytes"
	"encoding/json"
	"strings"
)

const (
	// Byte prefilter; free of characters a JSON writer may escape.
	settingsChangeMarker = "USER_SETTINGS_CHANGE"
	settingsChangeTag    = "<USER_SETTINGS_CHANGE>"
	modelSelectionNotice = "The user changed setting `Model Selection` from "
	asciiWhitespace      = " \t\n\r\v\f"
)

// turnReader reads the lines of one transcript file, in order.
type turnReader struct{ selectedModel string }

func (reader *turnReader) read(line []byte) (turnFields, bool) {
	if model := selectedModel(line); model != "" {
		reader.selectedModel = model
		return turnFields{}, false
	}
	turn, ok := readTurn(line)
	if ok && turn.isAntigravity && turn.model == "" {
		turn.model = reader.selectedModel
	}
	return turn, ok
}

// selectedModel is the model id a settings-change line selects:
// "Gemini 4 Neon (High)" is "gemini-4-neon-high". Other lines give "".
func selectedModel(line []byte) string {
	if !bytes.Contains(line, []byte(settingsChangeMarker)) {
		return ""
	}
	trimmed := bytes.TrimSpace(line)
	var entry map[string]json.RawMessage
	if !validTurnLine(trimmed) || json.Unmarshal(trimmed, &entry) != nil {
		return ""
	}
	var entryType, content string
	if json.Unmarshal(entry["type"], &entryType) != nil || entryType != "USER_INPUT" {
		return ""
	}
	if json.Unmarshal(entry["content"], &content) != nil || !strings.Contains(content, settingsChangeTag) {
		return ""
	}
	_, change, _ := strings.Cut(content, modelSelectionNotice)
	_, target, _ := strings.Cut(change, " to ")
	target, _, _ = strings.Cut(target, "\n")
	target, _, _ = strings.Cut(target, ". ")
	target = strings.TrimSuffix(strings.Trim(target, asciiWhitespace), ".")
	if target == "None" {
		return ""
	}
	words := strings.FieldsFunc(target, func(character rune) bool {
		return strings.ContainsRune(asciiWhitespace+"()", character)
	})
	return lowercaseASCII(strings.Join(words, "-"))
}
