// Line iteration shared by cost, events and pace-hourly.

package main

import (
	"bufio"
	"unicode/utf8"
)

// forEachTranscriptLine calls visit with each newline-separated line of the
// transcript at path, inflating a .jsonl.zst first. Plain files stream one
// line at a time with no length cap, so a multi-megabyte line (a base64 image,
// a large tool result) cannot end the walk early. A line that is not valid
// UTF-8 is skipped, as in the other ports: it neither counts nor claims its
// message id. An unreadable file visits nothing.
func forEachTranscriptLine(path string, visit func(line []byte)) {
	file, err := openTranscript(path)
	if err != nil {
		return
	}
	defer file.Close()
	reader := bufio.NewReader(file)
	for {
		line, readErr := reader.ReadBytes('\n')
		if len(line) > 0 {
			if line[len(line)-1] == '\n' {
				line = line[:len(line)-1]
			}
			if utf8.Valid(line) {
				visit(line)
			}
		}
		if readErr != nil {
			return
		}
	}
}
