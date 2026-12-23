package main

import (
	"io"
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

// generatedLines serves count lines of lineBytes 'x' bytes plus '\n', built on
// demand, and records how many bytes the line iterator has pulled so far.
type generatedLines struct {
	lineBytes int
	remaining int
	offset    int
	pulled    int
}

func (source *generatedLines) Read(buffer []byte) (int, error) {
	written := 0
	for written < len(buffer) && source.remaining > 0 {
		if source.offset == source.lineBytes {
			buffer[written] = '\n'
			source.offset = 0
			source.remaining--
		} else {
			buffer[written] = 'x'
			source.offset++
		}
		written++
	}
	source.pulled += written
	if written == 0 {
		return 0, io.EOF
	}
	return written, nil
}

// TestForEachLineStreams pins the memory bound: at every visit the iterator
// has read at most one buffer beyond the lines it has already handed out, so
// a transcript many buffers long is never held whole.
func TestForEachLineStreams(t *testing.T) {
	source := &generatedLines{lineBytes: 1000, remaining: 8 * transcriptReadBufferBytes / 1001}
	total := source.remaining
	consumed, visited := 0, 0
	forEachLine(source, func(line []byte) {
		consumed += len(line) + 1
		visited++
		if readAhead := source.pulled - consumed; readAhead > transcriptReadBufferBytes {
			t.Fatalf("line %d: read %d bytes ahead of the visited lines", visited, readAhead)
		}
	})
	if visited != total {
		t.Fatalf("visited %d lines; want %d", visited, total)
	}
}

// TestForEachLineAssemblesLongLines: lines longer than the read buffer arrive
// whole, with or without a trailing newline, and do not leak into the next.
func TestForEachLineAssemblesLongLines(t *testing.T) {
	long := strings.Repeat("L", 3*transcriptReadBufferBytes+7)
	var lines []string
	forEachLine(strings.NewReader(long+"\nshort\n"+long), func(line []byte) {
		lines = append(lines, string(line))
	})
	if len(lines) != 3 || lines[0] != long || lines[1] != "short" || lines[2] != long {
		t.Fatalf("got %d lines with lengths %v", len(lines), lineLengths(lines))
	}
}

func lineLengths(lines []string) []int {
	lengths := make([]int, len(lines))
	for index, line := range lines {
		lengths[index] = len(line)
	}
	return lengths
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

// TestForEachTranscriptRawLineKeepsEveryLine: search and beacons read through
// the unfiltered walk, so a line that is not valid UTF-8 still reaches them.
func TestForEachTranscriptRawLineKeepsEveryLine(t *testing.T) {
	path := filepath.Join(t.TempDir(), "lines.jsonl")
	if err := os.WriteFile(path, []byte("a\xff\nb"), 0o644); err != nil {
		t.Fatal(err)
	}
	var lines []string
	forEachTranscriptRawLine(path, func(line []byte) { lines = append(lines, string(line)) })
	if strings.Join(lines, "|") != "a\xff|b" {
		t.Fatalf("lines = %q", lines)
	}
	visited := false
	forEachTranscriptRawLine(filepath.Join(t.TempDir(), "missing.jsonl"), func([]byte) { visited = true })
	if visited {
		t.Fatal("a missing file visited a line")
	}
}
