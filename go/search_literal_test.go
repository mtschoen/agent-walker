package main

import (
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"

	"github.com/klauspost/compress/zstd"
)

// TestLiteralScannerAgreesWithRegex compares the byte scan with the regex it
// gates, in both case modes. It may only say yes where the regex says no for
// text holding a folding code point, which the scan passes through.
func TestLiteralScannerAgreesWithRegex(t *testing.T) {
	patterns := []string{"a", "k", "s", "lease", "use_lease_broker", "Broker", "x y", "9.1", "__", "zq"}
	texts := []string{
		"", "a", "A", "k", "\u212a", "\u017f", "lea\u017fe", "USE_LEASE_BROKER is on",
		"use_lease_broke", "se_lease_broker", "Broker \u2014 broker", "BROKER", "X Y and x  y",
		"version 9.1", "___", "quiz ZQ", "\xff lease \xfe",
	}
	for _, caseSensitive := range []bool{false, true} {
		for _, pattern := range patterns {
			flags := "(?i)"
			if caseSensitive {
				flags = ""
			}
			re := regexp.MustCompile(flags + regexp.QuoteMeta(pattern))
			scanner := newLiteralScanner(pattern, false, caseSensitive)
			for _, text := range texts {
				want := re.MatchString(text)
				passThrough := !caseSensitive && strings.ContainsAny(text, "\u212a\u017f")
				if got := scanner.mightMatch([]byte(text)); got != want && (want || !passThrough) {
					t.Errorf("pattern=%q text=%q caseSensitive=%t: scanner=%t regex=%t", pattern, text, caseSensitive, got, want)
				}
			}
		}
	}
}

func TestNewSearchPrefilterEligibility(t *testing.T) {
	ineligible := []searchArgs{
		{Pattern: ""},
		{Pattern: "a.c", Regex: true},
		{Pattern: "caf\u00e9"},
		{Pattern: `say "hi"`},
		{Pattern: `a\b`},
		{Pattern: "a\tb"},
		{Pattern: "a\x7fb"},
		{Pattern: "[1,2]", IncludeToolBlocks: true},
	}
	for _, args := range ineligible {
		if newSearchPrefilter(args) != nil {
			t.Errorf("pattern %q regex=%t tools=%t: want no prefilter", args.Pattern, args.Regex, args.IncludeToolBlocks)
		}
	}
	if newSearchPrefilter(searchArgs{Pattern: "[1,2]"}) == nil {
		t.Error("JSON punctuation is safe without --include-tool-blocks")
	}
}

func TestSearchPrefilterSeesEscapedSpellings(t *testing.T) {
	cases := []struct {
		pattern       string
		caseSensitive bool
		raw           string
		want          bool
	}{
		{"needle", false, "nothing here", false},
		{"a/b", false, `a\/b`, true},
		{"ab", false, `a\/b`, false},
		{"<tag>", false, `\u003ctag\u003e`, true},
		{"cat", false, `\u0043at`, true},
		{"cat", true, `\u0043at`, false},
		{"cat", true, `\u0063at`, true},
		{"cat", false, `\u001b[0m \u2014`, false},
		{"key", false, `\u212Aey`, true},
		{"set", false, `\u017Fet`, true},
		{"key", true, `\u212Aey`, false},
		{"cat", false, `\u212Aey \u017F`, false},
		{"cat", false, `\uZZZZ and \u00`, false},
		{"key", false, "\u212aey", true},
	}
	for _, testCase := range cases {
		prefilter := newSearchPrefilter(searchArgs{Pattern: testCase.pattern, CaseSensitive: testCase.caseSensitive})
		if got := prefilter.mightContain([]byte(testCase.raw)); got != testCase.want {
			t.Errorf("pattern=%q caseSensitive=%t raw=%q: got %t want %t", testCase.pattern, testCase.caseSensitive, testCase.raw, got, testCase.want)
		}
	}
}

