package main

import (
	"os"
	"path/filepath"
	"testing"
)

func writeTestFile(t *testing.T, path, body string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}
}

// TestGroupWalksParentBeforeSubagents: the parent and a subagent carry the
// same id an hour apart. The parent is walked first, so its copy (1M input,
// bucket 0) wins dedup in pace-hourly, cost and events alike.
func TestGroupWalksParentBeforeSubagents(t *testing.T) {
	root := t.TempDir()
	winStart, _ := parseISO8601("2026-05-10T00:00:00Z")
	turn := func(timestamp, tokens string) string {
		return `{"timestamp":"` + timestamp + `","message":{"role":"assistant","id":"x","model":"claude-sonnet-4-6","usage":{"input_tokens":` + tokens + `}}}` + "\n"
	}
	writeTestFile(t, filepath.Join(root, "proj", "s1.jsonl"), turn("2026-05-10T00:00:10Z", "1000000"))
	writeTestFile(t, filepath.Join(root, "proj", "s1", "subagents", "agent-q.jsonl"), turn("2026-05-10T01:01:40Z", "2000000"))

	groups := discoverGroups([]resolvedRoot{{Path: root}}, winStart, false)
	paths := groups[groupKey{slug: "proj", sessionID: "s1"}]
	if len(paths) != 2 || filepath.Base(paths[0]) != "s1.jsonl" {
		t.Fatalf("group order = %v; want the parent first", paths)
	}

	sparse := walkPaceHourlyGroup(paths, paceHourlySettings{winStartUnix: winStart, buckets: 2})
	if len(sparse) != 1 || sparse[0].index != 0 || !almostEqual(sparse[0].cost, 3.0) {
		t.Errorf("pace-hourly buckets = %+v; want the parent copy in bucket 0", sparse)
	}
	if result := walkGroup(paths, winStart, winStart); !almostEqual(result.window, 3.0) {
		t.Errorf("cost window = %v; want 3.0 from the parent copy", result.window)
	}
	records := walkGroupEvents(paths, "proj", "s1", winStart)
	if len(records) != 1 || records[0].TS != winStart+10 {
		t.Errorf("events = %+v; want the parent copy only", records)
	}
}

// TestSubagentsOrderByLogicalFileName: subagents sort by file name bytes
// ("agent-a-b.jsonl" before "agent-b.jsonl"), and an archive file sorts by its
// name without the .zst suffix: "agent-a.jsonl.zst" orders as "agent-a.jsonl",
// before "agent-a.jsonl.jsonl", although its raw name sorts after it.
func TestSubagentsOrderByLogicalFileName(t *testing.T) {
	root := t.TempDir()
	subagents := filepath.Join(root, "proj", "s1", "subagents")
	for _, name := range []string{"agent-b.jsonl", "agent-a-b.jsonl", "agent-a.jsonl.jsonl", "agent-a.jsonl.zst"} {
		writeTestFile(t, filepath.Join(subagents, name), "")
	}
	writeTestFile(t, filepath.Join(root, "proj", "s1.jsonl.zst"), "")

	paths := discoverGroups([]resolvedRoot{{Path: root}}, 0, false)[groupKey{slug: "proj", sessionID: "s1"}]
	var names []string
	for _, path := range paths {
		names = append(names, filepath.Base(path))
	}
	want := []string{"s1.jsonl.zst", "agent-a-b.jsonl", "agent-a.jsonl.zst", "agent-a.jsonl.jsonl", "agent-b.jsonl"}
	if len(names) != len(want) {
		t.Fatalf("names = %v; want %v", names, want)
	}
	for index := range want {
		if names[index] != want[index] {
			t.Fatalf("names = %v; want %v", names, want)
		}
	}
}
