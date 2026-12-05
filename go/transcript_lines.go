// Line iteration shared by cost, events and pace-hourly.

package main

import "bytes"

// forEachTranscriptLine calls visit with each newline-separated line of the
// transcript at path, inflating a .jsonl.zst first. The whole file is read at
// once, so no line length cap exists: a multi-megabyte line (a base64 image, a
// large tool result) cannot end the walk early. An unreadable file visits
// nothing.
func forEachTranscriptLine(path string, visit func(line []byte)) {
	content, err := readTranscript(path)
	if err != nil {
		return
	}
	for len(content) > 0 {
		var line []byte
		if end := bytes.IndexByte(content, '\n'); end >= 0 {
			line, content = content[:end], content[end+1:]
		} else {
			line, content = content, nil
		}
		visit(line)
	}
}
