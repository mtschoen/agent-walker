// Search subcommand: substring/regex match across transcript content.
// See ../SPEC.md "Subcommands" for the contract.
//
// Algorithm mirrors rust/src/search.rs:
//   - Parse flags: pattern (positional), --regex, --case-sensitive, --role,
//     --since/--until (time), --cwd/--any-cwd, --context, --limit,
//     --count-only, --include-tool-blocks, --format (pretty|jsonl),
//     --snippet-chars, --projects-root, --now.
//   - Resolve format-tagged Claude Code, Codex and Qwen transcript roots.
//   - Discover Claude/Qwen JSONL files by slug and Codex rollouts by date;
//     --cwd then keeps the files whose recorded directory matches (SPEC
//     "--cwd paths").
//   - Scan each line using the parser selected by the root format:
//     - Extract text from message.content (text blocks; tool_use/tool_result
//       blocks only when --include-tool-blocks).
//     - Extract Codex user_message and agent_message event payloads.
//     - Skip entries where content is ONLY tool_use/tool_result blocks
//       (unless --include-tool-blocks is set).
//     - Filter by role (--role user|assistant|both).
//     - Filter by time window (--since/--until).
//     - Find pattern matches in the extracted text.
//     - Build snippet around first match with configurable width.
//     - Collect context_before/context_after turns.
//   - Sort hits newest-first by timestamp, tiebreak (session_id, line_number).
//   - Count distinct (slug, session_id) pairs BEFORE truncation.
//   - Truncate to --limit.
//   - Output hits + summary as JSONL or pretty text.

package main

import (
	"bufio"
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"math"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"runtime/pprof"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/bytedance/sonic"
)

// searchExtractAll parses array/string content ONCE and returns the default
// text (text blocks only), the tool-inclusive text (computed only when
// includeToolBlocks is set), and whether the array is composed solely of
// tool_use/tool_result blocks. Replaces three separate full parses of the
// same content bytes (default text + with-tools text + only-tool-blocks
// check). Mirrors content.rs's extract_text/is_only_tool_blocks run over a
// single parsed Value.
func searchExtractAll(content json.RawMessage, includeToolBlocks bool) (textDefault, textWithTools string, isOnlyToolBlocks bool) {
	if firstNonSpaceByte(content) != '[' {
		// Bare string content (legacy user-prompt form): default == with-tools,
		// never only-tool-blocks.
		var s string
		if err := sonic.Unmarshal(content, &s); err == nil {
			return s, s, false
		}
		return "", "", false
	}
	type block struct {
		Type    string          `json:"type"`
		Text    string          `json:"text"`
		Content json.RawMessage `json:"content"`
		Input   json.RawMessage `json:"input"`
	}
	var blocks []block
	if err := sonic.Unmarshal(content, &blocks); err != nil {
		return "", "", false
	}
	if len(blocks) == 0 {
		return "", "", false
	}
	isOnlyToolBlocks = true
	var defParts, toolParts []string
	for _, b := range blocks {
		switch b.Type {
		case "text":
			isOnlyToolBlocks = false
			defParts = append(defParts, b.Text)
			if includeToolBlocks {
				toolParts = append(toolParts, b.Text)
			}
		case "tool_use":
			if includeToolBlocks && len(b.Input) > 0 {
				// SPEC "Tool blocks": compact JSON serialization preserving
				// source key order; json.Compact minifies without reordering.
				var compacted bytes.Buffer
				if err := json.Compact(&compacted, b.Input); err == nil {
					toolParts = append(toolParts, compacted.String())
				}
			}
		case "tool_result":
			if includeToolBlocks && len(b.Content) > 0 {
				if firstNonSpaceByte(b.Content) != '[' {
					var s string
					if err := sonic.Unmarshal(b.Content, &s); err == nil {
						toolParts = append(toolParts, s)
					}
				} else {
					var inner []contentBlock
					if err := sonic.Unmarshal(b.Content, &inner); err == nil {
						for _, ib := range inner {
							if ib.Type == "text" {
								toolParts = append(toolParts, ib.Text)
							}
						}
					}
				}
			}
		default:
			isOnlyToolBlocks = false
		}
	}
	textDefault = strings.Join(defParts, "\n")
	if includeToolBlocks {
		textWithTools = strings.Join(toolParts, "\n")
	}
	return textDefault, textWithTools, isOnlyToolBlocks
}

// searchExtractQueueOpText extracts text from a type:"queue-operation" entry.
// Queue-ops have no message object — the text lives in the entry's root-level
// `content` bare string. Returns ("", false) when missing or empty (e.g.
// remove/dequeue ops), so only content-bearing enqueue/popAll surface under
// --include-queue-ops. Mirrors content.rs::extract_queue_op_text.
func searchExtractQueueOpText(content json.RawMessage) (string, bool) {
	if len(content) == 0 {
		return "", false
	}
	var s string
	if err := sonic.Unmarshal(content, &s); err != nil {
		return "", false
	}
	if s == "" {
		return "", false
	}
	return s, true
}

type searchMsg struct {
	LineNumber       uint32
	Timestamp        float64
	HasTimestamp     bool
	TimestampStr     string
	Role             string
	TextDefault      string
	TextWithTools    string
	IsOnlyToolBlocks bool
}

type searchRootRecord struct {
	Type      string          `json:"type"`
	Message   json.RawMessage `json:"message"`
	Timestamp string          `json:"timestamp"`
	Content   json.RawMessage `json:"content"`
	Payload   json.RawMessage `json:"payload"`
	Event     json.RawMessage `json:"event"`
	Time      json.RawMessage `json:"time"`
}

const kimiMaxEpochMs = int64(253402300799999)

func kimiJSONNumberToEpochMs(raw json.RawMessage) (int64, bool) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || (trimmed[0] != '-' && (trimmed[0] < '0' || trimmed[0] > '9')) {
		return 0, false
	}
	if i, err := strconv.ParseInt(string(trimmed), 10, 64); err == nil {
		if i < 0 || i > kimiMaxEpochMs {
			return 0, false
		}
		return i, true
	}
	f, err := strconv.ParseFloat(string(trimmed), 64)
	if err != nil || math.IsNaN(f) || math.IsInf(f, 0) || f < 0 || f > float64(kimiMaxEpochMs) {
		return 0, false
	}
	return int64(math.Round(f)), true
}

func kimiFormatEpochMs(ms int64) string {
	return time.UnixMilli(ms).UTC().Format("2006-01-02T15:04:05.000Z")
}

func kimiParseStateTimestamp(raw json.RawMessage) string {
	if ms, ok := kimiJSONNumberToEpochMs(raw); ok {
		return kimiFormatEpochMs(ms)
	}
	var s string
	if err := json.Unmarshal(raw, &s); err != nil || s == "" {
		return ""
	}
	secs, ok := parseISO8601(s)
	if !ok || math.IsNaN(secs) || math.IsInf(secs, 0) || secs < 0 {
		return ""
	}
	ms := int64(math.Round(secs * 1000.0))
	if ms < 0 || ms > kimiMaxEpochMs {
		return ""
	}
	return kimiFormatEpochMs(ms)
}

