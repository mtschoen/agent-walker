// Unit tests for search.go covering local-only branches: arg-parse errors,
// scan/discover IO failures, snippet nudging edges, time-arg parsing edges,
// role-filter, truncate.
package main

import (
	"bytes"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"testing"
	"time"
)

type searchCountingReader struct {
	reader    io.Reader
	bytesRead int
}

func (reader *searchCountingReader) Read(buffer []byte) (int, error) {
	count, err := reader.reader.Read(buffer)
	reader.bytesRead += count
	return count, err
}

func TestSearchHitPrecedes(t *testing.T) {
	base := searchHit{Timestamp: 2, SessionID: "b", LineNumber: 2, FilePath: "root/proj/s.jsonl"}
	// Each later hit differs from base in the key that must rank it after.
	older, laterSession, laterLine, laterPath := base, base, base, base
	older.Timestamp, older.SessionID = 1, "a"
	laterSession.SessionID, laterSession.LineNumber = "c", 1
	laterLine.LineNumber, laterLine.FilePath = 3, "root/a/s.jsonl"
	// Bytewise: "proj-old/" precedes "proj/".
	earlierPath := base
	earlierPath.FilePath = "root/proj-old/s.jsonl"
	laterPath.FilePath = "root/proj0/s.jsonl"
	ordered := []searchHit{earlierPath, base, laterPath, laterLine, laterSession, older}
	for first := range ordered {
		for second := range ordered {
			if got := searchHitPrecedes(ordered[first], ordered[second]); got != (first < second) {
				t.Errorf("searchHitPrecedes(%d, %d) = %t", first, second, got)
			}
		}
	}
}

func TestSearchExtractTextBareString(t *testing.T) {
	if got, _, _ := searchExtractAll(json.RawMessage(`"plain-text"`), false); got != "plain-text" {
		t.Errorf("bare string = %q; want plain-text", got)
	}
	// Bare unmarshalable bytes → empty string.
	if got, _, _ := searchExtractAll(json.RawMessage(`123`), false); got != "" {
		t.Errorf("non-string bare = %q; want \"\"", got)
	}
}

func TestSearchExtractTextMalformedArray(t *testing.T) {
	if got, _, _ := searchExtractAll(json.RawMessage(`[broken`), false); got != "" {
		t.Errorf("malformed array = %q; want \"\"", got)
	}
}

func TestSearchExtractTextToolBlocksToggle(t *testing.T) {
	content := json.RawMessage(`[
		{"type":"text","text":"plain"},
		{"type":"tool_use","input":{"a":1}},
		{"type":"tool_result","content":"r1"},
		{"type":"tool_result","content":[{"type":"text","text":"r2"},{"type":"image"}]}
	]`)
	// Without include_tool_blocks → only "plain"
	if got, _, _ := searchExtractAll(content, false); got != "plain" {
		t.Errorf("default text = %q; want plain", got)
	}
	// With include_tool_blocks → all blocks contribute.
	_, withTools, _ := searchExtractAll(content, true)
	for _, want := range []string{"plain", "r1", "r2"} {
		if !contains(withTools, want) {
			t.Errorf("with tools %q missing %q", withTools, want)
		}
	}
}

func contains(s, sub string) bool {
	for i := 0; i+len(sub) <= len(s); i++ {
		if s[i:i+len(sub)] == sub {
			return true
		}
	}
	return false
}

func TestSearchIsOnlyToolBlocks(t *testing.T) {
	onlyTool := func(content json.RawMessage) bool {
		_, _, only := searchExtractAll(content, false)
		return only
	}
	if onlyTool(json.RawMessage(`"bare"`)) {
		t.Error("bare string content should be false")
	}
	if onlyTool(json.RawMessage(`[malformed`)) {
		t.Error("malformed content should be false")
	}
	if onlyTool(json.RawMessage(`[]`)) {
		t.Error("empty array should be false")
	}
	if !onlyTool(json.RawMessage(`[{"type":"tool_use"},{"type":"tool_result"}]`)) {
		t.Error("pure tool-block array should be true")
	}
	if onlyTool(json.RawMessage(`[{"type":"text"},{"type":"tool_use"}]`)) {
		t.Error("mixed with text should be false")
	}
}

func TestSearchScanFileOpenError(t *testing.T) {
	if got := searchScanFile("/no/such/file.jsonl", transcriptFormatClaudeCode, false, false, nil); got != nil {
		t.Errorf("missing file should return nil, got %v", got)
	}
}

func TestSearchScanFileSkipLadder(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "session.jsonl")
	body := "\n" +
		"   \n" +
		"{garbage\n" +
		"{}\n" +
		`{"message":{}}` + "\n" +
		`{"message":{"role":"","content":[]}}` + "\n" +
		`{"message":{"role":"user"}}` + "\n" +
		`{"message":{"role":"user","content":"hi"},"timestamp":"garbage"}` + "\n" +
		`{"message":{"role":"user","content":"good"},"timestamp":"2025-01-01T00:00:00Z"}` + "\n"
	if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}
	msgs := searchScanFile(path, transcriptFormatClaudeCode, false, false, nil)
	if len(msgs) != 2 {
		t.Fatalf("expected 2 surviving messages, got %d (%+v)", len(msgs), msgs)
	}
	// Last message has parseable timestamp.
	if !msgs[1].HasTimestamp {
		t.Errorf("expected HasTimestamp=true on last message")
	}
}

