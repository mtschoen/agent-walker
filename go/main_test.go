// Unit tests for main.go covering local-only branches that conformance
// fixtures can't drive (no-home fallback, IO failure paths in walkGroup
// and discoverGroups, helper-function edge cases).
package main

import (
	"math"
	"os"
	"path/filepath"
	"runtime"
	"testing"
)

// TestHomeDirectoryNoEnv covers main.go:196 (returning "" when both env vars
// are unset). t.Setenv with "" effectively unsets HOME/USERPROFILE for the
// purpose of homeDirectory()'s lookup; t.Setenv auto-restores the original
// pre-test value on cleanup.
func TestHomeDirectoryNoEnv(t *testing.T) {
	t.Setenv("HOME", "")
	t.Setenv("USERPROFILE", "")
	if got := homeDirectory(); got != "" {
		t.Fatalf("homeDirectory() with no env = %q; want empty", got)
	}
}

// TestOSSpecificHomeDirectoryHomeUnixWins on non-Windows confirms HOME is preferred.
func TestOSSpecificHomeDirectoryHomeUnixWins(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("Unix-only behavior")
	}
	t.Setenv("HOME", "/tmp/myhome")
	t.Setenv("USERPROFILE", "/tmp/profile")
	if got := homeDirectory(); got != "/tmp/myhome" {
		t.Fatalf("homeDirectory() = %q; want /tmp/myhome", got)
	}
}

// TestOSSpecificHomeDirectoryFallback covers the secondary-env branch (line 193).
func TestOSSpecificHomeDirectoryFallback(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("Unix-only path")
	}
	t.Setenv("HOME", "")
	t.Setenv("USERPROFILE", "/tmp/profile-only")
	if got := homeDirectory(); got != "/tmp/profile-only" {
		t.Fatalf("homeDirectory() fallback = %q; want /tmp/profile-only", got)
	}
}

// TestDefaultProjectsRootNoHome covers main.go:203 no-home fallback.
func TestDefaultProjectsRootNoHome(t *testing.T) {
	t.Setenv("HOME", "")
	t.Setenv("USERPROFILE", "")
	got := defaultProjectsRoot()
	want := filepath.Join(".claude", "projects")
	if got != want {
		t.Fatalf("defaultProjectsRoot() = %q; want %q", got, want)
	}
}

// TestOSSpecificDefaultProjectsRootWithHome confirms happy path.
func TestOSSpecificDefaultProjectsRootWithHome(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("Unix-only path")
	}
	t.Setenv("HOME", "/tmp/h")
	t.Setenv("USERPROFILE", "")
	got := defaultProjectsRoot()
	want := filepath.Join("/tmp/h", ".claude", "projects")
	if got != want {
		t.Fatalf("defaultProjectsRoot() = %q; want %q", got, want)
	}
}

// TestParseFloat64 - both happy + error path.
func TestParseFloat64(t *testing.T) {
	v, err := parseFloat64("1.5")
	if err != nil || v != 1.5 {
		t.Fatalf("parseFloat64(1.5) = (%v, %v); want (1.5, nil)", v, err)
	}
	if _, err := parseFloat64("garbage"); err == nil {
		t.Fatalf("parseFloat64(garbage) want error, got nil")
	}
}

// TestParseISO8601Variants - Z, fractional, offset, fail cases.
func TestParseISO8601Variants(t *testing.T) {
	cases := []struct {
		in   string
		want bool // true if parse should succeed
	}{
		{"", false},
		{"garbage", false},
		{"2025-01-01T00:00:00Z", true},
		{"2025-01-01T00:00:00.123Z", true},
		{"2025-01-01T00:00:00+05:30", true},
		{"2025-01-01T00:00:00junk", false},
	}
	for _, c := range cases {
		_, ok := parseISO8601(c.in)
		if ok != c.want {
			t.Errorf("parseISO8601(%q) ok=%v; want %v", c.in, ok, c.want)
		}
	}
}

// TestParseISO8601Zoneless: no zone suffix reads as UTC, with or without a
// fraction, matching the Z form exactly.
func TestParseISO8601Zoneless(t *testing.T) {
	for _, zoneless := range []string{"2026-05-28T21:56:40", "2026-05-28T21:56:40.25"} {
		got, ok := parseISO8601(zoneless)
		want, _ := parseISO8601(zoneless + "Z")
		if !ok || got != want {
			t.Errorf("parseISO8601(%q) = (%v, %v); want (%v, true)", zoneless, got, ok, want)
		}
	}
	if got, _ := parseISO8601("1970-01-01T00:00:01.25"); got != 1.25 {
		t.Errorf("parseISO8601(epoch + 1.25) = %v; want 1.25", got)
	}
}

