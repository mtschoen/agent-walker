// pace-hourly subcommand: hourly USD buckets since --win-start (the weekly
// pace needle). Mirrors cpp/pace_hourly.cpp and ../SPEC.md "pace-hourly".
package main

import (
	"bufio"
	"fmt"
	"math"
	"os"
	"runtime"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

const (
	maximumPaceHourlyBuckets = 1_000_000.0
	paceHourlyUsageLine      = "usage: agent-walker pace-hourly --win-start <unix> [--now <unix>] [--pool gemini|3p] [root flags]\n"
)

type paceHourlyArguments struct {
	winStartUnix         float64
	winStartSet          bool
	nowUnix              float64
	nowSet               bool
	pool                 string
	projectsRoot         string
	projectsRootExplicit bool
	extraProjectsRoots   []string
	archiveRoots         []string
	readConfig           bool
	showVersion          bool
	errorMessage         string
}

// parseFiniteFloat accepts only the decimal grammar the other ports accept:
// optional sign, digits with an optional fraction, optional exponent. The
// character screen keeps ParseFloat's hex floats and underscores out.
func parseFiniteFloat(raw string) (float64, bool) {
	if strings.Trim(raw, "0123456789+-.eE") != "" {
		return 0, false
	}
	value, err := strconv.ParseFloat(raw, 64)
	if err != nil || math.IsNaN(value) || math.IsInf(value, 0) {
		return 0, false
	}
	return value, true
}

func parsePaceHourlyArguments(args []string) paceHourlyArguments {
	parsed := paceHourlyArguments{readConfig: true}
	for index := 0; index < len(args) && parsed.errorMessage == ""; index++ {
		flag := args[index]
		takesValue := flag == "--win-start" || flag == "--now" || flag == "--pool" ||
			flag == "--projects-root" || flag == "--extra-projects-root" || flag == "--archive-root"
		if takesValue && index+1 >= len(args) {
			parsed.errorMessage = flag + " needs a value"
			break
		}
		switch flag {
		case "--win-start":
			index++
			value, ok := parseFiniteFloat(args[index])
			if !ok {
				parsed.errorMessage = "--win-start: invalid number"
				break
			}
			parsed.winStartUnix = value
			parsed.winStartSet = true
		case "--now":
			index++
			value, ok := parseFiniteFloat(args[index])
			if !ok {
				parsed.errorMessage = "--now: invalid number"
				break
			}
			parsed.nowUnix = value
			parsed.nowSet = true
		case "--pool":
			index++
			value := args[index]
			if value == "gemini" || value == "3p" {
				parsed.pool = value
			} else {
				parsed.errorMessage = "--pool: expected gemini or 3p"
			}
		case "--projects-root":
			index++
			parsed.projectsRoot = args[index]
			parsed.projectsRootExplicit = true
		case "--extra-projects-root":
			index++
			parsed.extraProjectsRoots = append(parsed.extraProjectsRoots, args[index])
		case "--archive-root":
			index++
			parsed.archiveRoots = append(parsed.archiveRoots, args[index])
		case "--no-config":
			parsed.readConfig = false
		case "--version":
			parsed.showVersion = true
			return parsed
		default:
			parsed.errorMessage = "unknown flag: " + flag
		}
	}
	if parsed.errorMessage == "" && !parsed.winStartSet {
		parsed.errorMessage = "--win-start is required"
	}
	return parsed
}

func paceHourlyBucketCount(winStartUnix, nowUnix float64) (int, bool) {
	hours := math.Floor((nowUnix-winStartUnix)/3600.0) + 1.0
	if hours > maximumPaceHourlyBuckets {
		return 0, false
	}
	if hours < 1.0 {
		return 1, true
	}
	return int(hours), true
}

type sparseBucket struct {
	index int
	cost  float64
}

func mergeSparseBuckets(hourly []float64, sparse []sparseBucket) {
	for _, entry := range sparse {
		hourly[entry.index] += entry.cost
	}
}

type paceHourlySettings struct {
	winStartUnix float64
	buckets      int
	pool         string
}

// acceptPaceHourlyLine runs one line through the pace-hourly accept rules.
// An id is marked seen only after the line validates (parseable timestamp and
// inside the window), and model carry-forward applies among accepted turns of
// one file.
func acceptPaceHourlyLine(line []byte, settings paceHourlySettings, seenIDs map[string]struct{}, carriedModel *string) (int, float64, bool) {
	turn, ok := readTurn(line)
	if !ok || !turn.isAssistant {
		return 0, 0, false
	}
	if turn.messageID != "" {
		if _, exists := seenIDs[turn.messageID]; exists {
			return 0, 0, false
		}
	}
	if turn.timestamp == "" {
		return 0, 0, false
	}
	parsedTimestamp, ok := parseISO8601(turn.timestamp)
	if !ok || parsedTimestamp < settings.winStartUnix {
		return 0, 0, false
	}
	if turn.messageID != "" {
		seenIDs[turn.messageID] = struct{}{}
	}
	if turn.model != "" {
		*carriedModel = turn.model
	}
	if settings.pool != "" && !(turn.isAntigravity && poolForModel(*carriedModel) == settings.pool) {
		return 0, 0, false
	}
	hours := math.Floor((parsedTimestamp - settings.winStartUnix) / 3600.0)
	if hours >= float64(settings.buckets) {
		return 0, 0, false
	}
	return int(hours), costFor(turn.usage, *carriedModel), true
}

func walkPaceHourlyGroup(paths []string, settings paceHourlySettings) []sparseBucket {
	byBucket := make(map[int]float64)
	seenIDs := make(map[string]struct{})

	for _, path := range paths {
		file, err := openTranscript(path)
		if err != nil {
			continue
		}
		carriedModel := ""
		scanner := bufio.NewScanner(file)
		scanner.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)
		for scanner.Scan() {
			bucketIndex, cost, accepted := acceptPaceHourlyLine(scanner.Bytes(), settings, seenIDs, &carriedModel)
			if accepted {
				byBucket[bucketIndex] += cost
			}
		}
		file.Close()
	}

	sparse := make([]sparseBucket, 0, len(byBucket))
	for bucketIndex, cost := range byBucket {
		sparse = append(sparse, sparseBucket{index: bucketIndex, cost: cost})
	}
	sort.Slice(sparse, func(left, right int) bool {
		return sparse[left].index < sparse[right].index
	})
	return sparse
}

