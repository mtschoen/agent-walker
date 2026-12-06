package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const longLineTurn = `{"timestamp":"2026-05-10T00:00:10Z","message":{"role":"assistant","id":"after-long","model":"claude-sonnet-4-6","usage":{"input_tokens":1000000}}}`

// writeLongLineTranscript writes a user line far over the old 4 MiB scanner
// cap followed by one in-window assistant turn worth 3.0 USD.
func writeLongLineTranscript(t *testing.T) string {
	t.Helper()
	content := strings.Repeat("A", 5*1024*1024)
	body := `{"timestamp":"2026-05-10T00:00:05Z","message":{"role":"user","content":"` + content + `"}}` + "\n" + longLineTurn + "\n"
	path := filepath.Join(t.TempDir(), "session.jsonl")
	if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestForEachTranscriptLineSplitsLines(t *testing.T) {
	path := filepath.Join(t.TempDir(), "lines.jsonl")
	if err := os.WriteFile(path, []byte("a\n\nb\r\nc"), 0o644); err != nil {
		t.Fatal(err)
	}
	var lines []string
	forEachTranscriptLine(path, func(line []byte) { lines = append(lines, string(line)) })
	if strings.Join(lines, "|") != "a||b\r|c" {
		t.Fatalf("lines = %q", lines)
	}
	visited := false
	forEachTranscriptLine(filepath.Join(t.TempDir(), "missing.jsonl"), func([]byte) { visited = true })
	if visited {
		t.Fatal("a missing file visited a line")
	}
}

func TestLongLineDoesNotEndTheWalk(t *testing.T) {
	path := writeLongLineTranscript(t)
	winStart, _ := parseISO8601("2026-05-10T00:00:00Z")

	if result := walkGroup([]string{path}, winStart, winStart); !almostEqual(result.window, 3.0) {
		t.Errorf("cost window = %v; want 3.0", result.window)
	}
	if records := walkGroupEvents([]string{path}, "slug", "session", winStart); len(records) != 1 {
		t.Errorf("events records = %d; want 1", len(records))
	}
	sparse := walkPaceHourlyGroup([]string{path}, paceHourlySettings{winStartUnix: winStart, buckets: 1})
	if len(sparse) != 1 || !almostEqual(sparse[0].cost, 3.0) {
		t.Errorf("pace-hourly buckets = %+v; want one 3.0 bucket", sparse)
	}
}

// TestInvalidUTF8LineIsSkipped: the invalid copy of id dup neither counts nor
// claims the id, so the valid copy after it (worth 3.0 USD) counts once.
func TestInvalidUTF8LineIsSkipped(t *testing.T) {
	turn := func(model string) string {
		return `{"timestamp":"2026-05-10T00:00:10Z","message":{"role":"assistant","id":"dup","model":"` + model + `","usage":{"input_tokens":1000000}}}`
	}
	body := turn("claude-opus-4-1\xff") + "\n" + turn("claude-sonnet-4-6") + "\n"
	path := filepath.Join(t.TempDir(), "session.jsonl")
	if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}
	winStart, _ := parseISO8601("2026-05-10T00:00:00Z")
	if result := walkGroup([]string{path}, winStart, winStart); !almostEqual(result.window, 3.0) {
		t.Fatalf("window = %v; want 3.0 from the valid line only", result.window)
	}
	var visited int
	forEachTranscriptLine(path, func([]byte) { visited++ })
	if visited != 1 {
		t.Fatalf("visited %d lines; want 1", visited)
	}
}