// TestWantsHelp covers wantsHelp() in main.go (no args / -h / subcommand+help).
func TestWantsHelp(t *testing.T) {
	if !wantsHelp(nil) {
		t.Error("wantsHelp(nil) should be true")
	}
	if !wantsHelp([]string{"-h"}) {
		t.Error("wantsHelp(-h) should be true")
	}
	if !wantsHelp([]string{"--help"}) {
		t.Error("wantsHelp(--help) should be true")
	}
	if !wantsHelp([]string{"search", "-h"}) {
		t.Error("wantsHelp(search -h) should be true")
	}
	if !wantsHelp([]string{"pace-hourly", "--help"}) {
		t.Error("wantsHelp(pace-hourly --help) should be true")
	}
	if wantsHelp([]string{"--period", "60"}) {
		t.Error("wantsHelp(--period 60) should be false")
	}
}

// TestWalkGroupOpenError - covers main.go:301-303 file open error continue.
func TestWalkGroupOpenError(t *testing.T) {
	r := walkGroup([]string{"/no/such/file.jsonl"}, 0, 0)
	if r.trailing != 0 || r.window != 0 {
		t.Fatalf("walkGroup of missing file = %+v; want zero", r)
	}
}

// TestWalkGroupSkipLadder exercises the per-line skip branches in walkGroup
// (blank line / bad JSON / missing message / non-assistant / dup id /
// missing-ts / unparseable-ts / before-earliest).
func TestWalkGroupSkipLadder(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "session.jsonl")
	body := "\n" +
		"   \n" +
		"{garbage\n" +
		"{}\n" +
		`{"timestamp":"2025-01-01T00:00:00Z","message":{"role":"user"}}` + "\n" +
		`{"timestamp":"2025-01-01T00:00:01Z","message":{"role":"assistant","id":"m1","model":"sonnet","usage":{"input_tokens":1000000,"output_tokens":1000000}}}` + "\n" +
		`{"timestamp":"2025-01-01T00:00:02Z","message":{"role":"assistant","id":"m1","model":"sonnet"}}` + "\n" +
		`{"message":{"role":"assistant","id":"m2","model":"sonnet"}}` + "\n" +
		`{"timestamp":"garbage","message":{"role":"assistant","id":"m3","model":"sonnet"}}` + "\n"
	if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}
	r := walkGroup([]string{path}, 0, 0)
	// Only one valid turn (m1 first instance) contributed cost.
	if r.trailing == 0 {
		t.Fatalf("walkGroup trailing = 0; want positive (the m1 turn should count)")
	}
}

// TestDiscoverGroupsParentAndSubagents - verifies both glob layouts get
// discovered. Implicitly exercises the read-dir paths.
func TestDiscoverGroupsParentAndSubagents(t *testing.T) {
	root := t.TempDir()
	slug := filepath.Join(root, "slug")
	if err := os.MkdirAll(slug, 0o755); err != nil {
		t.Fatal(err)
	}
	parentFile := filepath.Join(slug, "sid-1.jsonl")
	if err := os.WriteFile(parentFile, []byte(""), 0o644); err != nil {
		t.Fatal(err)
	}
	subDir := filepath.Join(slug, "sid-2", "subagents")
	if err := os.MkdirAll(subDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(subDir, "agent-a.jsonl"), []byte(""), 0o644); err != nil {
		t.Fatal(err)
	}
	groups := discoverGroups([]resolvedRoot{{Path: root}}, 0, false)
	if len(groups) != 2 {
		t.Fatalf("expected 2 groups; got %d (%v)", len(groups), groups)
	}
	if _, ok := groups[groupKey{slug: "slug", sessionID: "sid-1"}]; !ok {
		t.Errorf("missing parent group")
	}
	if _, ok := groups[groupKey{slug: "slug", sessionID: "sid-2"}]; !ok {
		t.Errorf("missing subagent group")
	}
}

// TestDiscoverGroupsMissingRoot - exercises the ReadDir err branch (root
// doesn't exist) plus the Glob no-match path.
func TestDiscoverGroupsMissingRoot(t *testing.T) {
	groups := discoverGroups([]resolvedRoot{{Path: "/no/such/root"}}, 0, true)
	if len(groups) != 0 {
		t.Fatalf("expected no groups for missing root; got %v", groups)
	}
}