func TestSearchScanCodexFileIndexesOnlyStringMessages(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "rollout-session.jsonl")
	body := `{"type":"session_meta","payload":{"session_id":"session","cwd":"/work"}}` + "\n" +
		`{"timestamp":"2025-01-01T00:00:00Z","type":"event_msg","payload":[]}` + "\n" +
		`{"timestamp":"2025-01-01T00:00:01Z","type":"event_msg","payload":{"type":"user_message","message":"from user"}}` + "\n" +
		`{"timestamp":"2025-01-01T00:00:02Z","type":"event_msg","payload":{"type":"token_count","message":"ignored"}}` + "\n" +
		`{"timestamp":"2025-01-01T00:00:03Z","type":"event_msg","payload":{"type":"agent_message","message":"from agent"}}` + "\n" +
		`{"timestamp":"2025-01-01T00:00:04Z","type":"event_msg","payload":{"type":"agent_message","message":42}}` + "\n" +
		`{"timestamp":"2025-01-01T00:00:05Z","type":"response_item","payload":{"type":"message","role":"user","content":[{"type":"input_text","text":"current user"},{"type":"output_text","text":"ignored"}]}}` + "\n" +
		`{"timestamp":"2025-01-01T00:00:06Z","type":"response_item","payload":{"type":"message","role":"assistant","content":[{"type":"input_text","text":"ignored"},{"type":"output_text","text":"current answer one"},{"type":"output_text","text":"current answer two"}]}}` + "\n" +
		`{"timestamp":"2025-01-01T00:00:07Z","type":"item_completed","payload":{"type":"message","role":"assistant","content":[{"type":"output_text","text":"duplicate"}]}}` + "\n" +
		`{"type":"response_item"}` + "\n" +
		`{"type":"response_item","payload":{"type":"function_call"}}` + "\n" +
		`{"type":"response_item","payload":{"type":"message","role":"user","content":{}}}` + "\n" +
		`{"type":"response_item","payload":{"type":"message","role":"user","content":[]}}` + "\n" +
		`{"type":"response_item","payload":{"type":"message","role":"assistant","content":[{"type":"output_text","text":""},{"type":"output_text","text":"answer"}]}}` + "\n" +
		`{"type":"response_item","payload":{"type":"message","role":"user","content":[{"type":"input_text","text":""},{"type":"input_text","text":""}]}}` + "\n"
	if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}

	msgs := searchScanFile(path, transcriptFormatCodex, false, false, nil)
	if len(msgs) != 6 {
		t.Fatalf("Codex messages = %+v; want legacy and canonical conversation messages", msgs)
	}
	if msgs[0].LineNumber != 3 || msgs[0].Role != "user" || msgs[0].TextDefault != "from user" {
		t.Errorf("user message = %+v", msgs[0])
	}
	if msgs[1].LineNumber != 5 || msgs[1].Role != "assistant" || msgs[1].TextDefault != "from agent" {
		t.Errorf("agent message = %+v", msgs[1])
	}
	if msgs[2].LineNumber != 7 || msgs[2].Role != "user" || msgs[2].TextDefault != "current user" {
		t.Errorf("current user message = %+v", msgs[2])
	}
	if msgs[3].LineNumber != 8 || msgs[3].Role != "assistant" || msgs[3].TextDefault != "current answer one\ncurrent answer two" {
		t.Errorf("current assistant message = %+v", msgs[3])
	}
	if msgs[4].LineNumber != 14 || msgs[4].TextDefault != "\nanswer" {
		t.Errorf("leading empty block message = %+v", msgs[4])
	}
	if msgs[5].LineNumber != 15 || msgs[5].TextDefault != "\n" {
		t.Errorf("multiple empty blocks message = %+v", msgs[5])
	}
}

func TestSearchDiscoverFilesEmptyForMissingRoot(t *testing.T) {
	got := searchDiscoverFiles([]transcriptRoot{{Path: "/no/such/root", Format: transcriptFormatClaudeCode}}, nil, nil)
	if len(got) != 0 {
		t.Errorf("expected empty result for missing root, got %v", got)
	}
}

func TestSearchDiscoverFilesPrunesByMtime(t *testing.T) {
	root := t.TempDir()
	slug := filepath.Join(root, "p")
	if err := os.MkdirAll(slug, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(slug, "s.jsonl"), []byte(""), 0o644); err != nil {
		t.Fatal(err)
	}
	// Without since → discovered.
	all := searchDiscoverFiles([]transcriptRoot{{Path: root, Format: transcriptFormatClaudeCode}}, nil, nil)
	if len(all) != 1 {
		t.Errorf("expected 1 file without since, got %d", len(all))
	}
	// With far-future cutoff → pruned. Use 4e9 to stay in int64 nanos.
	cutoff := 4e9
	pruned := searchDiscoverFiles([]transcriptRoot{{Path: root, Format: transcriptFormatClaudeCode}}, &cutoff, nil)
	if len(pruned) != 0 {
		t.Errorf("expected pruned, got %v", pruned)
	}
}

func TestSearchDiscoverFilesDoesNotPruneBySlug(t *testing.T) {
	root := t.TempDir()
	for _, slug := range []string{"first", "second"} {
		dir := filepath.Join(root, slug)
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dir, "s.jsonl"), []byte(""), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	filter := mustCwdFilter(t, "/work/anything")
	got := searchDiscoverFiles([]transcriptRoot{{Path: root, Format: transcriptFormatClaudeCode}}, nil, filter)
	if len(got) != 2 {
		t.Errorf("slug names must not filter discovery, got %v", got)
	}
}