func TestSearchScanFileHonorsPrefilter(t *testing.T) {
	encoder, err := zstd.NewWriter(nil)
	if err != nil {
		t.Fatal(err)
	}
	line := []byte(`{"type":"user","message":{"role":"user","content":"the needle"}}` + "\n")
	directory := t.TempDir()
	files := map[string][]byte{
		"plain.jsonl":         line,
		"packed.jsonl.zst":    encoder.EncodeAll(line, nil),
		"corrupt.jsonl.zst":   []byte("not zstd"),
		"directory.jsonl.zst": nil,
	}
	for name, content := range files {
		path := filepath.Join(directory, name)
		if content == nil {
			err = os.Mkdir(path, 0o755)
		} else {
			err = os.WriteFile(path, content, 0o644)
		}
		if err != nil {
			t.Fatal(err)
		}
	}
	scan := func(name, pattern string) int {
		prefilter := newSearchPrefilter(searchArgs{Pattern: pattern})
		return len(searchScanFile(filepath.Join(directory, name), transcriptFormatClaudeCode, false, false, prefilter))
	}
	if got := scan("packed.jsonl.zst", "NEEDLE"); got != 1 {
		t.Errorf("packed.jsonl.zst with a present pattern: %d messages, want 1", got)
	}
	if got := scan("packed.jsonl.zst", "haystack"); got != 0 {
		t.Errorf("packed.jsonl.zst with an absent pattern: %d messages, want 0", got)
	}
	// Plain transcripts stay on the streaming line reader so a huge file is not
	// buffered whole; the decoded-text scanner still filters them in searchProcessFile.
	for _, pattern := range []string{"NEEDLE", "haystack"} {
		if got := scan("plain.jsonl", pattern); got != 1 {
			t.Errorf("plain.jsonl with %q: %d messages, want 1 (streamed)", pattern, got)
		}
	}
	plainFile := searchFileInfo{Path: filepath.Join(directory, "plain.jsonl"), Format: transcriptFormatClaudeCode}
	for _, tc := range []struct {
		pattern string
		want    int
	}{{"NEEDLE", 1}, {"haystack", 0}} {
		args := searchArgs{Pattern: tc.pattern, Role: "both", SnippetChars: 200}
		matcher := newSearchMatcher(regexp.MustCompile("(?i)"+regexp.QuoteMeta(tc.pattern)), args)
		if got := len(searchProcessFile(plainFile, args, matcher)); got != tc.want {
			t.Errorf("plain.jsonl searchProcessFile(%q): %d hits, want %d", tc.pattern, got, tc.want)
		}
	}
	for _, name := range []string{"corrupt.jsonl.zst", "directory.jsonl.zst", "absent.jsonl.zst"} {
		if got := scan(name, "needle"); got != 0 {
			t.Errorf("%s: %d messages, want 0", name, got)
		}
	}
}

// TestLiteralScannerFindsMatchAtEveryOffset slides a match across the word
// boundaries of the eight-byte scan, and checks that near misses stay misses.
func TestLiteralScannerFindsMatchAtEveryOffset(t *testing.T) {
	for _, pattern := range []string{"q", "ab", "use_lease_broker", "9.1 {x}", "@`[{"} {
		scanner := newLiteralScanner(pattern, false, false)
		for offset := 0; offset < 40; offset++ {
			for _, trailing := range []int{0, 1, 7, 8, 9, 30} {
				before, after := strings.Repeat("-", offset), strings.Repeat("-", trailing)
				for _, spelling := range []string{pattern, strings.ToUpper(pattern)} {
					if !scanner.mightMatch([]byte(before + spelling + after)) {
						t.Fatalf("%q missed at offset %d with %d trailing bytes", spelling, offset, trailing)
					}
				}
				for index := range len(pattern) {
					// Flipping the case bit of a non-letter, or any other bit of
					// a letter, must not match.
					broken := []byte(before + pattern + after)
					flip := byte(0x20)
					if pattern[index] >= 'a' && pattern[index] <= 'z' {
						flip = 0x01
					}
					broken[offset+index] ^= flip
					if scanner.mightMatch(broken) {
						t.Fatalf("%q matched %q", pattern, broken)
					}
				}
			}
		}
	}
}