// TestParseArgumentsMissingValues covers the "flag as last arg" error path for
// every flag that requires a following value.
func TestParseArgumentsMissingValues(t *testing.T) {
	for _, flag := range []string{
		"--period", "--win-start", "--now", "--projects-root", "--extra-projects-root",
	} {
		if _, err := parseArguments([]string{flag}); err == nil {
			t.Errorf("%s as last arg should return an error, got nil", flag)
		}
	}
}

// TestHomeEnvVarsOrdering confirms homeEnvVars returns the correct primary and
// secondary env var names for "windows", "linux", and "darwin".
func TestHomeEnvVarsOrdering(t *testing.T) {
	primary, secondary := homeEnvVars("windows")
	if primary != "USERPROFILE" || secondary != "HOME" {
		t.Errorf("windows: got (%q,%q); want (USERPROFILE, HOME)", primary, secondary)
	}
	primary, secondary = homeEnvVars("linux")
	if primary != "HOME" || secondary != "USERPROFILE" {
		t.Errorf("linux: got (%q,%q); want (HOME, USERPROFILE)", primary, secondary)
	}
	primary, secondary = homeEnvVars("darwin")
	if primary != "HOME" || secondary != "USERPROFILE" {
		t.Errorf("darwin: got (%q,%q); want (HOME, USERPROFILE)", primary, secondary)
	}
}

// TestOSSpecificDiscoverGroupsUnreadableSlugDir verifies that a slug directory that
// cannot be listed (chmod 000) is silently skipped for the subagent walk.
// The parent glob also silently fails on unlistable dirs.
func TestOSSpecificDiscoverGroupsUnreadableSlugDir(t *testing.T) {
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
	// Make the slug dir unreadable so ReadDir inside discoverGroups fails.
	if err := os.Chmod(slugPath, 0o000); err != nil {
		t.Fatal(err)
	}
	defer os.Chmod(slugPath, 0o755) //nolint - best effort cleanup
	groups := discoverGroups([]resolvedRoot{{Path: root}}, 0, false)
	if len(groups) != 0 {
		t.Fatalf("expected 0 groups with unreadable slug dir, got %d", len(groups))
	}
}

// TestOSSpecificDiscoverGroupsDanglingSymlinks verifies that dangling symlinks for both
// the parent-glob path (os.Stat fails on the .jsonl symlink) and the subagent
// path are silently skipped via the err != nil continue.
func TestOSSpecificDiscoverGroupsDanglingSymlinks(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("symlinks require elevated privileges on Windows")
	}
	root := t.TempDir()
	slugPath := filepath.Join(root, "myslug")
	if err := os.MkdirAll(slugPath, 0o755); err != nil {
		t.Fatal(err)
	}

	// Dangling symlink at the parent position: <slug>/x.jsonl -> /nonexistent
	danglingParent := filepath.Join(slugPath, "x.jsonl")
	if err := os.Symlink("/no/such/target/x.jsonl", danglingParent); err != nil {
		t.Skipf("symlink unsupported: %v", err)
	}

	// Dangling symlink at the subagent position:
	// <slug>/<sess>/subagents/agent-y.jsonl -> /nonexistent
	sessDir := filepath.Join(slugPath, "mysess")
	subagentsDir := filepath.Join(sessDir, "subagents")
	if err := os.MkdirAll(subagentsDir, 0o755); err != nil {
		t.Fatal(err)
	}
	danglingAgent := filepath.Join(subagentsDir, "agent-y.jsonl")
	if err := os.Symlink("/no/such/target/agent-y.jsonl", danglingAgent); err != nil {
		t.Skipf("symlink unsupported: %v", err)
	}

	// Both should be skipped silently; no groups discovered.
	groups := discoverGroups([]resolvedRoot{{Path: root}}, 0, false)
	if len(groups) != 0 {
		t.Fatalf("expected 0 groups with all-dangling symlinks, got %d (%v)", len(groups), groups)
	}
}

// TestDiscoverGroupsPrunesOldFiles - far-future cutoff causes Before() to be
// true for every just-created file, exercising the mtime-prune continue.
func TestDiscoverGroupsPrunesOldFiles(t *testing.T) {
	root := t.TempDir()
	slug := filepath.Join(root, "p")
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
	// Earliest far in the future (but within int64 nanos) → everything is
	// "before" earliest. 4e9 seconds ≈ year 2096; 4e9 * 1e9 < int64 max.
	groups := discoverGroups([]resolvedRoot{{Path: root}}, 4e9, false)
	if len(groups) != 0 {
		t.Fatalf("expected pruning to drop everything; got %v", groups)
	}
}