func TestSearchDiscoverCodexFilesUsesFirstMetadataAndIDAlias(t *testing.T) {
	root := t.TempDir()
	day := filepath.Join(root, "2026", "05", "09")
	if err := os.MkdirAll(day, 0o755); err != nil {
		t.Fatal(err)
	}
	write := func(name, firstLine string) {
		t.Helper()
		body := firstLine + "\n" + `{"type":"event_msg","payload":{"type":"agent_message","message":"needle"}}` + "\n"
		if err := os.WriteFile(filepath.Join(day, name), []byte(body), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	write("rollout-valid.jsonl", `{"type":"session_meta","payload":{"id":"alias-session","cwd":"/work/exact"}}`)
	write("not-a-rollout.jsonl", `{"type":"session_meta","payload":{"session_id":"ignored-name","cwd":"/work/exact"}}`)
	write("rollout-wrong-first.jsonl", `{"type":"event_msg","payload":{"type":"agent_message","message":"not metadata"}}`)
	write("rollout-missing-cwd.jsonl", `{"type":"session_meta","payload":{"session_id":"missing-cwd"}}`)

	roots := []transcriptRoot{{Path: root, Format: transcriptFormatCodex}}
	cwd := "/work/exact"
	got := searchDiscoverFiles(roots, nil, mustCwdFilter(t, cwd))
	if len(got) != 1 {
		t.Fatalf("Codex discovered files = %+v; want one valid rollout", got)
	}
	if got[0].SessionID != "alias-session" || got[0].Slug != cwd || got[0].Format != transcriptFormatCodex {
		t.Fatalf("Codex file metadata = %+v", got[0])
	}

	if filtered := searchDiscoverFiles(roots, nil, mustCwdFilter(t, "/work/other")); len(filtered) != 0 {
		t.Fatalf("exact cwd filter returned %+v; want no files", filtered)
	}
}

func TestSearchDiscoverCodexFilesHandlesMissingAndOddDateTrees(t *testing.T) {
	missing := transcriptRoot{Path: filepath.Join(t.TempDir(), "missing"), Format: transcriptFormatCodex}
	if got := searchDiscoverCodexFiles(missing, nil, time.Time{}, nil); got != nil {
		t.Fatalf("missing Codex root returned %+v; want nil", got)
	}

	root := t.TempDir()
	writeFile := func(path string, body string) {
		t.Helper()
		if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	writeFile(filepath.Join(root, "year-file"), "ignored")
	year := filepath.Join(root, "2026")
	month := filepath.Join(year, "05")
	day := filepath.Join(month, "09")
	if err := os.MkdirAll(day, 0o755); err != nil {
		t.Fatal(err)
	}
	writeFile(filepath.Join(year, "month-file"), "ignored")
	writeFile(filepath.Join(month, "day-file"), "ignored")
	oldRollout := filepath.Join(day, "rollout-old.jsonl")
	writeFile(oldRollout, `{"type":"session_meta","payload":{"session_id":"old","cwd":"/work"}}`+"\n")
	fixedTime := time.Unix(100, 0)
	if err := os.Chtimes(oldRollout, fixedTime, fixedTime); err != nil {
		t.Fatal(err)
	}
	since := float64(200)
	got := searchDiscoverCodexFiles(
		transcriptRoot{Path: root, Format: transcriptFormatCodex},
		&since,
		time.Unix(200, 0),
		nil,
	)
	if len(got) != 0 {
		t.Fatalf("odd Codex date tree returned %+v; want no files", got)
	}
}

func TestSearchReadFirstLineStopsBeforeLargeRolloutBody(t *testing.T) {
	path := filepath.Join(t.TempDir(), "rollout-large.jsonl")
	firstLine := strings.Repeat("x", 8192)
	body := firstLine + "\n" + strings.Repeat("body", 262144)
	if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}
	if got := string(searchReadFirstLine(path)); got != firstLine+"\n" {
		t.Fatalf("first line length = %d; want %d", len(got), len(firstLine)+1)
	}
	if got := searchReadFirstLine(filepath.Join(t.TempDir(), "missing")); got != nil {
		t.Fatalf("missing file returned %q; want nil", got)
	}
	reader := &searchCountingReader{reader: bytes.NewReader([]byte(body))}
	if got := string(searchReadFirstLineFrom(reader)); got != firstLine+"\n" {
		t.Fatalf("tracked first line length = %d; want %d", len(got), len(firstLine)+1)
	}
	if reader.bytesRead >= len(body) {
		t.Fatalf("first-line reader consumed %d-byte rollout body", reader.bytesRead)
	}
}

func TestSearchNudgeWSEdges(t *testing.T) {
	// cut <= 0 → returns cut unchanged.
	if got := searchNudgeWS("hello world", 0, -1, 20); got != 0 {
		t.Errorf("cut=0 → %v; want 0", got)
	}
	// cut >= len(text) → returns cut unchanged.
	s := "hello world"
	if got := searchNudgeWS(s, len(s), 1, 20); got != len(s) {
		t.Errorf("cut=len → %v; want %d", got, len(s))
	}
	// Walks left to whitespace.
	if got := searchNudgeWS("hello world", 7, -1, 20); got != 6 {
		t.Errorf("nudge left → %v; want 6", got)
	}
	// Walks right to whitespace.
	if got := searchNudgeWS("hello world", 3, 1, 20); got != 5 {
		t.Errorf("nudge right → %v; want 5", got)
	}
	// No whitespace in range → returns cut.
	if got := searchNudgeWS("aaaaaaaaaa", 5, -1, 3); got != 5 {
		t.Errorf("no-ws left → %v; want 5", got)
	}
	if got := searchNudgeWS("aaaaaaaaaa", 5, 1, 3); got != 5 {
		t.Errorf("no-ws right → %v; want 5", got)
	}
}

func TestSearchNudgeCharBoundary(t *testing.T) {
	// "héllo" — 'é' bytes 1..3; index 2 is a continuation byte.
	s := "héllo"
	if got := searchNudgeCharBoundary(s, 2); got != 3 {
		t.Errorf("nudge_char_boundary(2) = %v; want 3", got)
	}
	// At end → returns unchanged.
	if got := searchNudgeCharBoundary(s, len(s)); got != len(s) {
		t.Errorf("at-end → %v; want %d", got, len(s))
	}
}

func TestSearchMakeSnippetCentersAndClips(t *testing.T) {
	text := "alpha beta gamma delta epsilon zeta eta theta iota"
	// Find "gamma".
	mstart := uint32(11)
	mend := uint32(16)
	got := searchMakeSnippet(text, [2]uint32{mstart, mend}, 20)
	if !contains(got, "gamma") {
		t.Errorf("snippet missing match: %q", got)
	}
	// snippet small clips → clip+match still substring.
}

func TestParseSearchTimeArgRelative(t *testing.T) {
	now := 1_000_000.0
	cases := []struct {
		in   string
		want float64
		ok   bool
	}{
		{"3d", now - 3*86400, true},
		{"2h", now - 2*3600, true},
		{"30m", now - 30*60, true},
		{"10s", now - 10, true},
		{"0.5h", now - 1800, true},
		{"", 0, false},
		{"   ", 0, false},
		{"garbage", 0, false},
		{"xd", 0, false},
	}
	for _, c := range cases {
		got, err := parseSearchTimeArg(c.in, now)
		if c.ok {
			if err != nil {
				t.Errorf("%q want ok, got err %v", c.in, err)
			} else if got < c.want-1e-9 || got > c.want+1e-9 {
				t.Errorf("%q = %v; want %v", c.in, got, c.want)
			}
		} else if err == nil {
			t.Errorf("%q want err, got %v", c.in, got)
		}
	}
}

func TestParseSearchTimeArgISO(t *testing.T) {
	got, err := parseSearchTimeArg("2025-01-15T00:00:00Z", 0)
	if err != nil || got < 1.7e9 {
		t.Fatalf("ISO parse = (%v,%v); want valid", got, err)
	}
}

func TestIsSearchNumeric(t *testing.T) {
	if !isSearchNumeric("1.5") {
		t.Error("1.5 should be numeric")
	}
	if !isSearchNumeric("0") {
		t.Error("0 should be numeric")
	}
	if isSearchNumeric("1a") {
		t.Error("1a should not be numeric")
	}
	// Empty input — function returns true (vacuously). Just don't crash;
	// assert the actual behavior so staticcheck SA4017 stays quiet.
	if !isSearchNumeric("") {
		t.Error("empty string should be considered numeric (vacuous all)")
	}
}

func TestSearchRoleMatches(t *testing.T) {
	cases := []struct {
		filter, role string
		want         bool
	}{
		{"both", "user", true},
		{"both", "assistant", true},
		{"user", "user", true},
		{"user", "assistant", false},
		{"assistant", "user", false},
		{"assistant", "assistant", true},
	}
	for _, c := range cases {
		if got := searchRoleMatches(c.filter, c.role); got != c.want {
			t.Errorf("roleMatches(%q,%q) = %v; want %v", c.filter, c.role, got, c.want)
		}
	}
}

func TestSearchTruncateStr(t *testing.T) {
	if got := searchTruncateStr("short", 10); got != "short" {
		t.Errorf("short = %q; want short", got)
	}
	if got := searchTruncateStr("0123456789abcdef", 5); got != "01234…" {
		t.Errorf("long = %q; want 01234…", got)
	}
}

func TestParseSearchArgsErrors(t *testing.T) {
	// Missing pattern.
	if _, err := parseSearchArgs(nil); err == nil {
		t.Error("missing pattern should error")
	}
	// Flag-needs-value errors across the matrix.
	for _, flag := range []string{
		"--role", "--since", "--until", "--cwd", "--context", "--limit",
		"--format", "--snippet-chars", "--projects-root",
		"--extra-projects-root", "--now", "--transcript-format",
	} {
		if _, err := parseSearchArgs([]string{flag}); err == nil {
			t.Errorf("%s without value should error", flag)
		}
	}
	// Invalid role/format enum.
	if _, err := parseSearchArgs([]string{"pat", "--role", "weird"}); err == nil {
		t.Error("invalid --role should error")
	}
	if _, err := parseSearchArgs([]string{"pat", "--format", "weird"}); err == nil {
		t.Error("invalid --format should error")
	}
	// Bad numeric values.
	for _, flag := range []string{"--context", "--limit", "--snippet-chars", "--now"} {
		if _, err := parseSearchArgs([]string{"pat", flag, "notnum"}); err == nil {
			t.Errorf("%s notnum should error", flag)
		}
	}
	// Bad --since time.
	if _, err := parseSearchArgs([]string{"pat", "--since", "garbage"}); err == nil {
		t.Error("bad --since time should error")
	}
	if _, err := parseSearchArgs([]string{"pat", "--until", "garbage"}); err == nil {
		t.Error("bad --until time should error")
	}
	// Unknown flag.
	if _, err := parseSearchArgs([]string{"pat", "--bogus"}); err == nil {
		t.Error("unknown flag should error")
	}
	// Duplicate positional.
	if _, err := parseSearchArgs([]string{"pat1", "pat2"}); err == nil {
		t.Error("duplicate positional should error")
	}
	// --cwd + --any-cwd conflict.
	if _, err := parseSearchArgs([]string{"pat", "--cwd", "x", "--any-cwd"}); err == nil {
		t.Error("--cwd + --any-cwd should error")
	}
}

func TestParseSearchArgsHappy(t *testing.T) {
	a, err := parseSearchArgs([]string{
		"hello",
		"--regex", "--case-sensitive",
		"--role", "user",
		"--since", "1d", "--until", "0s",
		"--cwd", "/work/slug",
		"--context", "2", "--limit", "10",
		"--count-only", "--include-tool-blocks",
		"--format", "jsonl",
		"--snippet-chars", "100",
		"--projects-root", "/tmp/p",
		"--extra-projects-root", "/tmp/q",
		"--no-config",
		"--now", "1000.0",
	})
	if err != nil {
		t.Fatal(err)
	}
	if a.Pattern != "hello" || !a.Regex || !a.CaseSensitive || a.Role != "user" {
		t.Errorf("unexpected args: %+v", a)
	}
	if a.Cwd == nil || a.Cwd.spelling != "/work/slug" || a.Context != 2 || a.Limit != 10 || a.SnippetChars != 100 {
		t.Errorf("unexpected args: %+v", a)
	}
	if !a.CountOnly || !a.IncludeToolBlocks || a.Format != "jsonl" || a.ReadConfig {
		t.Errorf("unexpected args: %+v", a)
	}
}

// TestSearchMatcherFastPathParity proves the ASCII-literal pre-filter returns
// exactly what the underlying regex would, including the case it must NOT
// short-circuit: non-ASCII text whose Unicode case-fold matches the pattern.
func TestSearchMatcherFastPathParity(t *testing.T) {
	build := func(pat string) searchMatcher {
		re := regexp.MustCompile("(?i)" + regexp.QuoteMeta(pat))
		return newSearchMatcher(re, searchArgs{Pattern: pat})
	}
	// Pure-ASCII no-match → pre-filter skips the regex, returns nil.
	if got := build("zebra").findAll("nothing to see here"); got != nil {
		t.Errorf("ascii no-match: got %v; want nil", got)
	}
	// Pure-ASCII case-insensitive match still found via the regex.
	if got := build("zebra").findAll("a ZeBrA walks by"); len(got) != 1 {
		t.Errorf("ascii match: got %v; want 1 match", got)
	}
	// U+212A KELVIN SIGN folds to 'k' under (?i). The text is non-ASCII, so the
	// fast path MUST defer to the regex; the matcher must agree with it exactly.
	kelvinText := "Kelvin"
	got := build("k").findAll(kelvinText)
	want := regexp.MustCompile("(?i)k").FindAllStringIndex(kelvinText, -1)
	if len(want) == 0 {
		t.Fatal("precondition: (?i)k should fold-match the Kelvin sign")
	}
	if len(got) != len(want) {
		t.Errorf("kelvin fold: matcher=%v; regex=%v (must agree)", got, want)
	}
}

// TestParseSearchArgsEmptyProjectsRootReappliesDefault covers the
// `if args.ProjectsRoot == ""` branch at the bottom of parseSearchArgs:
// passing --projects-root "" should re-apply defaultProjectsRoot() so the
// result is non-empty.
func TestParseSearchArgsEmptyProjectsRootReappliesDefault(t *testing.T) {
	tempDir := t.TempDir()
	t.Setenv("HOME", tempDir)
	t.Setenv("USERPROFILE", tempDir)
	args, err := parseSearchArgs([]string{"pattern", "--projects-root", ""})
	if err != nil {
		t.Fatal(err)
	}
	if args.ProjectsRoot == "" {
		t.Errorf("ProjectsRoot should be non-empty after re-applying default, got empty string")
	}
}

// TestParseSearchTimeArgNumericShapeFailsParse covers the branch where the
// argument passes isSearchNumeric but strconv.ParseFloat fails. This cannot
// happen with a well-formed numeric-looking string, but a string like "1.1.1"
// passes the character-class check (digits + dots) yet is not a valid float.
func TestParseSearchTimeArgNumericShapeFailsParse(t *testing.T) {
	// "1.1.1" passes isSearchNumeric (only digits and dots) but ParseFloat rejects it.
	_, err := parseSearchTimeArg("1.1.1d", 0)
	if err == nil {
		t.Errorf("parseSearchTimeArg(1.1.1d) should return an error, got nil")
	}
}

// TestOSSpecificSearchDiscoverFilesUnreadableSlugDir verifies that a slug directory that
// cannot be listed (chmod 000) is silently skipped.
func TestOSSpecificSearchDiscoverFilesUnreadableSlugDir(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("chmod 000 not supported on Windows")
	}
	if os.Geteuid() == 0 {
		t.Skip("chmod 000 ineffective for root")
	}
	root := t.TempDir()
	slugPath := filepath.Join(root, "locked-slug")
	if err := os.MkdirAll(slugPath, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(slugPath, 0o000); err != nil {
		t.Fatal(err)
	}
	defer os.Chmod(slugPath, 0o755) //nolint — best effort cleanup
	got := searchDiscoverFiles([]transcriptRoot{{Path: root, Format: transcriptFormatClaudeCode}}, nil, nil)
	if len(got) != 0 {
		t.Fatalf("expected 0 files with unreadable slug dir, got %d", len(got))
	}
}

// TestSearchProcessFileMatching wires scan→regex→snippet end-to-end on a
// fixture that triggers the role-filter, only-tool-blocks, time-filter,
// and empty-text continue branches.
func TestSearchProcessFileMatching(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "session.jsonl")
	body := `{"message":{"role":"user","content":[{"type":"tool_result"}]},"timestamp":"2025-01-01T00:00:00Z"}` + "\n" +
		`{"message":{"role":"user","content":"hello world"},"timestamp":"2025-01-01T00:00:01Z"}` + "\n" +
		`{"message":{"role":"assistant","content":[{"type":"text","text":"hello world"}]},"timestamp":"2025-01-01T00:00:02Z"}` + "\n"
	if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}
	args := searchArgs{
		Pattern:      "hello",
		Role:         "both",
		Context:      0,
		SnippetChars: 100,
	}
	re := regexp.MustCompile("hello")
	hits := searchProcessFile(
		searchFileInfo{Path: path, Slug: "p", SessionID: "s", HostRoot: "/r"},
		args, newSearchMatcher(re, args),
	)
	// The tool_result-only entry is filtered (only-tool-blocks); the other two match.
	if len(hits) != 2 {
		t.Fatalf("expected 2 hits, got %d (%v)", len(hits), hits)
	}
}

