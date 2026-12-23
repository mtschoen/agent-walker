// Line iteration shared by every mode that walks a transcript.

package main

import (
	"bufio"
	"io"
	"sync"
	"unicode/utf8"
)

// transcriptReadBufferBytes sizes the buffered reader behind each transcript
// walk. Lines shorter than this are served straight from the buffer; a longer
// line is assembled in a separate slice that grows only for that line.
const transcriptReadBufferBytes = 256 * 1024

// transcriptReaders recycles read buffers across files: a walk opens
// thousands of mostly small transcripts, and allocating a fresh buffer for
// each costs more than the reads themselves.
var transcriptReaders = sync.Pool{New: func() any {
	return bufio.NewReaderSize(nil, transcriptReadBufferBytes)
}}

// forEachTranscriptLine calls visit with each newline-separated line of the
// transcript at path, inflating a .jsonl.zst first. Plain files stream one
// line at a time with no length cap, so a multi-megabyte line (a base64 image,
// a large tool result) cannot end the walk early, and memory stays near one
// buffer plus the longest line rather than the whole file. A line that is not
// valid UTF-8 is skipped, as in the other ports: it neither counts nor claims
// its message id. An unreadable file visits nothing. The slice passed to visit
// is only valid for that call.
func forEachTranscriptLine(path string, visit func(line []byte)) {
	file, err := openTranscript(path)
	if err != nil {
		return
	}
	defer func() { _ = file.Close() }()
	forEachLine(file, visit)
}

// forEachTranscriptRawLine is forEachTranscriptLine without the UTF-8 filter,
// for search and beacons, which leave that judgement to their line parsers.
func forEachTranscriptRawLine(path string, visit func(line []byte)) {
	file, err := openTranscript(path)
	if err != nil {
		return
	}
	defer func() { _ = file.Close() }()
	forEachRawLine(file, visit)
}

// forEachLine is forEachRawLine limited to the lines that are valid UTF-8.
func forEachLine(source io.Reader, visit func(line []byte)) {
	forEachRawLine(source, func(line []byte) {
		if utf8.Valid(line) {
			visit(line)
		}
	})
}

// forEachRawLine splits source on '\n' and visits every line, including empty
// ones; a final line without a trailing newline is visited too. A read error
// ends the walk as end of input does.
func forEachRawLine(source io.Reader, visit func(line []byte)) {
	reader := transcriptReaders.Get().(*bufio.Reader)
	reader.Reset(source)
	defer func() {
		reader.Reset(nil)
		transcriptReaders.Put(reader)
	}()
	var longLine []byte
	for {
		chunk, err := reader.ReadSlice('\n')
		if err == bufio.ErrBufferFull {
			longLine = append(longLine, chunk...)
			continue
		}
		line := chunk
		if len(longLine) > 0 {
			longLine = append(longLine, chunk...)
			line = longLine
		}
		if err == nil {
			line = line[:len(line)-1]
		} else if len(line) == 0 {
			return
		}
		visit(line)
		longLine = longLine[:0]
		if err != nil {
			return
		}
	}
}