func plannerLineWithStep(stepMember string) string {
	return `{"type":"PLANNER_RESPONSE",` + stepMember +
		`"created_at":"2026-05-10T11:30:00.000Z","model":"carbon",` +
		`"input_tokens":1000,"cache_read_tokens":2000,` +
		`"cache_creation_tokens":500,"output_tokens":100}`
}

func TestReadTurnPlannerResponse(t *testing.T) {
	zero, ok := readTurn([]byte(plannerLineWithStep(`"step_index":0,`)))
	if !ok || !zero.isAssistant || !zero.isAntigravity {
		t.Fatalf("expected PLANNER_RESPONSE Antigravity assistant turn, got (%+v, %v)", zero, ok)
	}
	if zero.messageID != "agy-step:0" || zero.timestamp != "2026-05-10T11:30:00.000Z" || zero.model != "carbon" {
		t.Fatalf("unexpected planner fields: %+v", zero)
	}
	wantUsage := Usage{
		InputTokens:      1000,
		OutputTokens:     100,
		CacheReadTokens:  2000,
		CacheWriteTokens: 500,
	}
	if zero.usage != wantUsage {
		t.Fatalf("planner usage = %+v; want %+v", zero.usage, wantUsage)
	}

	stepCases := []struct {
		name   string
		member string
		wantID string
	}{
		{"absent", "", ""},
		{"null", `"step_index":null,`, ""},
		{"string-7", `"step_index":"7",`, "agy-step:7"},
		{"empty-string", `"step_index":"",`, "agy-step:"},
		{"negative-int", `"step_index":-3,`, "agy-step:-3"},
		{"max-uint64", `"step_index":18446744073709551615,`, "agy-step:18446744073709551615"},
		{"float", `"step_index":7.5,`, ""},
		{"bool", `"step_index":true,`, ""},
		{"object", `"step_index":{"a":1},`, ""},
		{"duplicate-last-wins", `"step_index":1,"step_index":2,`, "agy-step:2"},
		{"duplicate-null-clears", `"step_index":1,"step_index":null,`, ""},
	}
	for _, testCase := range stepCases {
		t.Run(testCase.name, func(t *testing.T) {
			parsed, parsedOK := readTurn([]byte(plannerLineWithStep(testCase.member)))
			if !parsedOK || parsed.messageID != testCase.wantID {
				t.Fatalf("readTurn(%s) = (id=%q, ok=%v); want (id=%q, ok=true)",
					testCase.member, parsed.messageID, parsedOK, testCase.wantID)
			}
		})
	}

	typeLast, ok := readTurn([]byte(`{"step_index":4,"created_at":"2026-05-10T11:30:00Z","input_tokens":9,"type":"PLANNER_RESPONSE"}`))
	if !ok || !typeLast.isAntigravity || typeLast.messageID != "agy-step:4" || typeLast.usage.InputTokens != 9 {
		t.Fatalf("type after fields failed: (%+v, %v)", typeLast, ok)
	}

	lenient, ok := readTurn([]byte(`{"type":"PLANNER_RESPONSE","created_at":5,"model":7,"input_tokens":"3","cache_read_tokens":-1,"cache_creation_tokens":2.9,"output_tokens":true}`))
	if !ok || lenient.timestamp != "" || lenient.model != "" ||
		lenient.usage.InputTokens != 0 || lenient.usage.CacheReadTokens != 0 ||
		lenient.usage.CacheWriteTokens != 2 || lenient.usage.OutputTokens != 0 {
		t.Fatalf("lenient planner coercion failed: (%+v, %v)", lenient, ok)
	}

	overridesMessage, ok := readTurn([]byte(`{"type":"PLANNER_RESPONSE","message":{"role":"user","id":"m"}}`))
	if !ok || !overridesMessage.isAssistant || overridesMessage.messageID != "" {
		t.Fatalf("PLANNER_RESPONSE should ignore message object: (%+v, %v)", overridesMessage, ok)
	}

	otherType, ok := readTurn([]byte(`{"type":"USER_INPUT","step_index":1,"created_at":"2026-05-10T11:30:00Z"}`))
	if !ok || otherType.isAssistant || otherType.isAntigravity {
		t.Fatalf("USER_INPUT should not be assistant turn: (%+v, %v)", otherType, ok)
	}

	nonStringType, ok := readTurn([]byte(`{"type":5,"created_at":"x"}`))
	if !ok || nonStringType.isAntigravity {
		t.Fatalf("non-string type should not be Antigravity: (%+v, %v)", nonStringType, ok)
	}
}

