// Compressed archive support: zstd inflate at the transcript-read chokepoint,
// transcript file-name classification shared by every discovery path, and
// expansion of a claude-archive root into one claude-code layout root per
// immediate <archive>/<hostname> subdirectory.
//
// See ../SPEC.md sections "Roots", "Discovery", and "Filters".

package main

import (
	"bytes"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"

	"github.com/klauspost/compress/zstd"
)

const (
	archiveDirectoryName = "claude-archive"
	transcriptSuffix     = ".jsonl"
	compressedSuffix     = ".jsonl.zst"
	subagentPrefix       = "agent-"
)

// One shared stateless decoder. zstd.Decoder created with a nil reader is
// safe for concurrent DecodeAll calls, which matters because discovery fans
// files out across workers. Concurrency 0 sets decoder concurrency to initial
// GOMAXPROCS; the library default caps at min(4, GOMAXPROCS) and leaves
// workers waiting.
var sharedZstdDecoder = func() *zstd.Decoder {
	decoder, _ := zstd.NewReader(nil, zstd.WithDecoderConcurrency(0))
	return decoder
}()

func defaultArchiveRoot() string {
	if home := homeDirectory(); home != "" {
		return filepath.Join(home, archiveDirectoryName)
	}
	return archiveDirectoryName
}

func parentSessionID(name string) (string, bool) {
	if trimmed, found := strings.CutSuffix(name, compressedSuffix); found {
		return trimmed, true
	}
	if trimmed, found := strings.CutSuffix(name, transcriptSuffix); found {
		return trimmed, true
	}
	return "", false
}

func subagentAgentID(name string) (string, bool) {
	trimmed, found := strings.CutPrefix(name, subagentPrefix)
	if !found {
		return "", false
	}
	return parentSessionID(trimmed)
}

func isCompressedTranscript(path string) bool {
	return strings.HasSuffix(path, compressedSuffix)
}

// Immediate subdirectories, sorted ascending by name so the effective root
// order is deterministic. A missing or unreadable path yields nil; the caller
// emits the diagnostic.
func expandArchiveRoot(path string) []string {
	entries, err := os.ReadDir(path)
	if err != nil {
		return nil
	}
	var hosts []string
	for _, entry := range entries {
		if entry.IsDir() {
			hosts = append(hosts, filepath.Join(path, entry.Name()))
		}
	}
	sort.Strings(hosts)
	return hosts
}

// Whole-file read, inflating a .zst in memory. A decode failure emits the one
// stderr line SPEC "Filters" requires and returns the error; callers skip the
// file and continue.
func readTranscript(path string) ([]byte, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	if !isCompressedTranscript(path) {
		return raw, nil
	}
	return inflateTranscript(path, raw, nil)
}

func inflateTranscript(path string, compressed, destination []byte) ([]byte, error) {
	plain, err := sharedZstdDecoder.DecodeAll(compressed, destination)
	if err != nil {
		fmt.Fprintf(os.Stderr, "walker: unreadable archive file, skipping: %s\n", path)
		return nil, err
	}
	return plain, nil
}

// Buffers larger than this are dropped rather than pooled, so one huge
// transcript does not stay resident for the rest of the walk.
const pooledTranscriptLimitBytes = 64 << 20

type transcriptBuffers struct {
	file  bytes.Buffer
	plain []byte
}

var transcriptBufferPool = sync.Pool{New: func() any { return new(transcriptBuffers) }}

// withInflatedArchive calls use with the inflated bytes of a .jsonl.zst
// archive held in recycled buffers; the slice is only valid for that call.
// Unreadable or corrupt archives are skipped as in openTranscript.
func withInflatedArchive(path string, use func(data []byte)) {
	file, err := os.Open(path)
	if err != nil {
		return
	}
	defer func() { _ = file.Close() }()
	buffers := transcriptBufferPool.Get().(*transcriptBuffers)
	defer func() {
		if buffers.file.Cap() <= pooledTranscriptLimitBytes && cap(buffers.plain) <= pooledTranscriptLimitBytes {
			transcriptBufferPool.Put(buffers)
		}
	}()
	buffers.file.Reset()
	if _, err = buffers.file.ReadFrom(file); err != nil {
		return
	}
	plain, err := inflateTranscript(path, buffers.file.Bytes(), buffers.plain[:0])
	if err != nil {
		return
	}
	buffers.plain = plain
	use(plain)
}

// Reader for the line-oriented call sites (see transcript_lines.go). A live .jsonl keeps
// its os.File so the per-line hot path is unchanged; a .jsonl.zst is inflated
// once and served from memory.
func openTranscript(path string) (io.ReadCloser, error) {
	if !isCompressedTranscript(path) {
		return os.Open(path)
	}
	plain, err := readTranscript(path)
	if err != nil {
		return nil, err
	}
	return io.NopCloser(bytes.NewReader(plain)), nil
}