func searchParseKimi(root searchRootRecord, lineNumber uint32) (searchMsg, bool) {
	var role, text string
	switch root.Type {
	case "context.append_message":
		var msg struct {
			Role    string          `json:"role"`
			Origin  json.RawMessage `json:"origin"`
			Content json.RawMessage `json:"content"`
		}
		if err := sonic.Unmarshal(root.Message, &msg); err != nil || msg.Role != "user" {
			return searchMsg{}, false
		}
		if len(msg.Origin) > 0 {
			var origin struct {
				Kind string `json:"kind"`
			}
			if err := sonic.Unmarshal(msg.Origin, &origin); err != nil || origin.Kind != "user" {
				return searchMsg{}, false
			}
		}
		var bare string
		if err := sonic.Unmarshal(msg.Content, &bare); err == nil {
			if bare == "" {
				return searchMsg{}, false
			}
			text = bare
		} else {
			var blocks []json.RawMessage
			if err := sonic.Unmarshal(msg.Content, &blocks); err != nil {
				return searchMsg{}, false
			}
			var parts []string
			for _, raw := range blocks {
				var block struct {
					Type string  `json:"type"`
					Text *string `json:"text"`
				}
				if sonic.Unmarshal(raw, &block) == nil && block.Type == "text" && block.Text != nil {
					parts = append(parts, *block.Text)
				}
			}
			text = strings.Join(parts, "\n")
			if text == "" {
				return searchMsg{}, false
			}
		}
		role = "user"
	case "context.append_loop_event":
		var ev struct {
			Type string `json:"type"`
			Part struct {
				Type string  `json:"type"`
				Text *string `json:"text"`
			} `json:"part"`
		}
		if err := sonic.Unmarshal(root.Event, &ev); err != nil || ev.Type != "content.part" || ev.Part.Type != "text" || ev.Part.Text == nil || *ev.Part.Text == "" {
			return searchMsg{}, false
		}
		role = "assistant"
		text = *ev.Part.Text
	default:
		return searchMsg{}, false
	}
	msg := searchMsg{
		LineNumber:    lineNumber,
		Role:          role,
		TextDefault:   text,
		TextWithTools: text,
	}
	if ms, ok := kimiJSONNumberToEpochMs(root.Time); ok {
		msg.Timestamp = float64(ms) / 1000.0
		msg.HasTimestamp = true
		msg.TimestampStr = kimiFormatEpochMs(ms)
	}
	return msg, true
}

func searchParseQwen(root searchRootRecord, lineNumber uint32) (searchMsg, bool) {
	var message struct {
		Role  string            `json:"role"`
		Parts []json.RawMessage `json:"parts"`
	}
	if err := sonic.Unmarshal(root.Message, &message); err != nil {
		return searchMsg{}, false
	}
	role := ""
	if root.Type == "user" && message.Role == "user" {
		role = "user"
	} else if root.Type == "assistant" && message.Role == "model" {
		role = "assistant"
	} else {
		return searchMsg{}, false
	}
	var texts []string
	for _, raw := range message.Parts {
		var part map[string]json.RawMessage
		if err := sonic.Unmarshal(raw, &part); err != nil {
			continue
		}
		var thought bool
		if sonic.Unmarshal(part["thought"], &thought) == nil && thought {
			continue
		}
		var text *string
		if sonic.Unmarshal(part["text"], &text) == nil && text != nil {
			texts = append(texts, *text)
		}
	}
	text := strings.Join(texts, "\n")
	if text == "" {
		return searchMsg{}, false
	}
	return searchCodexMessage(root, lineNumber, role, text), true
}

func searchParseCodexEvent(root searchRootRecord, lineNumber uint32) (searchMsg, bool) {
	if root.Type != "event_msg" || len(root.Payload) == 0 {
		return searchMsg{}, false
	}
	var payload struct {
		Type    string          `json:"type"`
		Message json.RawMessage `json:"message"`
	}
	if err := sonic.Unmarshal(root.Payload, &payload); err != nil {
		return searchMsg{}, false
	}
	role := ""
	switch payload.Type {
	case "user_message":
		role = "user"
	case "agent_message":
		role = "assistant"
	default:
		return searchMsg{}, false
	}
	var message string
	if err := sonic.Unmarshal(payload.Message, &message); err != nil {
		return searchMsg{}, false
	}
	return searchCodexMessage(root, lineNumber, role, message), true
}

func searchParseCodexResponseItem(root searchRootRecord, lineNumber uint32) (searchMsg, bool) {
	if root.Type != "response_item" || len(root.Payload) == 0 {
		return searchMsg{}, false
	}
	var payload struct {
		Type    string            `json:"type"`
		Role    string            `json:"role"`
		Content []json.RawMessage `json:"content"`
	}
	if err := sonic.Unmarshal(root.Payload, &payload); err != nil || payload.Type != "message" {
		return searchMsg{}, false
	}
	expectedBlockType := ""
	switch payload.Role {
	case "user":
		expectedBlockType = "input_text"
	case "assistant":
		expectedBlockType = "output_text"
	default:
		return searchMsg{}, false
	}
	var text strings.Builder
	acceptedBlock := false
	for _, content := range payload.Content {
		var block struct {
			Type string          `json:"type"`
			Text json.RawMessage `json:"text"`
		}
		if err := sonic.Unmarshal(content, &block); err != nil || block.Type != expectedBlockType {
			continue
		}
		var part *string
		if err := sonic.Unmarshal(block.Text, &part); err != nil || part == nil {
			continue
		}
		if acceptedBlock {
			text.WriteByte('\n')
		}
		text.WriteString(*part)
		acceptedBlock = true
	}
	if text.Len() == 0 {
		return searchMsg{}, false
	}
	return searchCodexMessage(root, lineNumber, payload.Role, text.String()), true
}

func searchCodexMessage(root searchRootRecord, lineNumber uint32, role, text string) searchMsg {
	var timestamp float64
	hasTimestamp := false
	if root.Timestamp != "" {
		if parsed, ok := parseISO8601(root.Timestamp); ok {
			timestamp = parsed
			hasTimestamp = true
		}
	}
	return searchMsg{
		LineNumber:       lineNumber,
		Timestamp:        timestamp,
		HasTimestamp:     hasTimestamp,
		TimestampStr:     root.Timestamp,
		Role:             role,
		TextDefault:      text,
		TextWithTools:    text,
		IsOnlyToolBlocks: false,
	}
}

func searchScanFile(path string, format transcriptFormat, includeQueueOps, includeToolBlocks bool) []searchMsg {
	file, err := openTranscript(path)
	if err != nil {
		return nil
	}
	defer func() { _ = file.Close() }()
	var out []searchMsg
	scanner := bufio.NewScanner(file)
	buf := make([]byte, 0, 64*1024)
	scanner.Buffer(buf, 4*1024*1024)
	idx := 0
	for scanner.Scan() {
		idx++
		// scanner.Bytes() aliases the scanner's buffer (no allocation); every
		// RawMessage we slice from it is consumed before the next Scan(), so the
		// aliasing is safe. Avoids the Text()+[]byte() double copy per line.
		line := bytes.TrimSpace(scanner.Bytes())
		if len(line) == 0 {
			continue
		}
		// One typed root parse instead of a map + per-field re-parses of
		// type/timestamp. Message/Content stay raw and are decoded lazily.
		var root searchRootRecord
		if err := sonic.Unmarshal(line, &root); err != nil {
			continue
		}
		if format == transcriptFormatKimiCode {
			if message, ok := searchParseKimi(root, uint32(idx)); ok {
				out = append(out, message)
			}
			continue
		}
		if format == transcriptFormatQwenCode {
			if message, ok := searchParseQwen(root, uint32(idx)); ok {
				out = append(out, message)
			}
			continue
		}
		if format == transcriptFormatCodex {
			var message searchMsg
			var ok bool
			switch root.Type {
			case "event_msg":
				message, ok = searchParseCodexEvent(root, uint32(idx))
			case "response_item":
				message, ok = searchParseCodexResponseItem(root, uint32(idx))
			}
			if ok {
				out = append(out, message)
			}
			continue
		}
		// Queue-operation entries have no message object: the text lives in a
		// root-level `content` string. Only indexed when --include-queue-ops is
		// set; content-bearing enqueue/popAll surface, empty remove/dequeue are
		// dropped by searchExtractQueueOpText. They count as role:user. Mirrors search.rs.
		if root.Type == "queue-operation" {
			if !includeQueueOps {
				continue
			}
			qtext, ok := searchExtractQueueOpText(root.Content)
			if !ok {
				continue
			}
			var qts float64
			qhasTs := false
			if root.Timestamp != "" {
				if t, ok := parseISO8601(root.Timestamp); ok {
					qts = t
					qhasTs = true
				}
			}
			out = append(out, searchMsg{
				LineNumber:       uint32(idx),
				Timestamp:        qts,
				HasTimestamp:     qhasTs,
				TimestampStr:     root.Timestamp,
				Role:             "user",
				TextDefault:      qtext,
				TextWithTools:    qtext,
				IsOnlyToolBlocks: false,
			})
			continue
		}
		if len(root.Message) == 0 {
			continue
		}
		var msg struct {
			Role    string          `json:"role"`
			Content json.RawMessage `json:"content"`
		}
		if err := sonic.Unmarshal(root.Message, &msg); err != nil || msg.Role == "" {
			continue
		}
		// Include ALL roles (user, assistant, etc.) — context needs all messages;
		// processFile filters by role as needed.
		if len(msg.Content) == 0 {
			continue
		}
		var ts float64
		hasTs := false
		if root.Timestamp != "" {
			if t, ok := parseISO8601(root.Timestamp); ok {
				ts = t
				hasTs = true
			}
		}
		textDefault, textWithTools, isOnly := searchExtractAll(msg.Content, includeToolBlocks)
		out = append(out, searchMsg{
			LineNumber:       uint32(idx),
			Timestamp:        ts,
			HasTimestamp:     hasTs,
			TimestampStr:     root.Timestamp,
			Role:             msg.Role,
			TextDefault:      textDefault,
			TextWithTools:    textWithTools,
			IsOnlyToolBlocks: isOnly,
		})
	}
	return out
}

