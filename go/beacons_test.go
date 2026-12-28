// Unit tests for beacons.go covering local-only branches: arg-parse errors,
// IO failure paths in findLatestInPath / collectSessionEventsInPath /
// discoverHistoryGroups, helper-function edges (extractText, biasFactor).
package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"github.com/klauspost/compress/zstd"
)

// TestFirstNonSpaceByte covers leading-whitespace skip + empty payload.
func TestFirstNonSpaceByte(t *testing.T) {
	cases := []struct {
		in   string
		want byte
	}{
		{"", 0},
		{"   \t\n\r", 0},
		{"  {", '{'},
		{"[1,2]", '['},
	}
	for _, c := range cases {
		if got := firstNonSpaceByte(json.RawMessage(c.in)); got != c.want {
			t.Errorf("firstNonSpaceByte(%q) = %v; want %v", c.in, got, c.want)
		}
	}
}

// TestExtractTextBareStringReturnsEmpty — array-only behavior.
func TestExtractTextBareString(t *testing.T) {
	if got := extractText(json.RawMessage(`"plain"`)); got != "" {
		t.Errorf("extractText(bare string) = %q; want \"\"", got)
	}
}

// TestExtractTextHandlesMalformedJSON — sonic.Unmarshal err branch.
func TestExtractTextMalformedJSON(t *testing.T) {
	if got := extractText(json.RawMessage(`[broken`)); got != "" {
		t.Errorf("extractText(broken) = %q; want \"\"", got)
	}
}

// TestExtractTextConcatenatesTextBlocks.
func TestExtractTextConcatenatesTextBlocks(t *testing.T) {
	in := json.RawMessage(`[{"type":"text","text":"hello"},{"type":"image"},{"type":"text","text":"world"}]`)
	if got := extractText(in); got != "hello\nworld" {
		t.Errorf("extractText = %q; want %q", got, "hello\nworld")
	}
}

// TestUserContentIsToolResult — covers all three branches.
func TestUserContentIsToolResult(t *testing.T) {
	if userContentIsToolResult(json.RawMessage(`"bare"`)) {
		t.Error("bare string content should not be tool_result")
	}
	if userContentIsToolResult(json.RawMessage(`[malformed`)) {
		t.Error("malformed JSON should not be tool_result")
	}
	if !userContentIsToolResult(json.RawMessage(`[{"type":"tool_result"}]`)) {
		t.Error("array with tool_result should be detected")
	}
	if userContentIsToolResult(json.RawMessage(`[{"type":"text"}]`)) {
		t.Error("array without tool_result should be false")
	}
}

// TestRawBeaconToBeacon — required-field rejection + accepted shape.
func TestRawBeaconToBeacon(t *testing.T) {
	missingSummary := rawBeacon{}
	if _, ok := missingSummary.toBeacon(); ok {
		t.Error("missing required fields should reject")
	}
	kind, eta, summary := "report", 30.0, "doing things"
	rb := rawBeacon{Kind: &kind, EtaSeconds: &eta, Summary: &summary}
	b, ok := rb.toBeacon()
	if !ok || b.Kind != "report" || b.EtaSeconds != 30.0 || b.Summary != "doing things" {
		t.Fatalf("toBeacon = (%+v,%v); want valid", b, ok)
	}
}

// TestFindLatestInPathOpenError — covers os.Open err branch (line 146).
func TestFindLatestInPathOpenError(t *testing.T) {
	if _, ok := findLatestInPath("/no/such/file.jsonl"); ok {
		t.Error("missing file should return ok=false")
	}
}