func formatPaceHourlyOutput(hourly []float64, winStartUnix float64, filesWalked, groups int, elapsedMS int64) string {
	var builder strings.Builder
	builder.Grow(len(hourly)*10 + 96)
	builder.WriteString(`{"hourly":[`)
	for index, cost := range hourly {
		if index > 0 {
			builder.WriteByte(',')
		}
		builder.WriteString(strconv.FormatFloat(cost, 'f', 6, 64))
	}
	builder.WriteString(`],"win_start":`)
	builder.WriteString(fmt.Sprintf("%.17g", winStartUnix))
	builder.WriteString(`,"buckets":`)
	builder.WriteString(strconv.Itoa(len(hourly)))
	builder.WriteString(`,"files_walked":`)
	builder.WriteString(strconv.Itoa(filesWalked))
	builder.WriteString(`,"groups":`)
	builder.WriteString(strconv.Itoa(groups))
	builder.WriteString(`,"elapsed_ms":`)
	builder.WriteString(strconv.FormatInt(elapsedMS, 10))
	builder.WriteString("}\n")
	return builder.String()
}

func runPaceHourly(args []string) int {
	started := time.Now()
	parsed := parsePaceHourlyArguments(args)
	if parsed.showVersion {
		fmt.Println(version)
		return 0
	}
	if parsed.errorMessage != "" {
		fmt.Fprintf(os.Stderr, "walker: pace-hourly: %s\n%s", parsed.errorMessage, paceHourlyUsageLine)
		return 2
	}

	nowUnix := parsed.nowUnix
	if !parsed.nowSet {
		nowUnix = float64(time.Now().UnixNano()) / 1e9
	}
	buckets, ok := paceHourlyBucketCount(parsed.winStartUnix, nowUnix)
	if !ok {
		fmt.Fprintf(os.Stderr,
			"walker: pace-hourly: window too long (more than 1000000 hourly buckets between --win-start and --now)\n%s",
			paceHourlyUsageLine)
		return 2
	}

	primary := parsed.projectsRoot
	if !parsed.projectsRootExplicit {
		primary = defaultProjectsRoot()
	}
	roots := ResolveRoots(primary, parsed.projectsRootExplicit, parsed.extraProjectsRoots, parsed.archiveRoots, parsed.readConfig)
	groups := discoverGroups(roots, parsed.winStartUnix, true)

	filesWalked := 0
	groupSlices := make([][]string, 0, len(groups))
	for _, paths := range groups {
		filesWalked += len(paths)
		groupSlices = append(groupSlices, paths)
	}

	settings := paceHourlySettings{
		winStartUnix: parsed.winStartUnix,
		buckets:      buckets,
		pool:         parsed.pool,
	}
	results := make([][]sparseBucket, len(groupSlices))
	workerCount := effectiveWorkerCount(runtime.NumCPU())
	var nextIndex atomic.Int64
	var workerGroup sync.WaitGroup
	for worker := 0; worker < workerCount; worker++ {
		workerGroup.Add(1)
		go func() {
			defer workerGroup.Done()
			for {
				index := int(nextIndex.Add(1) - 1)
				if index >= len(groupSlices) {
					return
				}
				results[index] = walkPaceHourlyGroup(groupSlices[index], settings)
			}
		}()
	}
	workerGroup.Wait()

	hourly := make([]float64, buckets)
	for _, sparse := range results {
		mergeSparseBuckets(hourly, sparse)
	}

	elapsedMS := time.Since(started).Milliseconds()
	_, _ = os.Stdout.WriteString(formatPaceHourlyOutput(hourly, parsed.winStartUnix, filesWalked, len(groupSlices), elapsedMS))
	return 0
}