func mustCwdFilter(t *testing.T, value string) *cwdFilter {
	t.Helper()
	filter, err := parseCwdFilter(value, "/work/base")
	if err != nil {
		t.Fatalf("parseCwdFilter(%q): %v", value, err)
	}
	return filter
}

func TestCwdFilterWindowsPathsIgnoreSeparatorStyleCaseAndTrailingSeparators(t *testing.T) {
	recorded := `C:\Dev\Example\Project`
	for _, spelling := range []string{
		`C:\Dev\Example\Project`, "C:/Dev/Example/Project", `c:\dev\example\project`,
		`C:\Dev\Example\Project\`, "C:/Dev/Example/Project//", `C:\Dev\Example\other\..\.\Project`,
	} {
		if !mustCwdFilter(t, spelling).matches(recorded) {
			t.Errorf("%q should match %q", spelling, recorded)
		}
	}
	for _, spelling := range []string{`C:\Dev\Example`, `D:\Dev\Example\Project`} {
		if mustCwdFilter(t, spelling).matches(recorded) {
			t.Errorf("%q should not match %q", spelling, recorded)
		}
	}
}

func TestCwdFilterPosixPathsStayCaseSensitiveAndExact(t *testing.T) {
	recorded := "/work/Project"
	for _, spelling := range []string{"/work/Project", "/work/Project/", "/work/./Project", "/work/x/../Project", "//work/Project"} {
		if !mustCwdFilter(t, spelling).matches(recorded) {
			t.Errorf("%q should match %q", spelling, recorded)
		}
	}
	for _, spelling := range []string{"/work/project", "/work", "/work/Project-extra", "/"} {
		if mustCwdFilter(t, spelling).matches(recorded) {
			t.Errorf("%q should not match %q", spelling, recorded)
		}
	}
	if keys := mustCwdFilter(t, "/..").keys; len(keys) != 1 || keys[0] != "p|/" {
		t.Errorf("/.. keys = %v", keys)
	}
}

func TestCwdFilterGitBashSpellingReadsBothWaysButRecordedSideStaysLiteral(t *testing.T) {
	both := mustCwdFilter(t, "/c/Dev/Example/Project")
	if !both.matches(`C:\Dev\Example\Project`) || !both.matches("/c/Dev/Example/Project") {
		t.Error("Git Bash spelling should match the drive path and the literal POSIX path")
	}
	if both.matches("/c/dev/example/project") {
		t.Error("the literal POSIX reading stays case-sensitive")
	}
	if !mustCwdFilter(t, "/c").matches(`C:\`) {
		t.Error("/c should alias the drive root")
	}
	if len(mustCwdFilter(t, "/cc/x").keys) != 1 {
		t.Error("only a single letter is a drive alias")
	}
	if mustCwdFilter(t, `C:\Dev\Example\Project`).matches("/c/Dev/Example/Project") {
		t.Error("a recorded Git Bash path must stay literal")
	}
}

func TestCwdFilterUncPathsMatchWithEitherSeparatorAndAnyCase(t *testing.T) {
	recorded := `\\server\share\Project`
	for _, spelling := range []string{`\\server\share\Project`, "//SERVER/share/project/", `\\SERVER\\SHARE\Project\`} {
		if !mustCwdFilter(t, spelling).matches(recorded) {
			t.Errorf("%q should match %q", spelling, recorded)
		}
	}
	if mustCwdFilter(t, `\\server\share\Other`).matches(recorded) {
		t.Error("different directory must not match")
	}
	if keys := mustCwdFilter(t, "//server").keys; len(keys) != 1 || keys[0] != "p|/server" {
		t.Errorf("//server keys = %v", keys)
	}
	if keys := mustCwdFilter(t, "///xy/z").keys; len(keys) != 1 || keys[0] != "p|/xy/z" {
		t.Errorf("///xy/z keys = %v", keys)
	}
	if len(mustCwdFilter(t, "//ab/cd").keys) != 2 || len(mustCwdFilter(t, "//a/b").keys) != 3 {
		t.Error("double-slash readings are POSIX, optional drive alias, then UNC")
	}
}

func keyOfCwd(t *testing.T, value string) string {
	t.Helper()
	filter := mustCwdFilter(t, value)
	if len(filter.keys) != 1 {
		t.Fatalf("%q has %d readings", value, len(filter.keys))
	}
	return filter.keys[0]
}

func TestCwdFilterWindowsCaseFoldingCoversTheDocumentedAlphabets(t *testing.T) {
	for _, pair := range [][2]string{
		{"\u00c9t\u00e9", "\u00e9t\u00e9"}, {"\u0141\u00f3d\u017a", "\u0142\u00f3d\u017a"}, {"\u0178", "\u00ff"},
		{"\u0100\u0101", "\u0101\u0101"}, {"\u0139\u0179", "\u013a\u017a"}, {"\u0391\u0392", "\u03b1\u03b2"}, {"\u0416\u0401", "\u0436\u0451"}, {"\u0130", "\u0130"},
	} {
		if keyOfCwd(t, `C:\`+pair[0]) != keyOfCwd(t, `c:\`+pair[1]) {
			t.Errorf("%q and %q should fold together", pair[0], pair[1])
		}
	}
	if keyOfCwd(t, "/work/\u00c9") == keyOfCwd(t, "/work/\u00e9") {
		t.Error("POSIX paths must not fold case")
	}
	if keyOfCwd(t, `C:\\\u00d7`) == keyOfCwd(t, `C:\\\u00f7`) {
		t.Error("multiplication and division signs are not a case pair")
	}
	for _, character := range []rune{0x3A2, 0x138, 0xD7} {
		if foldCwdCodePoint(character) != character {
			t.Errorf("U+%04X must not fold", character)
		}
	}
	if folded := foldCwdWindows("A\xffB"); folded != "a\xffb" {
		t.Errorf("invalid bytes must stay as written, got %q", folded)
	}
}

func TestCwdFilterRelativeValuesResolveInTheInvokingDirectorysSyntax(t *testing.T) {
	cases := []struct{ value, base, want string }{
		{".", "/work/base", "p|/work/base"},
		{"a/../b/./c", "/work/base", "p|/work/base/b/c"},
		{"../../../..", "/work/base", "p|/"},
		{`a\b`, "/work/base", `p|/work/base/a\b`},
		{"child", `C:\Users\Me`, `w|c:\users\me\child`},
		{`a\b/c`, `C:\Users\Me`, `w|c:\users\me\a\b\c`},
		{"..", `D:\`, `w|d:\`},
		{"child", `\\Server\Share\Dir`, `w|\\server\share\dir\child`},
	}
	for _, c := range cases {
		filter, err := parseCwdFilter(c.value, c.base)
		if err != nil || len(filter.keys) != 1 || filter.keys[0] != c.want {
			t.Errorf("parseCwdFilter(%q, %q) = %v, %v; want %q", c.value, c.base, filter, err, c.want)
		}
	}
}

func TestCwdFilterUnreadableValuesAreLoudErrors(t *testing.T) {
	for _, value := range []string{"", "   ", "C:", "C:project", `\rooted`, `\\server`, "/x\x00y"} {
		if _, err := parseCwdFilter(value, "/work/base"); err == nil {
			t.Errorf("%q should be rejected", value)
		}
	}
	for _, invoking := range []string{"", "relative", "C:"} {
		if _, err := parseCwdFilter("child", invoking); err == nil {
			t.Errorf("relative value with working directory %q should be rejected", invoking)
		}
	}
	if _, err := parseSearchArgs([]string{"needle", "--cwd", "C:"}); err == nil || !strings.HasPrefix(err.Error(), "--cwd:") {
		t.Errorf("parseSearchArgs error = %v; want a --cwd error", err)
	}
	if _, err := parseSearchArgs([]string{"needle", "--cwd", ""}); err == nil {
		t.Error("an empty --cwd must be an error, not an unfiltered search")
	}
}

func TestCwdFilterRecordedDirectoriesThatAreNotAbsoluteNeverMatch(t *testing.T) {
	filter := mustCwdFilter(t, "/work/base")
	for _, recorded := range []string{"", "   ", "relative/dir", "C:", `\rooted`} {
		if filter.matches(recorded) {
			t.Errorf("%q must not match", recorded)
		}
	}
}

func TestSearchSelectByRecordedDirectoryReadsAnyTopLevelRecord(t *testing.T) {
	dir := t.TempDir()
	transcript := filepath.Join(dir, "session.jsonl")
	lines := []string{
		`not json "cwd"`, `{"type":"summary"}`, `{"cwd":7}`, `{"cwd":"/work/alpha"}`,
		`{"message":{"cwd":"/work/nested"}}`, `{"cwd":"/work/beta"}`,
	}
	if err := os.WriteFile(transcript, []byte(strings.Join(lines, "\n")), 0o644); err != nil {
		t.Fatal(err)
	}
	for wanted, expected := range map[string]bool{"/work/alpha": true, "/work/beta": true, "/work/nested": false} {
		if got := searchTranscriptRecordsDirectory(transcript, mustCwdFilter(t, wanted)); got != expected {
			t.Errorf("%s: got %v want %v", wanted, got, expected)
		}
	}
	if searchTranscriptRecordsDirectory(filepath.Join(dir, "absent.jsonl"), mustCwdFilter(t, "/work/alpha")) {
		t.Error("an unreadable transcript must not match")
	}
	candidates := []searchFileInfo{
		{Path: transcript, SessionID: "claude", Format: transcriptFormatClaudeCode},
		{Path: transcript, SessionID: "qwen", Format: transcriptFormatQwenCode},
		{Path: filepath.Join(dir, "never-read.jsonl"), SessionID: "codex", Format: transcriptFormatCodex},
	}
	selected := func(wanted string) []string {
		var ids []string
		for _, file := range searchSelectByRecordedDirectory(candidates, mustCwdFilter(t, wanted)) {
			ids = append(ids, file.SessionID)
		}
		return ids
	}
	if got := selected("/work/beta"); strings.Join(got, ",") != "claude,qwen,codex" {
		t.Errorf("beta selected %v", got)
	}
	if got := selected("/work/nested"); strings.Join(got, ",") != "codex" {
		t.Errorf("nested selected %v", got)
	}
	if got := searchSelectByRecordedDirectory(nil, mustCwdFilter(t, "/work/beta")); len(got) != 0 {
		t.Errorf("empty input selected %v", got)
	}
}

func TestSearchAnyRootReadable(t *testing.T) {
	if searchAnyRootReadable([]transcriptRoot{{Path: filepath.Join(t.TempDir(), "missing")}}) {
		t.Error("a missing root is not readable")
	}
	if !searchAnyRootReadable([]transcriptRoot{{Path: filepath.Join(t.TempDir(), "missing")}, {Path: t.TempDir()}}) {
		t.Error("one readable root is enough")
	}
}

func TestSearchKimiTimestampsAndDiscoveryEdgeCases(t *testing.T) {
	if ms, ok := kimiJSONNumberToEpochMs(json.RawMessage(`1736899200000.0`)); !ok || kimiFormatEpochMs(ms) != "2025-01-15T00:00:00.000Z" {
		t.Errorf("float ms failed: %d %v", ms, ok)
	}
	for _, bad := range []string{"-1", "999999999999999999", "-1.5", `"str"`, "true", "bad"} {
		if _, ok := kimiJSONNumberToEpochMs(json.RawMessage(bad)); ok {
			t.Errorf("expected rejection for %s", bad)
		}
	}
	if got := kimiParseStateTimestamp(json.RawMessage(`"1969-12-31T23:59:59Z"`)); got != "" {
		t.Errorf("expected empty for pre-epoch, got %q", got)
	}
	if got := kimiParseStateTimestamp(json.RawMessage(`"not-iso"`)); got != "" {
		t.Errorf("expected empty for invalid iso, got %q", got)
	}
	if got := kimiParseStateTimestamp(json.RawMessage(`true`)); got != "" {
		t.Errorf("expected empty for bool, got %q", got)
	}
	if _, ok := searchParseKimi(searchRootRecord{Type: "context.append_message", Message: json.RawMessage(`{"role":"user","content":""}`)}, 1); ok {
		t.Error("empty bare string should be skipped")
	}
	if _, ok := searchParseKimi(searchRootRecord{Type: "context.append_message", Message: json.RawMessage(`{"role":"user","content":123}`)}, 1); ok {
		t.Error("numeric content should be skipped")
	}

	tmp := t.TempDir()
	sessionDir := filepath.Join(tmp, "sessions", "wd_a", "session_s1")
	agentDir := filepath.Join(sessionDir, "agents", "main")
	if err := os.MkdirAll(agentDir, 0o755); err != nil {
		t.Fatal(err)
	}
	_ = os.MkdirAll(filepath.Join(sessionDir, "agents", "empty"), 0o755)
	_ = os.MkdirAll(filepath.Join(sessionDir, "agents", "broken"), 0o755)
	if err := os.Symlink("missing-wire.jsonl", filepath.Join(sessionDir, "agents", "broken", "wire.jsonl")); err != nil {
		t.Skipf("symlink unsupported: %v", err)
	}
	_ = os.WriteFile(filepath.Join(sessionDir, "agents", "stray.txt"), []byte("x"), 0o644)
	_ = os.WriteFile(filepath.Join(tmp, "sessions", "stray.txt"), []byte("x"), 0o644)
	_ = os.WriteFile(filepath.Join(tmp, "sessions", "wd_a", "stray.txt"), []byte("x"), 0o644)
	_ = os.MkdirAll(filepath.Join(tmp, "sessions", "wd_a", "other_dir"), 0o755)
	_ = os.WriteFile(filepath.Join(agentDir, "wire.jsonl"), []byte("{}\n"), 0o644)
	missingAgents := filepath.Join(tmp, "session_without_agents")
	if err := os.MkdirAll(missingAgents, 0o755); err != nil {
		t.Fatal(err)
	}
	index := `{"sessionId":"without-agents","sessionDir":` + strconv.Quote(missingAgents) + "}\n"
	_ = os.WriteFile(filepath.Join(tmp, "session_index.jsonl"), []byte(index), 0o644)

	files := searchDiscoverKimiFiles(transcriptRoot{Path: tmp, Format: transcriptFormatKimiCode}, nil, time.Time{}, nil, map[string]struct{}{})
	if len(files) != 1 || files[0].SessionID != "s1" {
		t.Fatalf("unexpected fallback discovery: %+v", files)
	}
	if got := searchDiscoverKimiFiles(transcriptRoot{Path: filepath.Join(tmp, "no-sessions"), Format: transcriptFormatKimiCode}, nil, time.Time{}, nil, map[string]struct{}{}); len(got) != 0 {
		t.Fatalf("expected empty for missing root, got %+v", got)
	}
}

func TestSearchKimiRelativeRootDeduplicatesAbsoluteIndex(t *testing.T) {
	tmp := t.TempDir()
	indexedDir := filepath.Join(tmp, "kimi", "sessions", "wd", "session_indexed")
	fallbackDir := filepath.Join(tmp, "kimi", "sessions", "wd", "session_fallback")
	for _, dir := range []string{indexedDir, fallbackDir} {
		agentDir := filepath.Join(dir, "agents", "main")
		if err := os.MkdirAll(agentDir, 0o755); err != nil {
			t.Fatal(err)
		}
		_ = os.WriteFile(filepath.Join(agentDir, "wire.jsonl"), []byte("{}\n"), 0o644)
	}
	index := `{"sessionId":"indexed-id","sessionDir":` + strconv.Quote(indexedDir) + "}\n"
	_ = os.WriteFile(filepath.Join(tmp, "kimi", "session_index.jsonl"), []byte(index), 0o644)

	t.Chdir(tmp)
	files := searchDiscoverKimiFiles(transcriptRoot{Path: "kimi", Format: transcriptFormatKimiCode}, nil, time.Time{}, nil, map[string]struct{}{})
	if len(files) != 2 || files[0].SessionID != "indexed-id" || files[0].HostRoot != "kimi" || files[1].SessionID != "fallback" || files[1].HostRoot != "kimi" || filepath.IsAbs(files[1].Path) {
		t.Fatalf("unexpected relative-root discovery: %+v", files)
	}
}

func TestSearchKimiRelativeRootAndSymlinkParentDedup(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX symlink-parent .. semantics")
	}
	tmp := t.TempDir()
	realSub := filepath.Join(tmp, "real", "sub")
	kimiSession := filepath.Join(tmp, "real", "kimi", "sessions", "wd", "session_k")
	_ = os.MkdirAll(realSub, 0o755)
	_ = os.MkdirAll(filepath.Join(kimiSession, "agents", "main"), 0o755)
	_ = os.WriteFile(filepath.Join(kimiSession, "agents", "main", "wire.jsonl"), []byte("{}\n"), 0o644)
	_ = os.WriteFile(filepath.Join(tmp, "real", "kimi", "session_index.jsonl"), []byte(`{"sessionId":"indexed-k","sessionDir":`+strconv.Quote(kimiSession)+"}\n"), 0o644)
	alias := filepath.Join(tmp, "alias")
	if err := os.Symlink(realSub, alias); err != nil {
		t.Skipf("symlink unsupported: %v", err)
	}

	t.Chdir(alias)
	t.Setenv("PWD", alias)
	relRoot := filepath.Join("..", "kimi")
	files := searchDiscoverKimiFiles(transcriptRoot{Path: relRoot, Format: transcriptFormatKimiCode}, nil, time.Time{}, nil, map[string]struct{}{})
	if len(files) != 1 || files[0].SessionID != "indexed-k" || files[0].HostRoot != relRoot {
		t.Fatalf("expected 1 deduplicated file from symlinked cwd, got %+v", files)
	}

	symRoot := filepath.Join(tmp, "sym")
	for _, sub := range []string{"session", filepath.Join("other", "session")} {
		agentDir := filepath.Join(symRoot, sub, "agents", "main")
		_ = os.MkdirAll(agentDir, 0o755)
		_ = os.WriteFile(filepath.Join(agentDir, "wire.jsonl"), []byte("{}\n"), 0o644)
	}
	_ = os.MkdirAll(filepath.Join(symRoot, "other", "child"), 0o755)
	if err := os.Symlink(filepath.Join("other", "child"), filepath.Join(symRoot, "link")); err != nil {
		t.Fatal(err)
	}
	sep := string(os.PathSeparator)
	symIndex := strings.Join([]string{
		`{"sessionId":"linked","sessionDir":` + strconv.Quote(symRoot+sep+"link"+sep+".."+sep+"session") + `}`,
		`{"sessionId":"direct","sessionDir":` + strconv.Quote(filepath.Join(symRoot, "session")) + `}`,
		`{"sessionId":"same","sessionDir":` + strconv.Quote(filepath.Join(symRoot, "other", "session")) + `}`,
	}, "\n") + "\n"
	_ = os.WriteFile(filepath.Join(symRoot, "session_index.jsonl"), []byte(symIndex), 0o644)
	symFiles := searchDiscoverKimiFiles(transcriptRoot{Path: symRoot, Format: transcriptFormatKimiCode}, nil, time.Time{}, nil, map[string]struct{}{})
	if len(symFiles) != 2 || symFiles[0].SessionID != "linked" || symFiles[1].SessionID != "direct" {
		t.Fatalf("expected 2 distinct symlink-parent files, got %+v", symFiles)
	}
}

func TestSearchKimiUncleanedSessionDirEmitsCleanFilePath(t *testing.T) {
	tmp := t.TempDir()
	kimiRoot := filepath.Join(tmp, "kimi")
	sessionDir := filepath.Join(kimiRoot, "sessions", "wd", "session_dirty")
	agentDir := filepath.Join(sessionDir, "agents", "main")
	if err := os.MkdirAll(agentDir, 0o755); err != nil {
		t.Fatal(err)
	}
	wirePath := filepath.Join(agentDir, "wire.jsonl")
	wireBody := `{"type":"context.append_message","timestamp":"2026-01-01T00:00:00Z","message":{"role":"user","content":"needle-token"}}` + "\n"
	if err := os.WriteFile(wirePath, []byte(wireBody), 0o644); err != nil {
		t.Fatal(err)
	}
	dirtySessionDir := filepath.ToSlash(kimiRoot) + "/./sessions//wd/session_dirty"
	index := `{"sessionId":"dirty-id","sessionDir":` + strconv.Quote(dirtySessionDir) + "}\n"
	if err := os.WriteFile(filepath.Join(kimiRoot, "session_index.jsonl"), []byte(index), 0o644); err != nil {
		t.Fatal(err)
	}

	files := searchDiscoverKimiFiles(transcriptRoot{Path: kimiRoot, Format: transcriptFormatKimiCode}, nil, time.Time{}, nil, map[string]struct{}{})
	if len(files) != 1 || files[0].SessionID != "dirty-id" {
		t.Fatalf("expected 1 discovered file, got %+v", files)
	}
	args := searchArgs{Role: "both", SnippetChars: 80}
	hits := searchProcessFile(files[0], args, newSearchMatcher(regexp.MustCompile("needle-token"), args))
	if len(hits) != 1 {
		t.Fatalf("expected 1 hit, got %+v", hits)
	}
	if hits[0].FilePath != wirePath {
		t.Fatalf("expected lexically cleaned FilePath %q, got %q", wirePath, hits[0].FilePath)
	}
}