// TestFindLatestInPathHappyAndSkips constructs a transcript with the full
// skip-ladder (blank/malformed/missing message/missing-content/bad-ts) plus
// two valid beacons; the higher-ts one must win.
func TestFindLatestInPathHappyAndSkips(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "session.jsonl")
	body := "\n" +
		"{garbage\n" +
		"{}\n" +
		`{"timestamp":"2025-01-01T00:00:00Z","message":{"role":"user","content":[]}}` + "\n" +
		`{"timestamp":"2025-01-01T00:00:01Z","message":{"role":"assistant"}}` + "\n" +
		`{"timestamp":"garbage","message":{"role":"assistant","content":[{"type":"text","text":"x"}]}}` + "\n" +
		`{"timestamp":"2025-01-02T00:00:00Z","message":{"role":"assistant","content":[{"type":"text","text":"<progress-beacon>{\"kind\":\"report\",\"eta_seconds\":5,\"summary\":\"first\"}</progress-beacon>"}]}}` + "\n" +
		`{"timestamp":"2025-01-03T00:00:00Z","message":{"role":"assistant","content":[{"type":"text","text":"<progress-beacon>{\"kind\":\"report\",\"eta_seconds\":7,\"summary\":\"latest\"}</progress-beacon>"}]}}` + "\n"
	if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}
	got, ok := findLatestInPath(path)
	if !ok {
		t.Fatal("expected a beacon")
	}
	if got.beacon.Summary != "latest" {
		t.Errorf("expected highest-ts beacon, got %q", got.beacon.Summary)
	}
}

// TestCollectSessionEventsOpenError — covers os.Open err branch.
func TestCollectSessionEventsOpenError(t *testing.T) {
	se := collectSessionEventsInPath("/no/such/file.jsonl")
	if len(se.beacons) != 0 || len(se.events) != 0 {
		t.Errorf("missing file should yield empty result; got %+v", se)
	}
}

// TestCollectSessionEventsClassifiesUsers — real user vs tool_result user.
func TestCollectSessionEventsClassifiesUsers(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "session.jsonl")
	body := `{"type":"user","timestamp":"2025-01-01T00:00:00Z","message":{"role":"user","content":[{"type":"text","text":"hi"}]}}` + "\n" +
		`{"type":"user","timestamp":"2025-01-01T00:00:01Z","message":{"role":"user","content":[{"type":"tool_result"}]}}` + "\n" +
		`{"timestamp":"2025-01-01T00:00:02Z","message":{"role":"assistant","content":[{"type":"text","text":"<progress-beacon>{\"kind\":\"begin\",\"eta_seconds\":1,\"summary\":\"x\"}</progress-beacon>"}]}}` + "\n"
	if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}
	se := collectSessionEventsInPath(path)
	if len(se.beacons) != 1 {
		t.Errorf("expected 1 beacon, got %d", len(se.beacons))
	}
	if len(se.events) != 3 {
		t.Fatalf("expected 3 events, got %d", len(se.events))
	}
	if !se.events[0].isRealUser {
		t.Error("first event should be real user")
	}
	if se.events[1].isRealUser {
		t.Error("tool_result event should NOT be real user")
	}
}

// TestComputeIdleInWindow covers all branches.
func TestComputeIdleInWindow(t *testing.T) {
	// < 2 events → zero.
	if got := computeIdleInWindow(nil, 0, 100); got != 0 {
		t.Errorf("empty events idle = %v; want 0", got)
	}
	// Only non-user gap → zero.
	events := []event{{timestamp: 10}, {timestamp: 20}}
	if got := computeIdleInWindow(events, 0, 100); got != 0 {
		t.Errorf("non-user gap idle = %v; want 0", got)
	}
	// Clip gap to window.
	events2 := []event{{timestamp: 10}, {timestamp: 50, isRealUser: true}}
	got := computeIdleInWindow(events2, 20, 40)
	if got < 19.99 || got > 20.01 {
		t.Errorf("clipped idle = %v; want ~20", got)
	}
	// Window entirely outside the gap → zero.
	events3 := []event{{timestamp: 10}, {timestamp: 50, isRealUser: true}}
	if got := computeIdleInWindow(events3, 100, 200); got != 0 {
		t.Errorf("outside-window idle = %v; want 0", got)
	}
}

