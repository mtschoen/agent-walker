// Native pace-walker -- Go implementation.
// See ../SPEC.md for the contract every implementation must honor.
package main

import (
	"bufio"
	"bytes"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"time"

	"github.com/bytedance/sonic"
)

const version = "go/0.1.1"

const helpText = `agent-walker - fast cost & progress walker over Claude Code transcripts

USAGE:
    agent-walker [SUBCOMMAND] [OPTIONS]

With no subcommand it runs ` + "`cost`" + ` (back-compat for the status line).

SUBCOMMANDS:
    cost              Trailing + window USD over the transcript fleet (default)
    search <pattern>  Cross-root/-machine content search over transcripts
    events            One NDJSON line per assistant turn (ts, usd, model, session)
    beacons-latest    Most recent <progress-beacon> for a session
    beacons-history   Calibration bias_factor over begin/end beacon pairs

COST OPTIONS (default mode):
    --period <seconds>            Required. Trailing-window length.
    --win-start <unix>            Required. Cost-window start (unix epoch).
    --projects-root <path>        Transcript root (default: ~/.claude/projects).
    --extra-projects-root <path>  Additional root; repeatable.
    --archive-root <path>         Compressed archive root; repeatable.
    --no-config                   Skip ~/.claude/walker-roots.json extras.
    --now <unix>                  Pin "now" (default: wall clock; for tests).

GLOBAL:
    -h, --help     Show this help.
    --version      Print <lang>/<version>.

Full contract: SPEC.md in the source tree.
`

func isHelpFlag(s string) bool {
	return s == "-h" || s == "--help"
}

// wantsHelp reports whether to show the overview: no args, or first arg is
// -h/--help, or first arg is a known subcommand followed by -h/--help.
// See SPEC.md "Help & usage".
func wantsHelp(raw []string) bool {
	if len(raw) == 0 {
		return true
	}
	if isHelpFlag(raw[0]) {
		return true
	}
	switch raw[0] {
	case "cost", "beacons-latest", "beacons-history", "search", "events":
		return len(raw) > 1 && isHelpFlag(raw[1])
	}
	return false
}

// CLI arguments.
type arguments struct {
	periodSeconds        uint64
	winStartUnix         float64
	nowUnix              float64
	projectsRoot         string
	projectsRootExplicit bool
	extraProjectsRoots   []string
	archiveRoots         []string
	readConfig           bool
}

func parseArguments(rawArgs []string) (arguments, error) {
	// Manual parse loop so we can support repeatable --extra-projects-root
	// and the boolean --no-config flag alongside the standard ones. Go's
	// stdlib `flag` package doesn't have a repeatable-string flavor without
	// a custom Value, so a hand-rolled loop is cleaner.
	out := arguments{readConfig: true}
	periodSet := false
	winStartSet := false
	nowSet := false

	for i := 0; i < len(rawArgs); i++ {
		switch rawArgs[i] {
		case "--period":
			if i+1 >= len(rawArgs) {
				return arguments{}, fmt.Errorf("--period needs a value")
			}
			i++
			value, err := parseUint64(rawArgs[i])
			if err != nil {
				return arguments{}, fmt.Errorf("--period: %v", err)
			}
			out.periodSeconds = value
			periodSet = true
		case "--win-start":
			if i+1 >= len(rawArgs) {
				return arguments{}, fmt.Errorf("--win-start needs a value")
			}
			i++
			value, err := parseFloat64(rawArgs[i])
			if err != nil {
				return arguments{}, fmt.Errorf("--win-start: %v", err)
			}
			out.winStartUnix = value
			winStartSet = true
		case "--now":
			if i+1 >= len(rawArgs) {
				return arguments{}, fmt.Errorf("--now needs a value")
			}
			i++
			value, err := parseFloat64(rawArgs[i])
			if err != nil {
				return arguments{}, fmt.Errorf("--now: %v", err)
			}
			out.nowUnix = value
			nowSet = true
		case "--projects-root":
			if i+1 >= len(rawArgs) {
				return arguments{}, fmt.Errorf("--projects-root needs a value")
			}
			i++
			out.projectsRoot = rawArgs[i]
			out.projectsRootExplicit = true
		case "--extra-projects-root":
			if i+1 >= len(rawArgs) {
				return arguments{}, fmt.Errorf("--extra-projects-root needs a value")
			}
			i++
			out.extraProjectsRoots = append(out.extraProjectsRoots, rawArgs[i])
		case "--archive-root":
			if i+1 >= len(rawArgs) {
				return arguments{}, fmt.Errorf("--archive-root needs a value")
			}
			i++
			out.archiveRoots = append(out.archiveRoots, rawArgs[i])
		case "--no-config":
			out.readConfig = false
		case "--version":
			fmt.Println(version)
			os.Exit(0)
		default:
			return arguments{}, fmt.Errorf("unknown flag: %s", rawArgs[i])
		}
	}

	if !periodSet || out.periodSeconds == 0 {
		return arguments{}, fmt.Errorf("--period is required and must be > 0")
	}
	if !winStartSet {
		return arguments{}, fmt.Errorf("--win-start is required")
	}

	if !nowSet {
		out.nowUnix = float64(time.Now().UnixNano()) / 1e9
	}
	if out.projectsRoot == "" {
		out.projectsRoot = defaultProjectsRoot()
	}

	return out, nil
}