// cwdLocation is a lexically normalized absolute directory in its own path
// syntax (Windows drive or UNC, or POSIX).
type cwdLocation struct {
	windows    bool
	root       string
	components []string
}

func (location cwdLocation) key() string {
	separator, flavor := "/", "p"
	if location.windows {
		separator, flavor = `\`, "w"
	}
	return flavor + "|" + location.root + separator + strings.Join(location.components, separator)
}

// foldCwdCodePoint is the fixed Windows case-folding rule set shared by every
// implementation (SPEC "--cwd paths"): ASCII, Latin-1, Latin Extended-A, basic
// Greek and Cyrillic simple lowercase pairs.
func foldCwdCodePoint(character rune) rune {
	switch {
	case character >= 0x41 && character <= 0x5A,
		character >= 0xC0 && character <= 0xDE && character != 0xD7:
		return character + 0x20
	case character >= 0x100 && character <= 0x12F,
		character >= 0x132 && character <= 0x137,
		character >= 0x14A && character <= 0x177:
		return character | 1
	case (character >= 0x139 && character <= 0x148 || character >= 0x179 && character <= 0x17E) && character%2 == 1:
		return character + 1
	case character == 0x178:
		return 0xFF
	case character >= 0x391 && character <= 0x3A9 && character != 0x3A2:
		return character + 0x20
	case character >= 0x400 && character <= 0x40F:
		return character + 0x50
	case character >= 0x410 && character <= 0x42F:
		return character + 0x20
	}
	return character
}

// foldCwdWindows folds code points and leaves invalid UTF-8 bytes as written.
func foldCwdWindows(text string) string {
	var folded strings.Builder
	for index := 0; index < len(text); {
		character, size := utf8.DecodeRuneInString(text[index:])
		if character == utf8.RuneError && size == 1 {
			folded.WriteByte(text[index])
		} else {
			folded.WriteRune(foldCwdCodePoint(character))
		}
		index += size
	}
	return folded.String()
}

func splitCwdComponents(text string, windows bool) []string {
	return strings.FieldsFunc(text, func(character rune) bool {
		return character == '/' || (windows && character == '\\')
	})
}

// makeCwdLocation drops `.` components and applies `..` without climbing
// above the root. Empty components never survive splitCwdComponents.
func makeCwdLocation(windows bool, root string, components []string) cwdLocation {
	kept := make([]string, 0, len(components))
	for _, component := range components {
		switch component {
		case ".":
		case "..":
			if len(kept) > 0 {
				kept = kept[:len(kept)-1]
			}
		default:
			if windows {
				component = foldCwdWindows(component)
			}
			kept = append(kept, component)
		}
	}
	if windows {
		root = foldCwdWindows(root)
	}
	return cwdLocation{windows: windows, root: root, components: kept}
}

func cwdUncLocation(text string) (cwdLocation, bool) {
	rest := text[2:]
	if strings.HasPrefix(rest, "/") || strings.HasPrefix(rest, `\`) {
		return cwdLocation{}, false
	}
	components := splitCwdComponents(rest, true)
	if len(components) < 2 {
		return cwdLocation{}, false
	}
	return makeCwdLocation(true, `\\`+components[0]+`\`+components[1], components[2:]), true
}

func isCwdDriveLetter(character byte) bool {
	return character >= 'a' && character <= 'z' || character >= 'A' && character <= 'Z'
}

// absoluteCwdLocations returns every reading of an absolute path, or nil for
// a relative one. The first reading is literal; later ones are aliases: the Git
// Bash drive spelling (/c/...) and the UNC reading of a leading double slash.
func absoluteCwdLocations(text string) ([]cwdLocation, error) {
	if len(text) >= 2 && isCwdDriveLetter(text[0]) && text[1] == ':' {
		if len(text) == 2 || (text[2] != '/' && text[2] != '\\') {
			return nil, fmt.Errorf("%q names a drive without a directory; give the full path", text)
		}
		return []cwdLocation{makeCwdLocation(true, text[:2], splitCwdComponents(text[3:], true))}, nil
	}
	var readings []cwdLocation
	if strings.HasPrefix(text, "/") {
		literal := makeCwdLocation(false, "", splitCwdComponents(text, false))
		readings = append(readings, literal)
		if len(literal.components) > 0 && len(literal.components[0]) == 1 && isCwdDriveLetter(literal.components[0][0]) {
			readings = append(readings, makeCwdLocation(true, literal.components[0]+":", literal.components[1:]))
		}
	}
	if strings.HasPrefix(text, "//") || strings.HasPrefix(text, `\\`) {
		if unc, ok := cwdUncLocation(text); ok {
			readings = append(readings, unc)
		}
	}
	if len(readings) > 0 {
		return readings, nil
	}
	if strings.HasPrefix(text, `\`) {
		return nil, fmt.Errorf("%q starts with a backslash but names no drive or UNC share", text)
	}
	return nil, nil
}

// cwdFilter is the set of directories a --cwd value names, as comparison keys.
type cwdFilter struct {
	spelling string
	keys     []string
}

// parseCwdFilter reads a --cwd value. Relative values resolve against
// invokingDirectory in that directory's own path syntax.
func parseCwdFilter(value, invokingDirectory string) (*cwdFilter, error) {
	if strings.TrimSpace(value) == "" {
		return nil, fmt.Errorf("value must not be empty")
	}
	if strings.ContainsRune(value, 0) {
		return nil, fmt.Errorf("value must not contain a NUL character")
	}
	readings, err := absoluteCwdLocations(value)
	if err != nil {
		return nil, err
	}
	filter := &cwdFilter{spelling: value}
	if readings != nil {
		for _, reading := range readings {
			filter.keys = append(filter.keys, reading.key())
		}
		return filter, nil
	}
	var bases []cwdLocation
	if invokingDirectory != "" {
		if bases, err = absoluteCwdLocations(invokingDirectory); err != nil {
			return nil, err
		}
	}
	if len(bases) == 0 {
		return nil, fmt.Errorf("%q is relative and the working directory is not an absolute path", value)
	}
	base := bases[0]
	joined := append(append([]string{}, base.components...), splitCwdComponents(value, base.windows)...)
	filter.keys = []string{makeCwdLocation(base.windows, base.root, joined).key()}
	return filter, nil
}

// matches reports whether a recorded directory, read literally, is one of the
// filter's directories. A recorded path that is not absolute never matches.
func (filter *cwdFilter) matches(recorded string) bool {
	if strings.TrimSpace(recorded) == "" {
		return false
	}
	readings, err := absoluteCwdLocations(recorded)
	if err != nil || len(readings) == 0 {
		return false
	}
	key := readings[0].key()
	for _, candidate := range filter.keys {
		if candidate == key {
			return true
		}
	}
	return false
}

// searchTranscriptRecordsDirectory reports whether any record of a Claude or
// Qwen transcript carries a top-level `cwd` naming the filter's directory. It
// reads the whole file through the archive-aware reader, independent of the
// literal-text prefilter.
func searchTranscriptRecordsDirectory(path string, filter *cwdFilter) bool {
	data, err := readTranscript(path)
	if err != nil {
		return false
	}
	marker := []byte(`"cwd"`)
	for _, line := range bytes.Split(data, []byte{'\n'}) {
		if !bytes.Contains(line, marker) {
			continue
		}
		var record struct {
			Cwd *string `json:"cwd"`
		}
		if sonic.Unmarshal(line, &record) == nil && record.Cwd != nil && filter.matches(*record.Cwd) {
			return true
		}
	}
	return false
}

// searchSelectByRecordedDirectory keeps Codex files (already matched on their
// session metadata) and the Claude and Qwen files whose records name the
// filter's directory, preserving discovery order.
func searchSelectByRecordedDirectory(files []searchFileInfo, filter *cwdFilter) []searchFileInfo {
	keep := make([]bool, len(files))
	indexes := make(chan int, len(files))
	var group sync.WaitGroup
	for worker := 0; worker < effectiveWorkerCount(runtime.NumCPU()); worker++ {
		group.Add(1)
		go func() {
			defer group.Done()
			for index := range indexes {
				keep[index] = files[index].Format == transcriptFormatCodex || files[index].Format == transcriptFormatKimiCode || searchTranscriptRecordsDirectory(files[index].Path, filter)
			}
		}()
	}
	for index := range files {
		indexes <- index
	}
	close(indexes)
	group.Wait()
	selected := make([]searchFileInfo, 0, len(files))
	for index, file := range files {
		if keep[index] {
			selected = append(selected, file)
		}
	}
	return selected
}

func searchAnyRootReadable(roots []transcriptRoot) bool {
	for _, root := range roots {
		if _, err := os.ReadDir(root.Path); err == nil {
			return true
		}
	}
	return false
}

type searchFileInfo struct {
	Path             string
	Slug             string
	SessionID        string
	HostRoot         string
	Format           transcriptFormat
	SessionTitle     string
	SessionCreatedAt string
	SessionUpdatedAt string
}

// searchDiscoverSubagentFiles lists <slug>/<session>/subagents/agent-*.jsonl[.zst],
// per SPEC "Discovery" under search. session_id is the enclosing session dir
// name (the parent session), so subagent hits group with the parent in
// sessions_matched. It also reports how many entries had an unrecognized suffix.
func searchDiscoverSubagentFiles(root transcriptRoot, slug, sid string, since *float64, earliestTime time.Time, claimed map[string]struct{}) ([]searchFileInfo, int) {
	var out []searchFileInfo
	skippedSuffixes := 0
	subDir := filepath.Join(root.Path, slug, sid, "subagents")
	subEntries, err := os.ReadDir(subDir)
	if err != nil {
		return nil, 0
	}
	for _, sEnt := range subEntries {
		if sEnt.IsDir() {
			continue
		}
		agentID, ok := subagentAgentID(sEnt.Name())
		if !ok {
			skippedSuffixes++
			continue
		}
		if since != nil {
			info, err := sEnt.Info()
			if err == nil && info.ModTime().Before(earliestTime) {
				continue
			}
		}
		key := slug + "\x00" + sid + "\x00" + agentID
		if _, exists := claimed[key]; exists {
			continue
		}
		claimed[key] = struct{}{}
		out = append(out, searchFileInfo{
			Path:      filepath.Join(subDir, sEnt.Name()),
			Slug:      slug,
			SessionID: sid,
			HostRoot:  root.Path,
			Format:    transcriptFormatClaudeCode,
		})
	}
	return out, skippedSuffixes
}

func searchDiscoverFiles(roots []transcriptRoot, since *float64, cwdFilter *cwdFilter) []searchFileInfo {
	var out []searchFileInfo
	claimed := make(map[string]struct{})
	earliestTime := time.Time{}
	if since != nil {
		earliestTime = time.Unix(0, int64(*since*1e9))
	}
	for _, root := range roots {
		if root.Format == transcriptFormatKimiCode {
			out = append(out, searchDiscoverKimiFiles(root, since, earliestTime, cwdFilter, claimed)...)
			continue
		}
		if root.Format == transcriptFormatQwenCode {
			out = append(out, searchDiscoverQwenFiles(root, since, earliestTime)...)
			continue
		}
		if root.Format == transcriptFormatCodex {
			out = append(out, searchDiscoverCodexFiles(root, since, earliestTime, cwdFilter)...)
			continue
		}
		skippedSuffixes := 0
		entries, err := os.ReadDir(root.Path)
		if err != nil {
			continue
		}
		for _, slugEnt := range entries {
			if !slugEnt.IsDir() {
				continue
			}
			slug := slugEnt.Name()
			slugPath := filepath.Join(root.Path, slug)
			dirEntries, err := os.ReadDir(slugPath)
			if err != nil {
				continue
			}
			for _, fEnt := range dirEntries {
				if fEnt.IsDir() {
					found, skipped := searchDiscoverSubagentFiles(root, slug, fEnt.Name(), since, earliestTime, claimed)
					out = append(out, found...)
					skippedSuffixes += skipped
					continue
				}
				sessionID, ok := parentSessionID(fEnt.Name())
				if !ok {
					skippedSuffixes++
					continue
				}
				if since != nil {
					info, err := fEnt.Info()
					if err == nil && info.ModTime().Before(earliestTime) {
						continue
					}
				}
				key := slug + "\x00" + sessionID + "\x00"
				if _, exists := claimed[key]; exists {
					continue
				}
				claimed[key] = struct{}{}
				df := searchFileInfo{
					Path:      filepath.Join(slugPath, fEnt.Name()),
					Slug:      slug,
					SessionID: sessionID,
					HostRoot:  root.Path,
					Format:    transcriptFormatClaudeCode,
				}
				out = append(out, df)
			}
		}
		if root.FromArchive && skippedSuffixes > 0 {
			fmt.Fprintf(os.Stderr,
				"walker: %s: skipped %d files with an unrecognized suffix\n",
				root.Path, skippedSuffixes)
		}
	}
	return out
}

func searchDiscoverQwenFiles(root transcriptRoot, since *float64, earliestTime time.Time) []searchFileInfo {
	var out []searchFileInfo
	for _, project := range searchReadDirectoryEntries(root.Path) {
		if !project.IsDir() {
			continue
		}
		chats := filepath.Join(root.Path, project.Name(), "chats")
		for _, chat := range searchReadDirectoryEntries(chats) {
			if !chat.Type().IsRegular() || !strings.HasSuffix(chat.Name(), ".jsonl") {
				continue
			}
			if since != nil {
				if info, err := chat.Info(); err == nil && info.ModTime().Before(earliestTime) {
					continue
				}
			}
			out = append(out, searchFileInfo{Path: filepath.Join(chats, chat.Name()), Slug: project.Name(), SessionID: strings.TrimSuffix(chat.Name(), ".jsonl"), HostRoot: root.Path, Format: transcriptFormatQwenCode})
		}
	}
	return out
}

type kimiState struct {
	ID        string
	Cwd       string
	Title     string
	CreatedAt string
	UpdatedAt string
}

func readKimiState(sessionDir string) kimiState {
	data, err := os.ReadFile(filepath.Join(sessionDir, "state.json"))
	if err != nil {
		return kimiState{}
	}
	var raw struct {
		ID        string          `json:"id"`
		Cwd       string          `json:"cwd"`
		WorkDir   string          `json:"workDir"`
		Title     string          `json:"title"`
		CreatedAt json.RawMessage `json:"createdAt"`
		UpdatedAt json.RawMessage `json:"updatedAt"`
	}
	if err := json.Unmarshal(data, &raw); err != nil {
		return kimiState{}
	}
	cwd := raw.Cwd
	if cwd == "" {
		cwd = raw.WorkDir
	}
	return kimiState{
		ID:        raw.ID,
		Cwd:       cwd,
		Title:     raw.Title,
		CreatedAt: kimiParseStateTimestamp(raw.CreatedAt),
		UpdatedAt: kimiParseStateTimestamp(raw.UpdatedAt),
	}
}

type kimiDiscoveryCtx struct {
	hostRoot     string
	since        *float64
	earliestTime time.Time
	cwdFilter    *cwdFilter
	claimed      map[string]struct{}
	out          *[]searchFileInfo
}

func collectKimiSessionWires(sessionDir, sessionID, cwd string, state kimiState, ctx *kimiDiscoveryCtx) {
	if ctx.cwdFilter != nil && !ctx.cwdFilter.matches(cwd) {
		return
	}
	agentsDir := filepath.Join(sessionDir, "agents")
	entries, err := os.ReadDir(agentsDir)
	if err != nil {
		return
	}
	for _, agent := range entries {
		if !agent.Type().IsDir() {
			continue
		}
		wirePath := filepath.Join(agentsDir, agent.Name(), "wire.jsonl")
		canonical, err := filepath.EvalSymlinks(wirePath)
		if err != nil {
			canonical = filepath.Clean(wirePath)
		}
		info, err := os.Lstat(wirePath)
		if err != nil || !info.Mode().IsRegular() {
			continue
		}
		if ctx.since != nil && info.ModTime().Before(ctx.earliestTime) {
			continue
		}
		key := "kimi:" + canonical
		if _, exists := ctx.claimed[key]; exists {
			continue
		}
		ctx.claimed[key] = struct{}{}
		*ctx.out = append(*ctx.out, searchFileInfo{
			Path:             wirePath,
			Slug:             cwd,
			SessionID:        sessionID,
			HostRoot:         ctx.hostRoot,
			Format:           transcriptFormatKimiCode,
			SessionTitle:     state.Title,
			SessionCreatedAt: state.CreatedAt,
			SessionUpdatedAt: state.UpdatedAt,
		})
	}
}

func searchDiscoverKimiFiles(root transcriptRoot, since *float64, earliestTime time.Time, cwdFilter *cwdFilter, claimed map[string]struct{}) []searchFileInfo {
	var out []searchFileInfo
	ctx := &kimiDiscoveryCtx{
		hostRoot:     root.Path,
		since:        since,
		earliestTime: earliestTime,
		cwdFilter:    cwdFilter,
		claimed:      claimed,
		out:          &out,
	}
	if indexData, err := os.ReadFile(filepath.Join(root.Path, "session_index.jsonl")); err == nil {
		for _, line := range bytes.Split(indexData, []byte{'\n'}) {
			trimmed := bytes.TrimSpace(line)
			if len(trimmed) == 0 {
				continue
			}
			var row struct {
				SessionID  string `json:"sessionId"`
				SessionDir string `json:"sessionDir"`
				WorkDir    string `json:"workDir"`
			}
			if err := json.Unmarshal(trimmed, &row); err != nil || row.SessionID == "" || row.SessionDir == "" {
				continue
			}
			info, err := os.Stat(row.SessionDir)
			if err != nil || !info.IsDir() {
				continue
			}
			state := readKimiState(row.SessionDir)
			cwd := state.Cwd
			if cwd == "" {
				cwd = row.WorkDir
			}
			collectKimiSessionWires(row.SessionDir, row.SessionID, cwd, state, ctx)
		}
	}
	sessionsRoot := filepath.Join(root.Path, "sessions")
	wdEntries, err := os.ReadDir(sessionsRoot)
	if err != nil {
		return out
	}
	for _, wd := range wdEntries {
		if !wd.Type().IsDir() {
			continue
		}
		wdPath := filepath.Join(sessionsRoot, wd.Name())
		sEntries, err := os.ReadDir(wdPath)
		if err != nil {
			continue
		}
		for _, entry := range sEntries {
			if !entry.Type().IsDir() {
				continue
			}
			suffix, ok := strings.CutPrefix(entry.Name(), "session_")
			if !ok || suffix == "" {
				continue
			}
			sessionDir := filepath.Join(wdPath, entry.Name())
			state := readKimiState(sessionDir)
			sessionID := state.ID
			if sessionID == "" {
				sessionID = suffix
			}
			collectKimiSessionWires(sessionDir, sessionID, state.Cwd, state, ctx)
		}
	}
	return out
}

func searchDiscoverCodexFiles(root transcriptRoot, since *float64, earliestTime time.Time, cwdFilter *cwdFilter) []searchFileInfo {
	var out []searchFileInfo
	years := searchReadDirectoryEntries(root.Path)
	for _, year := range years {
		if !year.IsDir() || !searchIsNumericComponent(year.Name(), 4) {
			continue
		}
		months := searchReadDirectoryEntries(filepath.Join(root.Path, year.Name()))
		for _, month := range months {
			if !month.IsDir() || !searchIsNumericComponent(month.Name(), 2) {
				continue
			}
			monthPath := filepath.Join(root.Path, year.Name(), month.Name())
			days := searchReadDirectoryEntries(monthPath)
			for _, day := range days {
				if !day.IsDir() || !searchIsNumericComponent(day.Name(), 2) {
					continue
				}
				dayPath := filepath.Join(monthPath, day.Name())
				rollouts := searchReadDirectoryEntries(dayPath)
				for _, rollout := range rollouts {
					name := rollout.Name()
					if rollout.IsDir() || !strings.HasPrefix(name, "rollout-") || !strings.HasSuffix(name, ".jsonl") {
						continue
					}
					if since != nil {
						info, err := rollout.Info()
						if err == nil && info.ModTime().Before(earliestTime) {
							continue
						}
					}
					path := filepath.Join(dayPath, name)
					body := searchReadFirstLine(path)
					if len(body) == 0 {
						continue
					}
					var metadata struct {
						Type    string `json:"type"`
						Payload struct {
							SessionID string `json:"session_id"`
							ID        string `json:"id"`
							Cwd       string `json:"cwd"`
						} `json:"payload"`
					}
					if err := sonic.Unmarshal(body, &metadata); err != nil || metadata.Type != "session_meta" || metadata.Payload.Cwd == "" {
						continue
					}
					if cwdFilter != nil && !cwdFilter.matches(metadata.Payload.Cwd) {
						continue
					}
					sessionID := metadata.Payload.SessionID
					if sessionID == "" {
						sessionID = metadata.Payload.ID
					}
					if sessionID == "" {
						continue
					}
					out = append(out, searchFileInfo{
						Path:      path,
						Slug:      metadata.Payload.Cwd,
						SessionID: sessionID,
						HostRoot:  root.Path,
						Format:    transcriptFormatCodex,
					})
				}
			}
		}
	}
	return out
}

func searchIsNumericComponent(name string, expectedLength int) bool {
	if len(name) != expectedLength {
		return false
	}
	for _, character := range name {
		if character < '0' || character > '9' {
			return false
		}
	}
	return true
}

func searchReadFirstLine(path string) []byte {
	file, err := os.Open(path)
	if err != nil {
		return nil
	}
	defer func() { _ = file.Close() }()
	return searchReadFirstLineFrom(file)
}

func searchReadFirstLineFrom(reader io.Reader) []byte {
	line, _ := bufio.NewReader(reader).ReadBytes('\n')
	return line
}

func searchReadDirectoryEntries(path string) []os.DirEntry {
	entries, err := os.ReadDir(path)
	if err != nil {
		return nil
	}
	return entries
}

func searchNudgeWS(text string, cut int, direction int, maxNudge int) int {
	if cut <= 0 || cut >= len(text) {
		return cut
	}
	if direction < 0 {
		lo := cut - maxNudge
		if lo < 0 {
			lo = 0
		}
		for i := cut; i > lo; i-- {
			if i > 0 && (text[i-1] == ' ' || text[i-1] == '\t' || text[i-1] == '\n' || text[i-1] == '\r') {
				return i
			}
		}
	} else {
		hi := cut + maxNudge
		if hi > len(text) {
			hi = len(text)
		}
		for i := cut; i < hi; i++ {
			if text[i] == ' ' || text[i] == '\t' || text[i] == '\n' || text[i] == '\r' {
				return i
			}
		}
	}
	return cut
}

// searchNudgeCharBoundary nudges idx forward to the next UTF-8 character
// boundary (mirrors Rust's str::is_char_boundary walk). A continuation byte
// has top bits 10 (0x80..0xBF); len(text) is always a boundary. Prevents a
// snippet cut from splitting a multibyte codepoint. See SPEC.md "Snippet
// boundaries".
func searchNudgeCharBoundary(text string, idx int) int {
	for idx < len(text) && text[idx]&0xC0 == 0x80 {
		idx++
	}
	return idx
}

func searchMakeSnippet(text string, firstMatch [2]uint32, snippetChars uint32) string {
	halfInt := int(snippetChars / 2)
	mstart := int(firstMatch[0])
	mend := int(firstMatch[1])
	lo := mstart - halfInt
	if lo < 0 {
		lo = 0
	}
	hi := mend + halfInt
	if hi > len(text) {
		hi = len(text)
	}
	lo = searchNudgeCharBoundary(text, lo)
	hi = searchNudgeCharBoundary(text, hi)
	if lo > 0 {
		lo = searchNudgeWS(text, lo, -1, 20)
	}
	if hi < len(text) {
		hi = searchNudgeWS(text, hi, 1, 20)
	}
	lo = searchNudgeCharBoundary(text, lo)
	hi = searchNudgeCharBoundary(text, hi)
	return text[lo:hi]
}

type searchCtx struct {
	Role      string `json:"role"`
	Text      string `json:"text"`
	Timestamp string `json:"timestamp"`
}

func searchBuildCtx(msgs []searchMsg, hitIdx int, ctxN uint32) ([]searchCtx, []searchCtx) {
	if ctxN == 0 {
		return nil, nil
	}
	n := int(ctxN)
	var before, after []searchCtx
	start := hitIdx - n
	if start < 0 {
		start = 0
	}
	for i := start; i < hitIdx; i++ {
		before = append(before, searchCtx{msgs[i].Role, msgs[i].TextDefault, msgs[i].TimestampStr})
	}
	end := hitIdx + 1 + n
	if end > len(msgs) {
		end = len(msgs)
	}
	for i := hitIdx + 1; i < end; i++ {
		after = append(after, searchCtx{msgs[i].Role, msgs[i].TextDefault, msgs[i].TimestampStr})
	}
	return before, after
}

type searchHit struct {
	Timestamp        float64     `json:"-"`
	TimestampStr     string      `json:"timestamp"`
	SessionID        string      `json:"session_id"`
	CwdSlug          string      `json:"cwd_slug"`
	HostRoot         string      `json:"host_root"`
	FilePath         string      `json:"file_path"`
	LineNumber       uint32      `json:"line_number"`
	Role             string      `json:"role"`
	Snippet          string      `json:"snippet"`
	MatchOffsets     [][2]uint32 `json:"match_offsets"`
	ContextBefore    []searchCtx `json:"context_before"`
	ContextAfter     []searchCtx `json:"context_after"`
	SessionTitle     string      `json:"session_title,omitempty"`
	SessionCreatedAt string      `json:"session_created_at,omitempty"`
	SessionUpdatedAt string      `json:"session_updated_at,omitempty"`
}

type searchArgs struct {
	Pattern              string
	Regex                bool
	CaseSensitive        bool
	Role                 string
	Since                *float64
	Until                *float64
	Cwd                  *cwdFilter
	AnyCwd               bool
	Context              uint32
	Limit                uint32
	CountOnly            bool
	IncludeToolBlocks    bool
	IncludeQueueOps      bool
	Format               string
	SnippetChars         uint32
	TranscriptFormat     *transcriptFormat
	ProjectsRoot         string
	ProjectsRootExplicit bool
	ExtraProjectsRoots   []string
	ArchiveRoots         []string
	ReadConfig           bool
	Now                  float64
}

func parseSearchArgs(raw []string) (searchArgs, error) {
	var args searchArgs
	args.Role = "both"
	args.Context = 1
	args.Limit = 50
	args.Format = "pretty"
	args.SnippetChars = 240
	args.ProjectsRoot = defaultProjectsRoot()
	args.ReadConfig = true
	args.Now = float64(time.Now().UnixNano()) / 1e9

	var sinceRaw, untilRaw, cwdRaw *string

	for i := 0; i < len(raw); i++ {
		switch raw[i] {
		case "--regex":
			args.Regex = true
		case "--case-sensitive":
			args.CaseSensitive = true
		case "--role":
			if i+1 >= len(raw) {
				return args, fmt.Errorf("--role needs a value")
			}
			i++
			args.Role = raw[i]
			if args.Role != "user" && args.Role != "assistant" && args.Role != "both" {
				return args, fmt.Errorf("--role: invalid value %s; expected user|assistant|both", args.Role)
			}
		case "--since":
			if i+1 >= len(raw) {
				return args, fmt.Errorf("--since needs a value")
			}
			i++
			sinceRaw = &raw[i]
		case "--until":
			if i+1 >= len(raw) {
				return args, fmt.Errorf("--until needs a value")
			}
			i++
			untilRaw = &raw[i]
		case "--cwd":
			if i+1 >= len(raw) {
				return args, fmt.Errorf("--cwd needs a value")
			}
			i++
			cwdRaw = &raw[i]
		case "--any-cwd":
			args.AnyCwd = true
		case "--context":
			if i+1 >= len(raw) {
				return args, fmt.Errorf("--context needs a value")
			}
			i++
			v, err := strconv.ParseUint(raw[i], 10, 32)
			if err != nil {
				return args, fmt.Errorf("--context: %v", err)
			}
			args.Context = uint32(v)
		case "--limit":
			if i+1 >= len(raw) {
				return args, fmt.Errorf("--limit needs a value")
			}
			i++
			v, err := strconv.ParseUint(raw[i], 10, 32)
			if err != nil {
				return args, fmt.Errorf("--limit: %v", err)
			}
			args.Limit = uint32(v)
		case "--count-only":
			args.CountOnly = true
		case "--include-tool-blocks":
			args.IncludeToolBlocks = true
		case "--include-queue-ops":
			args.IncludeQueueOps = true
		case "--format":
			if i+1 >= len(raw) {
				return args, fmt.Errorf("--format needs a value")
			}
			i++
			args.Format = raw[i]
			if args.Format != "pretty" && args.Format != "jsonl" {
				return args, fmt.Errorf("--format: invalid value %s; expected pretty|jsonl", args.Format)
			}
		case "--snippet-chars":
			if i+1 >= len(raw) {
				return args, fmt.Errorf("--snippet-chars needs a value")
			}
			i++
			v, err := strconv.ParseUint(raw[i], 10, 32)
			if err != nil {
				return args, fmt.Errorf("--snippet-chars: %v", err)
			}
			args.SnippetChars = uint32(v)
		case "--transcript-format":
			if i+1 >= len(raw) {
				return args, fmt.Errorf("--transcript-format needs a value")
			}
			i++
			format := transcriptFormat(raw[i])
			if format != transcriptFormatClaudeCode && format != transcriptFormatCodex && format != transcriptFormatQwenCode && format != transcriptFormatKimiCode {
				return args, fmt.Errorf("--transcript-format: invalid value %s; expected claude-code|codex|qwen-code|kimi-code", raw[i])
			}
			args.TranscriptFormat = &format
		case "--projects-root":
			if i+1 >= len(raw) {
				return args, fmt.Errorf("--projects-root needs a value")
			}
			i++
			args.ProjectsRoot = raw[i]
			args.ProjectsRootExplicit = true
		case "--extra-projects-root":
			if i+1 >= len(raw) {
				return args, fmt.Errorf("--extra-projects-root needs a value")
			}
			i++
			args.ExtraProjectsRoots = append(args.ExtraProjectsRoots, raw[i])
		case "--archive-root":
			if i+1 >= len(raw) {
				return args, fmt.Errorf("--archive-root needs a value")
			}
			i++
			args.ArchiveRoots = append(args.ArchiveRoots, raw[i])
		case "--no-config":
			args.ReadConfig = false
		case "--now":
			if i+1 >= len(raw) {
				return args, fmt.Errorf("--now needs a value")
			}
			i++
			v, err := strconv.ParseFloat(raw[i], 64)
			if err != nil {
				return args, fmt.Errorf("--now: %v", err)
			}
			args.Now = v
		default:
			if strings.HasPrefix(raw[i], "--") {
				return args, fmt.Errorf("unknown flag: %s", raw[i])
			}
			if args.Pattern != "" {
				return args, fmt.Errorf("unexpected positional argument: %s", raw[i])
			}
			args.Pattern = raw[i]
		}
	}

	if args.Pattern == "" {
		return args, fmt.Errorf("pattern must be non-empty")
	}
	if cwdRaw != nil && args.AnyCwd {
		return args, fmt.Errorf("--cwd and --any-cwd are mutually exclusive")
	}
	if cwdRaw != nil {
		invoking, _ := os.Getwd()
		filter, err := parseCwdFilter(*cwdRaw, invoking)
		if err != nil {
			return args, fmt.Errorf("--cwd: %v", err)
		}
		args.Cwd = filter
	}
	if args.ProjectsRoot == "" {
		args.ProjectsRoot = defaultProjectsRoot()
	}

	if sinceRaw != nil {
		v, err := parseSearchTimeArg(*sinceRaw, args.Now)
		if err != nil {
			return args, fmt.Errorf("bad time: --since=%s (%v)", *sinceRaw, err)
		}
		args.Since = &v
	}
	if untilRaw != nil {
		v, err := parseSearchTimeArg(*untilRaw, args.Now)
		if err != nil {
			return args, fmt.Errorf("bad time: --until=%s (%v)", *untilRaw, err)
		}
		args.Until = &v
	}

	return args, nil
}

func parseSearchTimeArg(s string, now float64) (float64, error) {
	trimmed := strings.TrimSpace(s)
	if trimmed == "" {
		return 0, fmt.Errorf("empty value")
	}
	if len(trimmed) > 0 {
		last := trimmed[len(trimmed)-1]
		if last == 'd' || last == 'h' || last == 'm' || last == 's' {
			head := trimmed[:len(trimmed)-1]
			if head != "" && isSearchNumeric(head) {
				n, err := strconv.ParseFloat(head, 64)
				if err != nil {
					return 0, err
				}
				mult := map[byte]float64{'d': 86400, 'h': 3600, 'm': 60, 's': 1}[last]
				return now - n*mult, nil
			}
		}
	}
	ts, ok := parseISO8601(trimmed)
	if !ok {
		return 0, fmt.Errorf("not RFC3339 or relative: %s", trimmed)
	}
	return ts, nil
}

func isSearchNumeric(s string) bool {
	for _, c := range s {
		if c != '.' && (c < '0' || c > '9') {
			return false
		}
	}
	return true
}

// searchMatcher wraps the compiled regex with an optional fast pre-filter for
// plain ASCII literal patterns. Go's regexp runs its backtracking engine (with
// per-rune unicode.SimpleFold for the default case-insensitive search) at every
// position of every message's text - the dominant cost when scanning a fleet
// for a rare token. For a literal pattern the pre-filter answers "could this
// text contain a match?" with a cheap byte scan and skips the regex on the
// common no-match case.
type searchMatcher struct {
	re           *regexp.Regexp
	literalLower []byte // non-nil => ASCII-literal fast path enabled
}

func newSearchMatcher(re *regexp.Regexp, args searchArgs) searchMatcher {
	m := searchMatcher{re: re}
	// Fast path only for a literal (non --regex), non-empty, pure-ASCII pattern.
	if !args.Regex && args.Pattern != "" && isASCIIString(args.Pattern) {
		m.literalLower = asciiLowerBytes(args.Pattern)
	}
	return m
}

// findAll returns every match [start,end) pair in text. When the ASCII-literal
// fast path is active it pre-screens text: pure-ASCII text with no
// case-folded occurrence cannot match (over ASCII text the default (?i)
// behavior reduces to ASCII case-folding), so the regex is skipped. Any text
// containing a non-ASCII byte falls back to the regex, so full Unicode
// case-folding semantics are preserved exactly.
func (m searchMatcher) findAll(text string) [][]int {
	if m.literalLower != nil {
		asciiOnly, found := asciiScanFold(text, m.literalLower)
		if asciiOnly && !found {
			return nil
		}
	}
	return m.re.FindAllStringIndex(text, -1)
}

func isASCIIString(s string) bool {
	for i := 0; i < len(s); i++ {
		if s[i] >= 0x80 {
			return false
		}
	}
	return true
}

func asciiLowerBytes(s string) []byte {
	b := make([]byte, len(s))
	for i := 0; i < len(s); i++ {
		c := s[i]
		if c >= 'A' && c <= 'Z' {
			c += 'a' - 'A'
		}
		b[i] = c
	}
	return b
}

// asciiScanFold scans text once. It returns asciiOnly=false (and found=false)
// the moment it sees a non-ASCII byte, signaling the caller to run the regex.
// For pure-ASCII text it reports whether lowerPat (already ASCII-lowercased)
// occurs under ASCII case-folding.
func asciiScanFold(text string, lowerPat []byte) (asciiOnly, found bool) {
	n, m := len(text), len(lowerPat)
	for i := 0; i < n; i++ {
		if text[i] >= 0x80 {
			return false, false
		}
	}
	// m >= 1 always: parseSearchArgs rejects empty patterns, and the fold
	// scan is only built for a non-empty literal.
	if m > n {
		return true, false
	}
	p0 := lowerPat[0]
	for i := 0; i+m <= n; i++ {
		c := text[i]
		if c >= 'A' && c <= 'Z' {
			c += 'a' - 'A'
		}
		if c != p0 {
			continue
		}
		k := 1
		for ; k < m; k++ {
			d := text[i+k]
			if d >= 'A' && d <= 'Z' {
				d += 'a' - 'A'
			}
			if d != lowerPat[k] {
				break
			}
		}
		if k == m {
			return true, true
		}
	}
	return true, false
}

func searchProcessFile(f searchFileInfo, args searchArgs, matcher searchMatcher) []searchHit {
	msgs := searchScanFile(f.Path, f.Format, args.IncludeQueueOps, args.IncludeToolBlocks)
	var hits []searchHit

	for idx, m := range msgs {
		if !searchRoleMatches(args.Role, m.Role) {
			continue
		}
		if !args.IncludeToolBlocks && m.IsOnlyToolBlocks {
			continue
		}
		if (args.Since != nil || args.Until != nil) && !m.HasTimestamp {
			continue
		}
		if args.Since != nil && m.Timestamp < *args.Since {
			continue
		}
		if args.Until != nil && m.Timestamp > *args.Until {
			continue
		}

		text := m.TextDefault
		if args.IncludeToolBlocks {
			text = m.TextWithTools
		}
		if text == "" {
			continue
		}

		matches := matcher.findAll(text)
		if len(matches) == 0 {
			continue
		}

		firstMatch := matches[0]
		snippet := searchMakeSnippet(text, [2]uint32{uint32(firstMatch[0]), uint32(firstMatch[1])}, args.SnippetChars)

		snippetMatches := matcher.re.FindAllStringIndex(snippet, -1)
		var offsets [][2]uint32
		for _, m2 := range snippetMatches {
			offsets = append(offsets, [2]uint32{uint32(m2[0]), uint32(m2[1])})
		}

		ctxBefore, ctxAfter := searchBuildCtx(msgs, idx, args.Context)
		if ctxBefore == nil {
			ctxBefore = []searchCtx{}
		}
		if ctxAfter == nil {
			ctxAfter = []searchCtx{}
		}

		h := searchHit{
			Timestamp:        m.Timestamp,
			TimestampStr:     m.TimestampStr,
			SessionID:        f.SessionID,
			CwdSlug:          f.Slug,
			HostRoot:         f.HostRoot,
			FilePath:         f.Path,
			LineNumber:       m.LineNumber,
			Role:             m.Role,
			Snippet:          snippet,
			MatchOffsets:     offsets,
			ContextBefore:    ctxBefore,
			ContextAfter:     ctxAfter,
			SessionTitle:     f.SessionTitle,
			SessionCreatedAt: f.SessionCreatedAt,
			SessionUpdatedAt: f.SessionUpdatedAt,
		}
		hits = append(hits, h)
	}
	return hits
}

func searchRoleMatches(filter, role string) bool {
	return filter == "both" || filter == role
}

type searchHitJSON struct {
	Type             string      `json:"type"`
	SessionID        string      `json:"session_id"`
	CwdSlug          string      `json:"cwd_slug"`
	HostRoot         string      `json:"host_root"`
	FilePath         string      `json:"file_path"`
	LineNumber       uint32      `json:"line_number"`
	Timestamp        string      `json:"timestamp"`
	Role             string      `json:"role"`
	Snippet          string      `json:"snippet"`
	MatchOffsets     [][2]uint32 `json:"match_offsets"`
	ContextBefore    []searchCtx `json:"context_before"`
	ContextAfter     []searchCtx `json:"context_after"`
	SessionTitle     string      `json:"session_title,omitempty"`
	SessionCreatedAt string      `json:"session_created_at,omitempty"`
	SessionUpdatedAt string      `json:"session_updated_at,omitempty"`
}

type searchSummaryJSON struct {
	Type            string `json:"type"`
	Hits            uint64 `json:"hits"`
	SessionsMatched uint64 `json:"sessions_matched"`
	RotsWalked      uint64 `json:"roots_walked"`
	FilesWalked     uint64 `json:"files_walked"`
	Truncated       bool   `json:"truncated"`
	ElapsedMS       uint64 `json:"elapsed_ms"`
}

func searchWriteSummary(out *strings.Builder, hitsCount uint64, sessions uint64, roots uint64, files uint64, truncated bool, elapsedMs uint64) {
	s := searchSummaryJSON{
		Type:            "summary",
		Hits:            hitsCount,
		SessionsMatched: sessions,
		RotsWalked:      roots,
		FilesWalked:     files,
		Truncated:       truncated,
		ElapsedMS:       elapsedMs,
	}
	b, _ := json.Marshal(s)
	out.WriteString(string(b))
}

func searchTruncateStr(s string, max int) string {
	if len(s) <= max {
		return s
	}
	return s[:max] + "…"
}

func runSearch(argv []string) {
	started := time.Now()

	// Opt-in CPU profile for hotspot analysis (mirrors C++'s WALKER_PROFILE
	// convention). Off unless WALKER_CPUPROFILE names an output path.
	if profPath := os.Getenv("WALKER_CPUPROFILE"); profPath != "" {
		if f, err := os.Create(profPath); err == nil {
			_ = pprof.StartCPUProfile(f)
			defer pprof.StopCPUProfile()
		}
	}
	args, err := parseSearchArgs(argv)
	if err != nil {
		fmt.Fprintf(os.Stderr, "walker: search: %v\n", err)
		os.Exit(2)
	}

	// Build regex
	var re *regexp.Regexp
	pattern := args.Pattern
	if !args.Regex {
		pattern = regexp.QuoteMeta(args.Pattern)
	}
	flags := ""
	if !args.CaseSensitive {
		flags = "(?i)"
	}
	re, err = regexp.Compile(flags + pattern)
	if err != nil {
		fmt.Fprintf(os.Stderr, "walker: search: bad regex: %v\n", err)
		os.Exit(2)
	}
	matcher := newSearchMatcher(re, args)

	// Resolve roots (primary + CLI extras + config extras + archive roots).
	roots := ResolveSearchRoots(args.ProjectsRoot, args.ProjectsRootExplicit, args.ExtraProjectsRoots, args.ArchiveRoots, args.ReadConfig)
	if args.TranscriptFormat != nil {
		selectedRoots := roots[:0]
		for _, root := range roots {
			if root.Format == *args.TranscriptFormat {
				selectedRoots = append(selectedRoots, root)
			}
		}
		roots = selectedRoots
	}
	rootsWalked := uint64(len(roots))

	// Discover files
	files := searchDiscoverFiles(roots, args.Since, args.Cwd)
	if args.Cwd != nil {
		files = searchSelectByRecordedDirectory(files, args.Cwd)
		if len(files) == 0 && searchAnyRootReadable(roots) {
			fmt.Fprintf(os.Stderr, "walker: search: no transcript under the reachable roots records a working directory matching --cwd %s\n", args.Cwd.spelling)
		}
	}
	filesWalked := uint64(len(files))

	// Process files in parallel. Work unit = one file; each worker owns a
	// local hits slice to avoid contention; merge after all workers exit,
	// then sort. searchScanFile/searchProcessFile use only local state; the
	// shared compiled `re` is safe for concurrent use per regexp.Regexp's
	// docs ("safe for concurrent use by multiple goroutines"). sonic's
	// Unmarshal is documented thread-safe. Mirrors the cost-mode pattern
	// in main.go's runCost (channel + sync.WaitGroup + per-worker accumulator).
	numWorkers := effectiveWorkerCount(runtime.NumCPU())

	work := make(chan searchFileInfo, len(files))
	perWorkerHits := make([][]searchHit, numWorkers)

	var wg sync.WaitGroup
	for workerIndex := 0; workerIndex < numWorkers; workerIndex++ {
		wg.Add(1)
		go func(tid int) {
			defer wg.Done()
			local := perWorkerHits[tid][:0]
			for f := range work {
				hs := searchProcessFile(f, args, matcher)
				if len(hs) > 0 {
					local = append(local, hs...)
				}
			}
			perWorkerHits[tid] = local
		}(workerIndex)
	}
	for _, f := range files {
		work <- f
	}
	close(work)
	wg.Wait()

	// Merge per-worker hits
	total := 0
	for _, v := range perWorkerHits {
		total += len(v)
	}
	hits := make([]searchHit, 0, total)
	for _, v := range perWorkerHits {
		hits = append(hits, v...)
	}

	// Sort newest-first
	sort.Slice(hits, func(i, j int) bool {
		if hits[i].Timestamp != hits[j].Timestamp {
			return hits[i].Timestamp > hits[j].Timestamp
		}
		if hits[i].SessionID != hits[j].SessionID {
			return hits[i].SessionID < hits[j].SessionID
		}
		return hits[i].LineNumber < hits[j].LineNumber
	})

	// Count distinct sessions BEFORE truncation
	sessionSet := make(map[string]bool)
	for _, h := range hits {
		sessionSet[h.CwdSlug+"/"+h.SessionID] = true
	}
	sessionsMatched := uint64(len(sessionSet))
	totalUnfiltered := uint64(len(hits))
	truncated := totalUnfiltered > uint64(args.Limit)
	if truncated {
		hits = hits[:args.Limit]
	}

	elapsedMs := uint64(time.Since(started).Milliseconds())
	hitsOutput := totalUnfiltered
	if !args.CountOnly {
		hitsOutput = uint64(len(hits))
	}

	out := &strings.Builder{}

	if args.Format == "jsonl" {
		if !args.CountOnly {
			for _, h := range hits {
				hj := searchHitJSON{
					Type:             "hit",
					SessionID:        h.SessionID,
					CwdSlug:          h.CwdSlug,
					HostRoot:         h.HostRoot,
					FilePath:         h.FilePath,
					LineNumber:       h.LineNumber,
					Timestamp:        h.TimestampStr,
					Role:             h.Role,
					Snippet:          h.Snippet,
					MatchOffsets:     h.MatchOffsets,
					ContextBefore:    h.ContextBefore,
					ContextAfter:     h.ContextAfter,
					SessionTitle:     h.SessionTitle,
					SessionCreatedAt: h.SessionCreatedAt,
					SessionUpdatedAt: h.SessionUpdatedAt,
				}
				b, _ := json.Marshal(hj)
				out.Write(b)
				out.WriteByte('\n')
			}
		}
		searchWriteSummary(out, hitsOutput, sessionsMatched, rootsWalked, filesWalked, truncated, elapsedMs)
		out.WriteByte('\n')
		fmt.Print(out.String())
	} else {
		// Pretty format (SPEC "Pretty format"): highlight is
		// `  >>> pre[match]post <<<`; the summary is one human-readable
		// line, not a JSONL record.
		if !args.CountOnly {
			for _, h := range hits {
				fmt.Printf("[%s] cwd=%s role=%s session=%s\n", h.TimestampStr, h.CwdSlug, h.Role, h.SessionID)
				fmt.Printf("  %s:%d\n", h.FilePath, h.LineNumber)
				for _, t := range h.ContextBefore {
					fmt.Printf("  before: %s\n", searchTruncateStr(t.Text, 120))
				}
				// MatchOffsets come from re-running the matcher on a snippet
				// built around the first match, so they are always present
				// and in-bounds; SPEC omits the snippet line otherwise.
				if len(h.MatchOffsets) > 0 {
					mo := h.MatchOffsets[0]
					pm := int(mo[0])
					pe := int(mo[1])
					fmt.Printf("  >>> %s[%s]%s <<<\n", h.Snippet[:pm], h.Snippet[pm:pe], h.Snippet[pe:])
				}
				for _, t := range h.ContextAfter {
					fmt.Printf("  after:  %s\n", searchTruncateStr(t.Text, 120))
				}
				fmt.Println()
			}
		}
		fmt.Printf("%d hits in %d sessions across %d roots (%d files). truncated=%t elapsed %dms.\n",
			hitsOutput, sessionsMatched, rootsWalked, filesWalked, truncated, elapsedMs)
	}

	if truncated {
		fmt.Fprintf(os.Stderr, "walker: search: truncated to --limit=%d (had %d total); narrow with --since\n", args.Limit, totalUnfiltered)
	}
}