// TestBiasFactor covers empty, all-nonpositive, odd-count, even-count.
func TestBiasFactor(t *testing.T) {
	if _, ok := biasFactor(nil); ok {
		t.Error("empty pairs should return ok=false")
	}
	allBad := []historyPair{{beginEta: 0, activeElapsed: 5}, {beginEta: -1, activeElapsed: 3}}
	if _, ok := biasFactor(allBad); ok {
		t.Error("all-nonpositive should return ok=false")
	}
	odd := []historyPair{
		{beginEta: 10, activeElapsed: 5},
		{beginEta: 10, activeElapsed: 10},
		{beginEta: 10, activeElapsed: 20},
	}
	got, ok := biasFactor(odd)
	if !ok || got != 1.0 {
		t.Errorf("odd-count bias = (%v,%v); want (1.0,true)", got, ok)
	}
	even := []historyPair{
		{beginEta: 10, activeElapsed: 5},
		{beginEta: 10, activeElapsed: 10},
		{beginEta: 10, activeElapsed: 20},
		{beginEta: 10, activeElapsed: 40},
	}
	got, ok = biasFactor(even)
	if !ok || got < 1.49 || got > 1.51 {
		t.Errorf("even-count bias = (%v,%v); want ~1.5", got, ok)
	}
}

// TestParseLatestArgumentsErrors covers missing-flag-value / unknown / etc.
func TestParseLatestArgumentsErrors(t *testing.T) {
	// Missing required --session-id.
	if _, err := parseLatestArguments(nil); err == nil {
		t.Error("missing session-id should error")
	}
	// Flag value missing.
	for _, flag := range []string{"--session-id", "--projects-root", "--extra-projects-root", "--now"} {
		if _, err := parseLatestArguments([]string{flag}); err == nil {
			t.Errorf("%s without value should error", flag)
		}
	}
	// Bad --now value.
	if _, err := parseLatestArguments([]string{"--session-id", "x", "--now", "notnum"}); err == nil {
		t.Error("bad --now value should error")
	}
	// Unknown flag.
	if _, err := parseLatestArguments([]string{"--session-id", "x", "--bogus"}); err == nil {
		t.Error("unknown flag should error")
	}
}

func TestParseLatestArgumentsHappy(t *testing.T) {
	a, err := parseLatestArguments([]string{
		"--session-id", "abc",
		"--projects-root", "/tmp/p",
		"--extra-projects-root", "/tmp/q",
		"--no-config",
		"--now", "100.5",
	})
	if err != nil {
		t.Fatal(err)
	}
	if a.sessionID != "abc" || a.projectsRoot != "/tmp/p" {
		t.Errorf("unexpected parsed args: %+v", a)
	}
}

func TestParseHistoryArgumentsErrors(t *testing.T) {
	if _, err := parseHistoryArguments(nil); err == nil {
		t.Error("missing --period should error")
	}
	for _, flag := range []string{"--period", "--win-start", "--projects-root", "--extra-projects-root", "--now"} {
		if _, err := parseHistoryArguments([]string{flag}); err == nil {
			t.Errorf("%s without value should error", flag)
		}
	}
	if _, err := parseHistoryArguments([]string{"--period", "60", "--win-start", "no"}); err == nil {
		t.Error("bad --win-start should error")
	}
	if _, err := parseHistoryArguments([]string{"--period", "60", "--bogus"}); err == nil {
		t.Error("unknown flag should error")
	}
}

func TestParseHistoryArgumentsHappy(t *testing.T) {
	a, err := parseHistoryArguments([]string{
		"--period", "60", "--win-start", "10",
		"--projects-root", "/tmp/p",
		"--extra-projects-root", "/tmp/q",
		"--no-config",
		"--now", "99.0",
	})
	if err != nil {
		t.Fatal(err)
	}
	if a.periodSeconds != 60 || a.winStartUnix != 10 {
		t.Errorf("unexpected parsed history args: %+v", a)
	}
}

