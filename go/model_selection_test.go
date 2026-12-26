package main

import (
	"encoding/json"
	"testing"
)

func settingsLine(t *testing.T, entryType, content string) []byte {
	t.Helper()
	line, err := json.Marshal(map[string]string{"type": entryType, "content": content})
	if err != nil {
		t.Fatal(err)
	}
	return line
}

func modelChange(target string) string {
	return settingsChangeTag + "\n" + modelSelectionNotice + "None to " + target
}

func TestSelectedModelNormalizesDisplayNames(t *testing.T) {
	for target, expected := range map[string]string{
		"Gemini 4 Hydrogen (Medium). More.": "gemini-4-hydrogen-medium",
		"Gemini 3.5 Flash (High).":          "gemini-3.5-flash-high",
		"Orchestrator (Neon)\nMore.":        "orchestrator-neon",
		"Claude Opus 5.5":                   "claude-opus-5.5",
		"None.":                             "",
		"()":                                "",
		"":                                  "",
	} {
		if got := selectedModel(settingsLine(t, "USER_INPUT", modelChange(target))); got != expected {
			t.Errorf("%q: got %q, want %q", target, got, expected)
		}
	}
}

func TestSelectedModelIgnoresOtherLines(t *testing.T) {
	good := modelChange("Gemini 4 Neon (High)")
	for _, line := range [][]byte{
		settingsLine(t, "PLANNER_RESPONSE", good),
		settingsLine(t, "USER_INPUT", "<OTHER> "+modelSelectionNotice+"None to Neon "+settingsChangeMarker),
		settingsLine(t, "USER_INPUT", settingsChangeTag+" nothing changed"),
		[]byte(`["USER_SETTINGS_CHANGE"]`),
		[]byte(`{"note":"USER_SETTINGS_CHANGE"}`),
		[]byte(`{"type":"USER_INPUT","content":7,"note":"USER_SETTINGS_CHANGE"}`),
		[]byte(`{"type":"USER_INPUT"} USER_SETTINGS_CHANGE`),
	} {
		if got := selectedModel(line); got != "" {
			t.Errorf("%s: got %q", line, got)
		}
	}
}

func TestTurnReaderFillsOnlyAMissingPlannerModel(t *testing.T) {
	var reader turnReader
	planner := func(model string) []byte {
		return []byte(`{"type":"PLANNER_RESPONSE","model":"` + model + `"}`)
	}
	if turn, _ := reader.read(planner("")); turn.model != "" {
		t.Fatalf("no selection yet: %q", turn.model)
	}
	if _, ok := reader.read(settingsLine(t, "USER_INPUT", modelChange("Neon"))); ok {
		t.Fatal("a settings line is not a turn")
	}
	for model, expected := range map[string]string{"": "neon", "carbon": "carbon"} {
		if turn, _ := reader.read(planner(model)); turn.model != expected {
			t.Errorf("%q: got %q, want %q", model, turn.model, expected)
		}
	}
}