func TestReadTurnClaudeMessage(t *testing.T) {
	assistant, ok := readTurn([]byte(
		`{"timestamp":"2026-05-10T11:30:00Z","message":{"role":"assistant","id":"msg-1","model":"claude-opus-4-8","usage":{"input_tokens":5,"cache_creation":{"ephemeral_1h_input_tokens":6}}}}`,
	))
	if !ok || !assistant.isAssistant || assistant.isAntigravity ||
		assistant.messageID != "msg-1" || assistant.model != "claude-opus-4-8" ||
		assistant.timestamp != "2026-05-10T11:30:00Z" ||
		assistant.usage.InputTokens != 5 || assistant.usage.CacheWrite1hTokens != 6 {
		t.Fatalf("unexpected Claude assistant turn: (%+v, %v)", assistant, ok)
	}

	for _, nonAssistant := range []string{
		`{"message":{"role":"user"}}`,
		`{"role":"assistant"}`,
		`{"message":"assistant"}`,
	} {
		parsed, parsedOK := readTurn([]byte(nonAssistant))
		if !parsedOK || parsed.isAssistant {
			t.Fatalf("expected parsed non-assistant for %s, got (%+v, %v)", nonAssistant, parsed, parsedOK)
		}
	}

	odd, ok := readTurn([]byte(`{"timestamp":5,"message":{"role":3,"id":"","model":9,"usage":4,"role":"assistant"}}`))
	if !ok || !odd.isAssistant || odd.messageID != "" || odd.model != "" || odd.timestamp != "" {
		t.Fatalf("mistyped message fields should be skipped: (%+v, %v)", odd, ok)
	}

	for _, notObject := range []string{"", "   ", "[1]", "null", "{garbage"} {
		if _, parsedOK := readTurn([]byte(notObject)); parsedOK {
			t.Fatalf("expected readTurn(%q) to return ok=false", notObject)
		}
	}
}

func TestDiscoverAntigravityBrain(t *testing.T) {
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
	brainTranscript := mustWrite(filepath.Join("brain-a", ".system_generated", "logs", "transcript.jsonl"), "{}\n")
	mustWrite(filepath.Join("brain-b", "notes.txt"), "x")
	mustWrite(filepath.Join("brain-c", ".system_generated", "logs", "other.jsonl"), "{}\n")
	if err := os.MkdirAll(filepath.Join(root, "brain-d", ".system_generated", "logs", "transcript.jsonl"), 0o755); err != nil {
		t.Fatal(err)
	}
	mustWrite("stray.txt", "x")
	mustWrite(filepath.Join("proj", "sess.jsonl"), "{}\n")

	without := discoverGroups([]resolvedRoot{{Path: root}}, math.Inf(-1), false)
	if _, exists := without[groupKey{slug: "antigravity", sessionID: "brain-a"}]; exists {
		t.Fatal("Antigravity groups must be opt-in")
	}
	if _, exists := without[groupKey{slug: "proj", sessionID: "sess"}]; !exists {
		t.Fatal("expected proj/sess group")
	}

	withAgy := discoverGroups([]resolvedRoot{{Path: root}}, math.Inf(-1), true)
	paths, exists := withAgy[groupKey{slug: "antigravity", sessionID: "brain-a"}]
	if len(withAgy) != 2 || !exists || len(paths) != 1 || paths[0] != brainTranscript {
		t.Fatalf("unexpected Antigravity discovery: %v", withAgy)
	}

	pruned := discoverGroups([]resolvedRoot{{Path: root}}, 1e12, true)
	if len(pruned) != 0 {
		t.Fatalf("expected mtime prune to drop Antigravity transcripts, got %v", pruned)
	}

	twice := discoverGroups([]resolvedRoot{{Path: root}, {Path: root}}, math.Inf(-1), true)
	if got := len(twice[groupKey{slug: "antigravity", sessionID: "brain-a"}]); got != 1 {
		t.Fatalf("expected first root to claim Antigravity session once, got %d", got)
	}
}