// TestDiscoverHistoryGroups exercises both parent + subagent layouts.
func TestDiscoverHistoryGroups(t *testing.T) {
	root := t.TempDir()
	slug := filepath.Join(root, "slug")
	if err := os.MkdirAll(slug, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(slug, "sid-1.jsonl"), []byte(""), 0o644); err != nil {
		t.Fatal(err)
	}
	subDir := filepath.Join(slug, "sid-2", "subagents")
	if err := os.MkdirAll(subDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(subDir, "agent-a.jsonl"), []byte(""), 0o644); err != nil {
		t.Fatal(err)
	}
	groups := discoverHistoryGroups([]resolvedRoot{{Path: root}})
	if len(groups) != 2 {
		t.Fatalf("expected 2 groups, got %d (%v)", len(groups), groups)
	}
}

// TestDiscoverHistoryGroupsMissingRoot — readdir-err branches.
func TestDiscoverHistoryGroupsMissingRoot(t *testing.T) {
	groups := discoverHistoryGroups([]resolvedRoot{{Path: "/no/such/root"}})
	if len(groups) != 0 {
		t.Errorf("expected empty result for missing root, got %v", groups)
	}
}

// TestOSSpecificDiscoverLatestPathsUnreadableRoot verifies that an unreadable root dir
// is silently skipped and returns no paths.
func TestOSSpecificDiscoverLatestPathsUnreadableRoot(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("chmod 000 not supported on Windows")
	}
	if os.Geteuid() == 0 {
		t.Skip("chmod 000 ineffective for root")
	}
	root := t.TempDir()
	if err := os.Chmod(root, 0o000); err != nil {
		t.Fatal(err)
	}
	defer os.Chmod(root, 0o755) //nolint — best effort cleanup
	paths := discoverLatestPaths([]resolvedRoot{{Path: root}}, "some-session-id")
	if len(paths) != 0 {
		t.Fatalf("expected 0 paths from unreadable root, got %d", len(paths))
	}
}

// TestOSSpecificDiscoverLatestPathsUnreadableSlugDir verifies that an unreadable slug
// dir inside a readable root is silently skipped.
func TestOSSpecificDiscoverLatestPathsUnreadableSlugDir(t *testing.T) {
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
	paths := discoverLatestPaths([]resolvedRoot{{Path: root}}, "some-session-id")
	if len(paths) != 0 {
		t.Fatalf("expected 0 paths with unreadable slug dir, got %d", len(paths))
	}
}

// TestOSSpecificDiscoverHistoryGroupsUnreadableSlugDir verifies that an unreadable slug
// directory is silently skipped during history group discovery.
func TestOSSpecificDiscoverHistoryGroupsUnreadableSlugDir(t *testing.T) {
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
	groups := discoverHistoryGroups([]resolvedRoot{{Path: root}})
	if len(groups) != 0 {
		t.Fatalf("expected 0 groups with unreadable slug dir, got %d", len(groups))
	}
}