func parseUint64(s string) (uint64, error) {
	var v uint64
	if _, err := fmt.Sscanf(s, "%d", &v); err != nil {
		return 0, fmt.Errorf("invalid integer: %s", s)
	}
	return v, nil
}

func parseFloat64(s string) (float64, error) {
	var v float64
	if _, err := fmt.Sscanf(s, "%g", &v); err != nil {
		return 0, fmt.Errorf("invalid number: %s", s)
	}
	return v, nil
}

// homeDirectory resolves the user's home dir. On Windows, USERPROFILE is
// canonical (HOME is often unset, or a git-bash POSIX path like /c/Users/...
// that isn't a valid native path), so prefer it; elsewhere HOME is canonical.
// The fallback covers the rarer inverse case. Returns "" if neither is set.
func homeDirectory() string {
	primary, secondary := homeEnvVars(runtime.GOOS)
	if v, ok := os.LookupEnv(primary); ok && v != "" {
		return v
	}
	if v, ok := os.LookupEnv(secondary); ok && v != "" {
		return v
	}
	return ""
}

// homeEnvVars is the platform seam for home resolution: pure so a test can
// drive the windows ordering from any OS (COVERAGE-PLAN section 5 option 1).
func homeEnvVars(goos string) (primary, secondary string) {
	if goos == "windows" {
		return "USERPROFILE", "HOME"
	}
	return "HOME", "USERPROFILE"
}

func defaultProjectsRoot() string {
	if home := homeDirectory(); home != "" {
		return filepath.Join(home, ".claude", "projects")
	}
	return filepath.Join(".claude", "projects")
}

// JSON structures for a JSONL line.
//
// Wrong-typed fields are treated as absent rather than poisoning the line,
// per SPEC.md "Lenient per-field parsing": the lenient* wrapper types absorb
// type mismatches instead of failing the whole-entry unmarshal.

type entry struct {
	Timestamp lenientString `json:"timestamp"`
	Message   *message      `json:"message"`
}

type message struct {
	Role  lenientString `json:"role"`
	ID    lenientString `json:"id"`
	Model lenientString `json:"model"`
	Usage Usage         `json:"usage"`
}

// parseISO8601 parses an ISO 8601 timestamp (with optional Z suffix) to a
// Unix epoch float64. Returns (0, false) on failure.
func parseISO8601(timestamp string) (float64, bool) {
	if timestamp == "" {
		return 0, false
	}
	// Replace trailing Z with +00:00 so time.Parse handles it.
	normalized := strings.TrimSuffix(timestamp, "Z")
	if len(normalized) < len(timestamp) {
		normalized += "+00:00"
	}

	// Try RFC3339Nano first (most common), then RFC3339.
	for _, layout := range []string{time.RFC3339Nano, time.RFC3339} {
		if t, err := time.Parse(layout, normalized); err == nil {
			return float64(t.UnixNano()) / 1e9, true
		}
	}
	return 0, false
}

// groupResult holds the cost sums for one (slug, session) group.
type groupResult struct {
	trailing float64
	window   float64
}

