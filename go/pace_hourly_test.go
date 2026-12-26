package main

import (
	"io"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
)

func TestPaceHourlyParseArguments(t *testing.T) {
	allFlags := parsePaceHourlyArguments([]string{
		"--win-start", "12.5", "--now", "99", "--pool", "gemini",
		"--projects-root", "p", "--extra-projects-root", "e",
		"--archive-root", "a", "--no-config",
	})
	if allFlags.errorMessage != "" || allFlags.winStartUnix != 12.5 || !allFlags.winStartSet ||
		allFlags.nowUnix != 99 || !allFlags.nowSet || allFlags.pool != "gemini" ||
		allFlags.projectsRoot != "p" || !allFlags.projectsRootExplicit ||
		len(allFlags.extraProjectsRoots) != 1 || allFlags.extraProjectsRoots[0] != "e" ||
		len(allFlags.archiveRoots) != 1 || allFlags.archiveRoots[0] != "a" || allFlags.readConfig {
		t.Fatalf("unexpected parsed args: %+v", allFlags)
	}

	pool3p := parsePaceHourlyArguments([]string{"--win-start", "0", "--pool", "3p"})
	if pool3p.errorMessage != "" || pool3p.pool != "3p" {
		t.Fatalf("expected --pool 3p, got %+v", pool3p)
	}

	versionArg := parsePaceHourlyArguments([]string{"--version"})
	if !versionArg.showVersion || versionArg.errorMessage != "" {
		t.Fatalf("expected --version, got %+v", versionArg)
	}

	errorCases := []struct {
		name      string
		args      []string
		substring string
	}{
		{"missing-win-start", nil, "--win-start"},
		{"win-start-no-value", []string{"--win-start"}, "needs a value"},
		{"now-no-value", []string{"--win-start", "0", "--now"}, "needs a value"},
		{"pool-no-value", []string{"--win-start", "0", "--pool"}, "needs a value"},
		{"projects-root-no-value", []string{"--win-start", "0", "--projects-root"}, "needs a value"},
		{"extra-root-no-value", []string{"--win-start", "0", "--extra-projects-root"}, "needs a value"},
		{"archive-root-no-value", []string{"--win-start", "0", "--archive-root"}, "needs a value"},
		{"invalid-win-start", []string{"--win-start", "x"}, "--win-start"},
		{"nan-win-start", []string{"--win-start", "nan"}, "--win-start"},
		{"invalid-now", []string{"--win-start", "0", "--now", "x"}, "--now"},
		{"hex-win-start", []string{"--win-start", "0x10"}, "--win-start"},
		{"hex-float-win-start", []string{"--win-start", "0x1p3"}, "--win-start"},
		{"underscore-now", []string{"--win-start", "0", "--now", "1_0"}, "--now"},
		{"padded-win-start", []string{"--win-start", " 10"}, "--win-start"},
		{"inf-now", []string{"--win-start", "0", "--now", "inf"}, "--now"},
		{"unknown-pool", []string{"--win-start", "0", "--pool", "banana"}, "--pool"},
		{"rejects-period", []string{"--win-start", "0", "--period", "5"}, "unknown flag"},
	}
	for _, testCase := range errorCases {
		t.Run(testCase.name, func(t *testing.T) {
			got := parsePaceHourlyArguments(testCase.args)
			if !strings.Contains(got.errorMessage, testCase.substring) {
				t.Fatalf("parsePaceHourlyArguments(%v) error = %q; want substring %q",
					testCase.args, got.errorMessage, testCase.substring)
			}
		})
	}
}

func TestPaceHourlyBucketsAndOutput(t *testing.T) {
	if count, ok := paceHourlyBucketCount(0, 7199); !ok || count != 2 {
		t.Fatalf("paceHourlyBucketCount(0, 7199) = (%d, %v); want (2, true)", count, ok)
	}
	if count, ok := paceHourlyBucketCount(0, 7200); !ok || count != 3 {
		t.Fatalf("paceHourlyBucketCount(0, 7200) = (%d, %v); want (3, true)", count, ok)
	}
	if count, ok := paceHourlyBucketCount(100, 50); !ok || count != 1 {
		t.Fatalf("paceHourlyBucketCount(100, 50) = (%d, %v); want (1, true)", count, ok)
	}
	if count, ok := paceHourlyBucketCount(0, 3600.0*999999); !ok || count != 1_000_000 {
		t.Fatalf("paceHourlyBucketCount(max) = (%d, %v); want (1000000, true)", count, ok)
	}
	if _, ok := paceHourlyBucketCount(0, 3600.0*1_000_000); ok {
		t.Fatal("expected paceHourlyBucketCount above 1000000 to fail")
	}

	hourly := make([]float64, 3)
	mergeSparseBuckets(hourly, []sparseBucket{{index: 0, cost: 1.5}, {index: 2, cost: 0.25}})
	mergeSparseBuckets(hourly, []sparseBucket{{index: 2, cost: 0.25}})
	if !almostEqual(hourly[0], 1.5) || !almostEqual(hourly[1], 0.0) || !almostEqual(hourly[2], 0.5) {
		t.Fatalf("unexpected merged buckets: %v", hourly)
	}

	fractional := formatPaceHourlyOutput([]float64{0.0}, 1780000000.123456, 0, 0, 0)
	if !strings.Contains(fractional, `"win_start":1780000000.123456,`) {
		t.Fatalf("win_start fractional round-trip missing in %q", fractional)
	}

	formatted := formatPaceHourlyOutput([]float64{0.0, 1.25}, 1780000000, 3, 2, 7)
	want := "{\"hourly\":[0.000000,1.250000],\"win_start\":1780000000,\"buckets\":2,\"files_walked\":3,\"groups\":2,\"elapsed_ms\":7}\n"
	if formatted != want {
		t.Fatalf("formatPaceHourlyOutput = %q; want %q", formatted, want)
	}
}