// TestRunBeaconsLatestDefaultRoot exercises the default-root fallback path:
// runBeaconsLatest is called WITHOUT --projects-root, so it falls back to
// defaultProjectsRoot() derived from the HOME env var.
func TestRunBeaconsLatestDefaultRoot(t *testing.T) {
	tempDir := t.TempDir()
	// Point HOME at a temp dir so defaultProjectsRoot() resolves to a known
	// path. Create the .claude/projects subtree so the walk doesn't error.
	projectsDir := filepath.Join(tempDir, ".claude", "projects")
	if err := os.MkdirAll(projectsDir, 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("HOME", tempDir)
	t.Setenv("USERPROFILE", tempDir)
	// Call runBeaconsLatest without --projects-root. The session won't be
	// found (empty tree), but the fallback path is exercised.
	// runBeaconsLatest prints to stdout (null result); it does not os.Exit on
	// this path.
	runBeaconsLatest([]string{"--session-id", "nope", "--now", "1000"})
}

// TestRunBeaconsHistoryDefaultRoot exercises the default-root fallback path:
// runBeaconsHistory is called WITHOUT --projects-root.
func TestRunBeaconsHistoryDefaultRoot(t *testing.T) {
	tempDir := t.TempDir()
	projectsDir := filepath.Join(tempDir, ".claude", "projects")
	if err := os.MkdirAll(projectsDir, 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("HOME", tempDir)
	t.Setenv("USERPROFILE", tempDir)
	// Call runBeaconsHistory without --projects-root. Empty tree means no
	// pairs found; function completes normally.
	runBeaconsHistory([]string{"--period", "3600", "--now", "1000"})
}

// TestFormatFloat — covers the integer-shortcut + decimal path.
func TestFormatFloat(t *testing.T) {
	if got := formatFloat(0); got != "0" {
		t.Errorf("formatFloat(0) = %q; want 0", got)
	}
	if got := formatFloat(1); got != "1" {
		t.Errorf("formatFloat(1) = %q; want 1", got)
	}
	if got := formatFloat(1.5); got != "1.5" {
		t.Errorf("formatFloat(1.5) = %q; want 1.5", got)
	}
}

func makeTestBeaconLine(ts, kind string, eta *float64, summary string) string {
	var b string
	if eta != nil {
		b = fmt.Sprintf(`{"kind":%q,"eta_seconds":%v,"summary":%q}`, kind, *eta, summary)
	} else {
		b = fmt.Sprintf(`{"kind":%q,"summary":%q}`, kind, summary)
	}
	esc, _ := json.Marshal("<progress-beacon>" + b + "</progress-beacon>")
	return fmt.Sprintf(`{"timestamp":%q,"message":{"role":"assistant","content":[{"type":"text","text":%s}]}}`, ts, string(esc))
}

func mustEncodeZstd(t *testing.T, data []byte) []byte {
	t.Helper()
	enc, err := zstd.NewWriter(nil)
	if err != nil {
		t.Fatal(err)
	}
	encoded := enc.EncodeAll(data, nil)
	if err := enc.Close(); err != nil {
		t.Fatal(err)
	}
	return encoded
}

type failingReaderAt struct{}

func (failingReaderAt) ReadAt([]byte, int64) (int, error) {
	return 0, errors.New("read failed")
}

func TestFindLatestFromTailEdges(t *testing.T) {
	dir := t.TempDir()
	eta20, eta10 := 20.0, 10.0

	// Missing file and directory -> false
	if _, ok := findLatestFromTail(filepath.Join(dir, "missing.jsonl"), 64); ok {
		t.Fatal("expected false for missing file")
	}
	if _, ok := findLatestFromTail(dir, 64); ok {
		t.Fatal("expected false for directory")
	}
	if _, ok := findLatestFromTailReaderAt(failingReaderAt{}, 10, 8); ok {
		t.Fatal("expected false on ReadAt error")
	}

	// Empty file -> false
	empty := filepath.Join(dir, "empty.jsonl")
	_ = os.WriteFile(empty, nil, 0o644)
	if _, ok := findLatestFromTail(empty, 64); ok {
		t.Fatal("expected false for empty file")
	}

	// Single line without trailing LF (end without eta)
	single := filepath.Join(dir, "single.jsonl")
	_ = os.WriteFile(single, []byte(makeTestBeaconLine("2025-01-01T00:00:10Z", "end", nil, "end-no-eta")), 0o644)
	hit, ok := findLatestFromTail(single, 64)
	if !ok || hit.beacon.Summary != "end-no-eta" || hit.beacon.EtaSeconds != 0 {
		t.Fatalf("unexpected single-line result: %+v ok=%v", hit, ok)
	}

	// CRLF + earlier higher ts + later lower ts + malformed trailing record, crossing small chunks
	crlf := filepath.Join(dir, "crlf.jsonl")
	earlier := makeTestBeaconLine("2025-01-01T00:00:20Z", "report", &eta20, "earlier-high")
	tail := makeTestBeaconLine("2025-01-01T00:00:10Z", "report", &eta10, "tail-low")
	_ = os.WriteFile(crlf, []byte(earlier+"\r\n"+tail+"\r\n{\"truncated\":"), 0o644)
	hit2, ok := findLatestFromTail(crlf, 48)
	if !ok || hit2.beacon.Summary != "tail-low" {
		t.Fatalf("expected tail-low, got %+v ok=%v", hit2, ok)
	}

	// No valid beacon -> false
	noBeacon := filepath.Join(dir, "nobeacon.jsonl")
	_ = os.WriteFile(noBeacon, []byte(`{"timestamp":"2025-01-01T00:00:00Z","message":{"role":"assistant","content":[{"type":"text","text":"hi"}]}}`+"\n"), 0o644)
	if _, ok := findLatestFromTail(noBeacon, 32); ok {
		t.Fatal("expected false for beacon-free file")
	}

	longRecord := fmt.Sprintf(`{"timestamp":"2025-01-01T00:00:30Z","message":{"role":"assistant","content":[{"type":"text","text":%q}]}}`, strings.Repeat("x", 1024*1024))
	longLine := filepath.Join(dir, "long-line.jsonl")
	if err := os.WriteFile(longLine, []byte(tail+"\n"+longRecord+"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	longHit, ok := findLatestFromTail(longLine, 1024)
	if !ok || longHit.beacon.Summary != "tail-low" {
		t.Fatalf("expected beacon before multi-block line, got %+v ok=%v", longHit, ok)
	}
}

func TestResolveBeaconsLatestFastPathAndFallbacks(t *testing.T) {
	root1, root2, arch := t.TempDir(), t.TempDir(), t.TempDir()
	eta20, eta10, eta5, eta1 := 20.0, 10.0, 5.0, 1.0

	slug1 := filepath.Join(root1, "proj-a")
	_ = os.MkdirAll(filepath.Join(slug1, "other", "subagents"), 0o755)
	parentPath := filepath.Join(slug1, "sid1.jsonl")
	lHigh := makeTestBeaconLine("2025-01-01T00:00:20Z", "report", &eta20, "earlier")
	lTail := makeTestBeaconLine("2025-01-01T00:00:10Z", "report", &eta10, "tail-win")
	_ = os.WriteFile(parentPath, []byte(lHigh+"\n"+lTail+"\n"), 0o644)
	_ = os.WriteFile(
		filepath.Join(slug1, "other", "subagents", "agent-sid1.jsonl"),
		[]byte(makeTestBeaconLine("2025-01-01T00:00:30Z", "report", &eta5, "nested")+"\n"),
		0o644,
	)

	archSlug := filepath.Join(arch, "proj-a")
	_ = os.MkdirAll(archSlug, 0o755)
	zstData := mustEncodeZstd(t, []byte(makeTestBeaconLine("2025-01-01T00:00:40Z", "report", &eta1, "archive-zst")+"\n"))
	_ = os.WriteFile(filepath.Join(archSlug, "sid1.jsonl.zst"), zstData, 0o644)

	resolve := func(roots []resolvedRoot, sid string) *beaconWithTimestamp {
		return resolveBeaconsLatestWith(
			roots, sid,
			func(p string) (*beaconWithTimestamp, bool) { return findLatestFromTail(p, tailChunkSize) },
			findLatestInPath,
		)
	}

	// 1. Unique live plain parent overrides nested subagent and archive .zst twin
	rootsLiveArch := []resolvedRoot{{Path: root1, FromArchive: false}, {Path: arch, FromArchive: true}}
	if got := resolve(rootsLiveArch, "sid1"); got == nil || got.beacon.Summary != "tail-win" {
		t.Fatalf("expected tail-win, got %+v", got)
	}

	// 2. Subsequent append is visible on next lookup
	lNext := makeTestBeaconLine("2025-01-01T00:00:25Z", "report", &eta5, "appended")
	_ = os.WriteFile(parentPath, []byte(lHigh+"\n"+lTail+"\n"+lNext+"\n"), 0o644)
	if got := resolve(rootsLiveArch, "sid1"); got == nil || got.beacon.Summary != "appended" {
		t.Fatalf("expected appended, got %+v", got)
	}

	// 3. Multiple plain parents across roots -> fallback (archive zst highest ts wins)
	slug2 := filepath.Join(root2, "proj-b")
	_ = os.MkdirAll(slug2, 0o755)
	_ = os.WriteFile(filepath.Join(slug2, "sid1.jsonl"), []byte(makeTestBeaconLine("2025-01-01T00:00:05Z", "report", &eta5, "second")+"\n"), 0o644)
	rootsMulti := []resolvedRoot{{Path: root1}, {Path: root2}, {Path: arch, FromArchive: true}}
	if got := resolve(rootsMulti, "sid1"); got == nil || got.beacon.Summary != "archive-zst" {
		t.Fatalf("expected archive-zst on multi-parent fallback, got %+v", got)
	}

	// 4. Archive-only plain parent -> fallback (highest ts wins, not physical tail)
	_ = os.WriteFile(filepath.Join(archSlug, "archonly.jsonl"), []byte(lHigh+"\n"+lTail+"\n"), 0o644)
	rootsArchOnly := []resolvedRoot{{Path: arch, FromArchive: true}}
	if got := resolve(rootsArchOnly, "archonly"); got == nil || got.beacon.Summary != "earlier" {
		t.Fatalf("expected earlier on archive-only fallback, got %+v", got)
	}

	// 5. Compressed-only fallback
	_ = os.WriteFile(filepath.Join(archSlug, "zstonly.jsonl.zst"), zstData, 0o644)
	if got := resolve(rootsArchOnly, "zstonly"); got == nil || got.beacon.Summary != "archive-zst" {
		t.Fatalf("expected archive-zst on compressed-only fallback, got %+v", got)
	}

	// 6. Parent with no valid beacon -> fallback to subagent
	_ = os.WriteFile(filepath.Join(slug1, "empty-parent.jsonl"), []byte("not a beacon\n"), 0o644)
	_ = os.WriteFile(
		filepath.Join(slug1, "other", "subagents", "agent-empty-parent.jsonl"),
		[]byte(makeTestBeaconLine("2025-01-01T00:00:50Z", "end", nil, "sub-fallback")+"\n"),
		0o644,
	)
	rootsLiveOnly := []resolvedRoot{{Path: root1}}
	if got := resolve(rootsLiveOnly, "empty-parent"); got == nil || got.beacon.Summary != "sub-fallback" {
		t.Fatalf("expected sub-fallback, got %+v", got)
	}

	// 7. Unreadable/missing root returns false in unique-parent probe
	if _, ok := findUniqueLivePlainParent([]resolvedRoot{{Path: filepath.Join(root1, "missing")}}, "sid1"); ok {
		t.Fatal("expected false for missing root")
	}
}

func TestOSSpecificProbeErrorFallsBackToAccessibleTranscripts(t *testing.T) {
	if runtime.GOOS == "windows" || os.Geteuid() == 0 {
		t.Skip("permission-denied fixture requires a non-root POSIX user")
	}
	live, unknown := t.TempDir(), t.TempDir()
	slug := filepath.Join(live, "proj")
	if err := os.MkdirAll(filepath.Join(slug, "nested", "subagents"), 0o755); err != nil {
		t.Fatal(err)
	}
	eta10, eta5 := 10.0, 5.0
	parent := makeTestBeaconLine("2025-01-01T00:00:10Z", "report", &eta10, "parent-tail") + "\n"
	nested := makeTestBeaconLine("2025-01-01T00:00:30Z", "report", &eta5, "nested") + "\n"
	if err := os.WriteFile(filepath.Join(slug, "sid1.jsonl"), []byte(parent), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(slug, "nested", "subagents", "agent-sid1.jsonl"), []byte(nested), 0o644); err != nil {
		t.Fatal(err)
	}
	locked := filepath.Join(unknown, "locked")
	if err := os.Mkdir(locked, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(locked, 0); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.Chmod(locked, 0o755) })

	got := resolveBeaconsLatestWith(
		[]resolvedRoot{{Path: live}, {Path: unknown}},
		"sid1",
		func(p string) (*beaconWithTimestamp, bool) { return findLatestFromTail(p, tailChunkSize) },
		findLatestInPath,
	)
	if got == nil || got.beacon.Summary != "nested" {
		t.Fatalf("expected full discovery after probe error, got %+v", got)
	}
}

type countingReaderAt struct {
	inner     io.ReaderAt
	bytesRead int64
	minOffset int64
}

func (c *countingReaderAt) ReadAt(p []byte, off int64) (int, error) {
	n, err := c.inner.ReadAt(p, off)
	if n > 0 {
		c.bytesRead += int64(n)
		if off < c.minOffset {
			c.minOffset = off
		}
	}
	return n, err
}

func TestFastPathNeverOpensDecoysOrReadsTargetPrefix(t *testing.T) {
	root := t.TempDir()
	slug := filepath.Join(root, "proj")
	_ = os.MkdirAll(filepath.Join(slug, "nested", "subagents"), 0o755)
	_ = os.WriteFile(filepath.Join(root, "stray-file.txt"), []byte("ignored"), 0o644)

	filler := fmt.Sprintf(`{"timestamp":"2025-01-01T00:00:00Z","message":{"role":"assistant","content":[{"type":"text","text":%q}]}}`+"\n", strings.Repeat("x", 500))
	for i := 0; i < 20; i++ {
		_ = os.WriteFile(filepath.Join(slug, fmt.Sprintf("decoy-%d.jsonl", i)), []byte(strings.Repeat(filler, 50)), 0o644)
	}
	eta30 := 30.0
	target := filepath.Join(slug, "target-sid.jsonl")
	targetBody := strings.Repeat(filler, 400) + makeTestBeaconLine("2025-01-01T00:01:00Z", "report", &eta30, "tail-hit") + "\n"
	_ = os.WriteFile(target, []byte(targetBody), 0o644)

	var opened []string
	fallbackOpens := 0
	var bytesRead int64
	minOffset := int64(math.MaxInt64)

	got := resolveBeaconsLatestWith(
		[]resolvedRoot{{Path: root}},
		"target-sid",
		func(p string) (*beaconWithTimestamp, bool) {
			opened = append(opened, p)
			f, err := os.Open(p)
			if err != nil {
				return nil, false
			}
			defer func() { _ = f.Close() }()
			info, err := f.Stat()
			if err != nil {
				return nil, false
			}
			cr := &countingReaderAt{inner: f, minOffset: math.MaxInt64}
			hit, ok := findLatestFromTailReaderAt(cr, info.Size(), 4096)
			bytesRead = cr.bytesRead
			minOffset = cr.minOffset
			return hit, ok
		},
		func(string) (*beaconWithTimestamp, bool) {
			fallbackOpens++
			return nil, false
		},
	)

	if got == nil || got.beacon.Summary != "tail-hit" {
		t.Fatalf("expected tail-hit, got %+v", got)
	}
	if len(opened) != 1 || opened[0] != target {
		t.Fatalf("expected only target opened, got %v", opened)
	}
	if fallbackOpens != 0 {
		t.Fatalf("expected 0 fallback opens, got %d", fallbackOpens)
	}
	if bytesRead >= int64(len(targetBody)) || minOffset <= 0 {
		t.Fatalf("expected tail-only read, got bytesRead=%d total=%d minOffset=%d", bytesRead, len(targetBody), minOffset)
	}
}
