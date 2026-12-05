// Transcript discovery: find every JSONL file under the effective roots, apply
// the mtime filter, group files by (slug, session_id), and order each group the
// way SPEC "Discovery" requires so dedup keeps the same copy in every port.

package main

import (
	"fmt"
	"os"
	"path/filepath"
	"sort"
)

// groupKey identifies a unique (slug, session) pair.
type groupKey struct {
	slug      string
	sessionID string
}

// subagentFile is one subagent transcript with the name it orders by: the
// file name with any archive .zst suffix removed.
type subagentFile struct {
	logicalName string
	path        string
}

// sessionFiles collects one group's files before they are ordered.
type sessionFiles struct {
	parent    string
	subagents []subagentFile
}

// orderedPaths is the in-group walk order: the parent transcript first, then
// the subagent transcripts in ascending byte order of logical file name.
func (files *sessionFiles) orderedPaths() []string {
	sort.Slice(files.subagents, func(left, right int) bool {
		return files.subagents[left].logicalName < files.subagents[right].logicalName
	})
	paths := make([]string, 0, len(files.subagents)+1)
	if files.parent != "" {
		paths = append(paths, files.parent)
	}
	for _, subagent := range files.subagents {
		paths = append(paths, subagent.path)
	}
	return paths
}

func fileModTimeBefore(info os.FileInfo, earliest float64) bool {
	modTime := info.ModTime()
	unixSeconds := float64(modTime.Unix()) + float64(modTime.Nanosecond())/1e9
	return unixSeconds < earliest
}

// discovery holds the state shared by one discoverGroups call: the logical
// files already claimed (an earlier root wins) and the groups being built.
type discovery struct {
	earliest float64
	claimed  map[string]struct{}
	sessions map[groupKey]*sessionFiles
}

// claim reports whether the logical file key is new, recording it if so.
func (state *discovery) claim(key string) bool {
	if _, exists := state.claimed[key]; exists {
		return false
	}
	state.claimed[key] = struct{}{}
	return true
}

func (state *discovery) session(group groupKey) *sessionFiles {
	files, exists := state.sessions[group]
	if !exists {
		files = &sessionFiles{}
		state.sessions[group] = files
	}
	return files
}

// recent reports whether a directory entry is a regular file modified at or
// after the earliest cutoff.
func (state *discovery) recent(entry os.DirEntry) bool {
	info, err := entry.Info()
	return err == nil && info.Mode().IsRegular() && !fileModTimeBefore(info, state.earliest)
}

// discoverGroups finds all JSONL files under every root, applies the mtime
// filter, and groups them by (slug, session_id) in walk order. When
// includeAntigravity is true, <root>/<id>/.system_generated/logs/transcript.jsonl
// is added under ("antigravity", <id>).
func discoverGroups(roots []resolvedRoot, earliest float64, includeAntigravity bool) map[groupKey][]string {
	state := &discovery{
		earliest: earliest,
		claimed:  make(map[string]struct{}),
		sessions: make(map[groupKey]*sessionFiles),
	}
	for _, resolved := range roots {
		skippedSuffixes := state.discoverRoot(resolved.Path)
		if resolved.FromArchive && skippedSuffixes > 0 {
			fmt.Fprintf(os.Stderr,
				"walker: %s: skipped %d files with an unrecognized suffix\n",
				resolved.Path, skippedSuffixes)
		}
	}
	if includeAntigravity {
		state.discoverAntigravity(roots)
	}
	groups := make(map[groupKey][]string, len(state.sessions))
	for group, files := range state.sessions {
		groups[group] = files.orderedPaths()
	}
	return groups
}

// discoverRoot walks one claude-code layout root and returns how many files it
// skipped for an unrecognized suffix.
func (state *discovery) discoverRoot(root string) int {
	skippedSuffixes := 0
	slugEntries, err := os.ReadDir(root)
	if err != nil {
		return 0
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
		for _, dirEntry := range entries {
			if dirEntry.IsDir() {
				subagentsDir := filepath.Join(slugDir, dirEntry.Name(), "subagents")
				skippedSuffixes += state.discoverSubagents(subagentsDir, groupKey{slug: slug, sessionID: dirEntry.Name()})
				continue
			}
			sessionID, ok := parentSessionID(dirEntry.Name())
			if !ok {
				skippedSuffixes++
				continue
			}
			if !state.recent(dirEntry) || !state.claim(slug+"\x00"+sessionID+"\x00") {
				continue
			}
			state.session(groupKey{slug: slug, sessionID: sessionID}).parent = filepath.Join(slugDir, dirEntry.Name())
		}
	}
	return skippedSuffixes
}

func (state *discovery) discoverSubagents(subagentsDir string, group groupKey) int {
	subEntries, err := os.ReadDir(subagentsDir)
	if err != nil {
		return 0
	}
	skipped := 0
	for _, subEntry := range subEntries {
		if subEntry.IsDir() {
			continue
		}
		agentID, ok := subagentAgentID(subEntry.Name())
		if !ok {
			skipped++
			continue
		}
		if !state.recent(subEntry) || !state.claim(group.slug+"\x00"+group.sessionID+"\x00"+agentID) {
			continue
		}
		files := state.session(group)
		files.subagents = append(files.subagents, subagentFile{
			logicalName: subagentPrefix + agentID + transcriptSuffix,
			path:        filepath.Join(subagentsDir, subEntry.Name()),
		})
	}
	return skipped
}

func (state *discovery) discoverAntigravity(roots []resolvedRoot) {
	for _, resolved := range roots {
		entries, err := os.ReadDir(resolved.Path)
		if err != nil {
			continue
		}
		for _, brainEntry := range entries {
			if !brainEntry.IsDir() {
				continue
			}
			brainID := brainEntry.Name()
			transcriptPath := filepath.Join(resolved.Path, brainID, ".system_generated", "logs", "transcript.jsonl")
			info, err := os.Stat(transcriptPath)
			if err != nil || !info.Mode().IsRegular() || fileModTimeBefore(info, state.earliest) {
				continue
			}
			if !state.claim("antigravity\x00" + brainID + "\x00") {
				continue
			}
			state.session(groupKey{slug: "antigravity", sessionID: brainID}).parent = transcriptPath
		}
	}
}