func paceClaudeLine(timestamp, messageID, model string, inputTokens int) string {
	line := `{"timestamp":"` + timestamp + `","message":{"role":"assistant"`
	if messageID != "" {
		line += `,"id":"` + messageID + `"`
	}
	if model != "" {
		line += `,"model":"` + model + `"`
	}
	return line + `,"usage":{"input_tokens":` + strconv.Itoa(inputTokens) + `}}}` + "\n"
}

func pacePlannerLine(timestamp, model string, inputTokens int) string {
	line := `{"type":"PLANNER_RESPONSE","created_at":"` + timestamp + `","input_tokens":` + strconv.Itoa(inputTokens)
	if model != "" {
		line += `,"model":"` + model + `"`
	}
	return line + "}\n"
}

func TestPaceHourlyWalkAndRun(t *testing.T) {
	winStart, ok := parseISO8601("2026-05-10T00:00:00Z")
	if !ok {
		t.Fatal("failed to parse test winStart")
	}
	root := t.TempDir()
	mustWrite := func(relPath, content string) string {
		full := filepath.Join(root, relPath)
		if err := os.MkdirAll(filepath.Dir(full), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(full, []byte(content), 0o644); err != nil {
			t.Fatal(err)
		}
		return full
	}

	first := mustWrite(filepath.Join("proj", "a.jsonl"),
		paceClaudeLine("2026-05-10T00:10:00Z", "m1", "claude-opus-5-5", 1_000_000)+
			"not json\n\n"+
			paceClaudeLine("2026-05-10T01:10:00Z", "", "", 1_000_000)+
			paceClaudeLine("2026-05-09T23:00:00Z", "early", "claude-opus-5-5", 5)+
			paceClaudeLine("2026-05-10T00:20:00Z", "m1", "claude-opus-5-5", 9)+
			paceClaudeLine("", "no-time", "claude-opus-5-5", 5)+
			paceClaudeLine("2026-05-10T09:00:00Z", "late", "claude-opus-5-5", 5)+
			"{\"message\":{\"role\":\"user\"}}\n[1]\n")
	second := mustWrite(filepath.Join("proj", "b.jsonl"),
		paceClaudeLine("2026-05-10T00:30:00Z", "m1", "claude-opus-5-5", 9)+
			paceClaudeLine("2026-05-10T00:40:00Z", "", "", 1_000_000))

	settings := paceHourlySettings{winStartUnix: winStart, buckets: 3}
	all := walkPaceHourlyGroup([]string{first, second, filepath.Join(root, "gone.jsonl")}, settings)
	if len(all) != 2 || all[0].index != 0 || all[1].index != 1 ||
		!almostEqual(all[0].cost, 7.0) || !almostEqual(all[1].cost, 4.0) {
		t.Fatalf("unexpected group walk sparse buckets: %+v", all)
	}

	poisoned := mustWrite(filepath.Join("poison", "c.jsonl"),
		paceClaudeLine("", "dup", "claude-opus-5-5", 9)+
			paceClaudeLine("2026-05-10T00:05:00Z", "dup", "claude-opus-5-5", 1_000_000))
	poisonResult := walkPaceHourlyGroup([]string{poisoned}, settings)
	if len(poisonResult) != 1 || !almostEqual(poisonResult[0].cost, 4.0) {
		t.Fatalf("invalid copy poisoned valid message id: %+v", poisonResult)
	}

	overflow := mustWrite(filepath.Join("overflow", "d.jsonl"),
		paceClaudeLine("2026-05-10T05:00:00Z", "", "claude-opus-5-5", 9)+
			paceClaudeLine("2026-05-10T00:05:00Z", "", "", 1_000_000))
	overflowResult := walkPaceHourlyGroup([]string{overflow}, settings)
	if len(overflowResult) != 1 || !almostEqual(overflowResult[0].cost, 4.0) {
		t.Fatalf("out-of-range turn should still feed model carry: %+v", overflowResult)
	}

	pooled := mustWrite(filepath.Join("antigravity", "e.jsonl"),
		pacePlannerLine("2026-05-10T00:05:00Z", "gemini-3-pro", 1_000_000)+
			pacePlannerLine("2026-05-10T00:06:00Z", "", 1_000_000)+
			pacePlannerLine("2026-05-10T01:05:00Z", "claude-opus-5-5", 1_000_000)+
			paceClaudeLine("2026-05-10T02:05:00Z", "", "gemini-3-pro", 1_000_000))

	settings.pool = "gemini"
	gemini := walkPaceHourlyGroup([]string{pooled}, settings)
	if len(gemini) != 1 || gemini[0].index != 0 || !almostEqual(gemini[0].cost, 6.0) {
		t.Fatalf("unexpected --pool gemini result: %+v", gemini)
	}
	settings.pool = "3p"
	thirdParty := walkPaceHourlyGroup([]string{pooled}, settings)
	if len(thirdParty) != 1 || thirdParty[0].index != 1 || !almostEqual(thirdParty[0].cost, 4.0) {
		t.Fatalf("unexpected --pool 3p result: %+v", thirdParty)
	}
	settings.pool = ""
	if unpooled := walkPaceHourlyGroup([]string{pooled}, settings); len(unpooled) != 3 {
		t.Fatalf("without --pool expected 3 buckets, got %+v", unpooled)
	}

	crlfLine := strings.TrimSuffix(paceClaudeLine("2026-05-10T00:05:00Z", "", "claude-opus-5-5", 1_000_000), "\n") + "\r\n"
	crlfFile := mustWrite(filepath.Join("crlf", "f.jsonl"),
		crlfLine+
			paceClaudeLine("not-a-time", "bad", "claude-opus-5-5", 9)+
			paceClaudeLine("2026-05-09T23:00:00Z", "twin", "claude-opus-5-5", 9)+
			paceClaudeLine("2026-05-10T00:06:00Z", "twin", "claude-opus-5-5", 1_000_000))
	crlfResult := walkPaceHourlyGroup([]string{crlfFile}, settings)
	if len(crlfResult) != 1 || !almostEqual(crlfResult[0].cost, 8.0) {
		t.Fatalf("unexpected CRLF / out-of-window twin result: %+v", crlfResult)
	}

	winArg := strconv.FormatInt(int64(winStart), 10)
	nowArg := strconv.FormatInt(int64(winStart)+7200, 10)
	var exitCode int
	written := captureStdout(t, func() {
		exitCode = runPaceHourly([]string{"--win-start", winArg, "--now", nowArg, "--projects-root", root, "--no-config"})
	})
	if exitCode != 0 {
		t.Fatalf("runPaceHourly(valid) = %d; want 0", exitCode)
	}
	// Six one-file groups (proj/a, proj/b, poison, overflow, antigravity/e,
	// crlf), each walked on its own, so proj/b keeps its own m1 and model.
	wantPrefix := `{"hourly":[30.000036,8.000000,3.000000],"win_start":` + winArg +
		`,"buckets":3,"files_walked":6,"groups":6,"elapsed_ms":`
	if !strings.HasPrefix(written, wantPrefix) || !strings.HasSuffix(written, "}\n") {
		t.Fatalf("runPaceHourly(valid) wrote %q; want prefix %q", written, wantPrefix)
	}
	if exitCode := runPaceHourly([]string{"--version"}); exitCode != 0 {
		t.Fatalf("runPaceHourly(--version) = %d; want 0", exitCode)
	}
	if exitCode := runPaceHourly([]string{"--no-config"}); exitCode != 2 {
		t.Fatalf("runPaceHourly(missing --win-start) = %d; want 2", exitCode)
	}
	if exitCode := runPaceHourly([]string{"--win-start", "0", "--now", "1e15", "--no-config"}); exitCode != 2 {
		t.Fatalf("runPaceHourly(bucket overflow) = %d; want 2", exitCode)
	}

	fakeHome := t.TempDir()
	t.Setenv("HOME", fakeHome)
	t.Setenv("USERPROFILE", fakeHome)
	// 2100-01-01: a window start after any run's "now" yields one bucket
	// without reading the clock here.
	if exitCode := runPaceHourly([]string{"--win-start", "4102444800", "--no-config"}); exitCode != 0 {
		t.Fatalf("runPaceHourly(default root and omitted --now) = %d; want 0", exitCode)
	}
}

// captureStdout returns what run writes to os.Stdout.
func captureStdout(t *testing.T, run func()) string {
	t.Helper()
	reader, writer, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	original := os.Stdout
	os.Stdout = writer
	defer func() { os.Stdout = original }()
	captured := make(chan string)
	go func() {
		content, _ := io.ReadAll(reader)
		captured <- string(content)
	}()
	run()
	if err := writer.Close(); err != nil {
		t.Fatal(err)
	}
	return <-captured
}

func TestParseFiniteFloat(t *testing.T) {
	for _, rejected := range []string{"1e400", "-1e400", "", "1.2.3", "12abc", "+-1"} {
		if value, ok := parseFiniteFloat(rejected); ok {
			t.Errorf("parseFiniteFloat(%q) = %v; want rejection", rejected, value)
		}
	}
	for raw, want := range map[string]float64{"12.5": 12.5, "-3": -3, "1e3": 1000, ".5": 0.5} {
		if value, ok := parseFiniteFloat(raw); !ok || value != want {
			t.Errorf("parseFiniteFloat(%q) = (%v, %v); want (%v, true)", raw, value, ok, want)
		}
	}
}