// walkGroup processes all JSONL files in a session group with shared dedup.
func walkGroup(paths []string, periodCutoff, winStart float64) groupResult {
	earliest := math.Min(periodCutoff, winStart)
	var result groupResult
	seenIDs := make(map[string]struct{})

	for _, path := range paths {
		file, err := openTranscript(path)
		if err != nil {
			continue
		}
		scanner := bufio.NewScanner(file)
		// Increase token buffer for long lines (some JSONL entries can be large).
		buf := make([]byte, 0, 64*1024)
		scanner.Buffer(buf, 4*1024*1024)

		for scanner.Scan() {
			// scanner.Bytes() aliases the scanner buffer (no allocation); the
			// parse consumes it before the next Scan(), so aliasing is safe.
			// Avoids the Text()+[]byte() double copy per line.
			line := bytes.TrimSpace(scanner.Bytes())
			if len(line) == 0 {
				continue
			}

			var e entry
			if err := sonic.Unmarshal(line, &e); err != nil {
				continue
			}

			msg := e.Message
			if msg == nil || msg.Role != "assistant" {
				continue
			}

			// Dedup by message ID (if present).
			if msg.ID != "" {
				if _, already := seenIDs[string(msg.ID)]; already {
					continue
				}
				seenIDs[string(msg.ID)] = struct{}{}
			}

			// Timestamp must be parseable and in range.
			if e.Timestamp == "" {
				continue
			}
			ts, ok := parseISO8601(string(e.Timestamp))
			if !ok || ts < earliest {
				continue
			}

			cost := costFor(msg.Usage, string(msg.Model))
			if ts >= periodCutoff {
				result.trailing += cost
			}
			if ts >= winStart {
				result.window += cost
			}
		}
		file.Close()
	}
	return result
}

// groupKey identifies a unique (slug, session) pair.
type groupKey struct {
	slug      string
	sessionID string
}

// discoverGroups finds all JSONL files under every root, applies the mtime
// filter, and groups them by (slug, session_id). Groups merge naturally
// across roots: same (slug, session_id) on two roots concatenates the path
// lists, and dedup happens later in walkGroup via seenIDs on message.id.
func discoverGroups(roots []resolvedRoot, earliest float64) map[groupKey][]string {
	groups := make(map[groupKey][]string)
	claimed := make(map[string]struct{})
	earliestTime := time.Unix(0, int64(earliest*1e9))

	for _, resolved := range roots {
		root := resolved.Path
		skippedSuffixes := 0
		slugEntries, err := os.ReadDir(root)
		if err != nil {
			continue
		}
		for _, slugEntry := range slugEntries {
			if !slugEntry.IsDir() {
				continue
			}
			slug := slugEntry.Name()
			slugDir := filepath.Join(root, slug)
			entries, err := os.ReadDir(slugDir)
			if err != nil {
				continue
			}
			for _, entry := range entries {
				if !entry.IsDir() {
					sessionID, ok := parentSessionID(entry.Name())
					if !ok {
						skippedSuffixes++
						continue
					}
					path := filepath.Join(slugDir, entry.Name())
					info, err := entry.Info()
					if err != nil || !info.Mode().IsRegular() {
						continue
					}
					if info.ModTime().Before(earliestTime) {
						continue
					}
					key := slug + "\x00" + sessionID + "\x00"
					if _, exists := claimed[key]; exists {
						continue
					}
					claimed[key] = struct{}{}
					group := groupKey{slug: slug, sessionID: sessionID}
					groups[group] = append(groups[group], path)
					continue
				}
				sessionID := entry.Name()
				subagentsDir := filepath.Join(slugDir, sessionID, "subagents")
				subEntries, err := os.ReadDir(subagentsDir)
				if err != nil {
					continue
				}
				for _, subEntry := range subEntries {
					if subEntry.IsDir() {
						continue
					}
					agentID, ok := subagentAgentID(subEntry.Name())
					if !ok {
						skippedSuffixes++
						continue
					}
					info, err := subEntry.Info()
					if err != nil || !info.Mode().IsRegular() {
						continue
					}
					if info.ModTime().Before(earliestTime) {
						continue
					}
					key := slug + "\x00" + sessionID + "\x00" + agentID
					if _, exists := claimed[key]; exists {
						continue
					}
					claimed[key] = struct{}{}
					group := groupKey{slug: slug, sessionID: sessionID}
					groups[group] = append(groups[group],
						filepath.Join(subagentsDir, subEntry.Name()))
				}
			}
		}
		if resolved.FromArchive && skippedSuffixes > 0 {
			fmt.Fprintf(os.Stderr,
				"walker: %s: skipped %d files with an unrecognized suffix\n",
				root, skippedSuffixes)
		}
	}
	return groups
}

// output is the JSON shape we print to stdout.
type output struct {
	TrailingUSD float64 `json:"trailing_usd"`
	WindowUSD   float64 `json:"window_usd"`
	FilesWalked uint64  `json:"files_walked"`
	Groups      uint64  `json:"groups"`
	ElapsedMS   uint64  `json:"elapsed_ms"`
}

func main() {
	raw := os.Args[1:]
	if wantsHelp(raw) {
		fmt.Print(helpText)
		os.Exit(0)
	}
	// Subcommand dispatch. Bare flag invocation (or no args) routes to cost
	// mode for back-compat with the original CLI shape.
	if len(raw) > 0 {
		switch raw[0] {
		case "cost":
			runCost(raw[1:])
			return
		case "beacons-latest":
			runBeaconsLatest(raw[1:])
			return
		case "beacons-history":
			runBeaconsHistory(raw[1:])
			return
		case "search":
			runSearch(raw[1:])
			return
		case "events":
			runEvents(raw[1:])
			return
		}
		first := raw[0]
		// Any non-flag first positional that didn't match a subcommand is
		// an error; bare flag invocation falls through to cost.
		if !strings.HasPrefix(first, "-") {
			fmt.Fprintf(os.Stderr, "walker: unknown subcommand: %s\n", first)
			fmt.Fprintln(os.Stderr, "Run 'agent-walker --help' for usage.")
			os.Exit(2)
		}
	}
	runCost(raw)
}

func runCost(rawArgs []string) {
	started := time.Now()

	args, err := parseArguments(rawArgs)
	if err != nil {
		fmt.Fprintf(os.Stderr, "walker: %v\n", err)
		fmt.Fprintln(os.Stderr, "Run 'agent-walker --help' for usage.")
		os.Exit(2)
	}

	periodCutoff := args.nowUnix - float64(args.periodSeconds)
	earliest := math.Min(periodCutoff, args.winStartUnix)

	roots := ResolveRoots(args.projectsRoot, args.projectsRootExplicit,
		args.extraProjectsRoots, args.archiveRoots, args.readConfig)
	groups := discoverGroups(roots, earliest)

	// Count totals before we consume the map.
	totalGroups := uint64(len(groups))
	var totalFiles uint64
	for _, paths := range groups {
		totalFiles += uint64(len(paths))
	}

	// Collect groups as slices for concurrent processing.
	groupSlices := make([][]string, 0, len(groups))
	for _, paths := range groups {
		groupSlices = append(groupSlices, paths)
	}

	numWorkers := effectiveWorkerCount(runtime.NumCPU())

	type result struct {
		trailing float64
		window   float64
	}

	work := make(chan []string, len(groupSlices))
	results := make(chan result, len(groupSlices))

	var workerGroup sync.WaitGroup
	for workerIndex := 0; workerIndex < numWorkers; workerIndex++ {
		workerGroup.Add(1)
		go func() {
			defer workerGroup.Done()
			for paths := range work {
				r := walkGroup(paths, periodCutoff, args.winStartUnix)
				results <- result(r)
			}
		}()
	}

	// Feed work.
	for _, paths := range groupSlices {
		work <- paths
	}
	close(work)

	// Close results once all workers are done.
	go func() {
		workerGroup.Wait()
		close(results)
	}()

	// Collect results.
	var totalTrailing, totalWindow float64
	for r := range results {
		totalTrailing += r.trailing
		totalWindow += r.window
	}

	elapsedMS := uint64(time.Since(started).Milliseconds())

	out := output{
		TrailingUSD: totalTrailing,
		WindowUSD:   totalWindow,
		FilesWalked: totalFiles,
		Groups:      totalGroups,
		ElapsedMS:   elapsedMS,
	}

	// Marshal with 6-decimal precision matching the Rust reference output.
	// encoding/json will use shortest representation, so we format manually.
	fmt.Printf(
		"{\"trailing_usd\":%.6f,\"window_usd\":%.6f,\"files_walked\":%d,\"groups\":%d,\"elapsed_ms\":%d}\n",
		out.TrailingUSD, out.WindowUSD, out.FilesWalked, out.Groups, out.ElapsedMS,
	)

	_ = out // fields printed above via fmt.Printf
}
