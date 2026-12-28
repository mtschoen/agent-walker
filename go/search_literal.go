// Byte-level necessary conditions for a literal (non --regex) search pattern.
// Both checks only ever skip work that cannot produce a match: a true answer
// means "run the real matcher", never "this is a hit".

package main

import (
	"bytes"
	"encoding/binary"
	"math/bits"
	"strconv"
	"strings"
)

// UTF-8 encodings of the only two non-ASCII code points that Unicode simple
// case folding pairs with an ASCII letter.
var (
	kelvinSignBytes = []byte("\u212a") // folds with k
	longSBytes      = []byte("\u017f") // folds with s
)

// letterFrequencyOrder lists the ASCII letters from most to least common. The
// rarest byte of a pattern anchors the case-insensitive scan.
const letterFrequencyOrder = "etaoinsrhldcumfpgwybvkxjqz"

type literalScanner struct {
	needle        []byte // ASCII-lowercased unless caseSensitive
	caseSensitive bool
	anchor        int // index into needle of the byte pair the scan looks for
}

// newLiteralScanner returns nil when the pattern has no sound byte-level
// check: a regex, an empty pattern or one with non-ASCII bytes.
func newLiteralScanner(pattern string, isRegex, caseSensitive bool) *literalScanner {
	if isRegex || pattern == "" || !isASCIIString(pattern) {
		return nil
	}
	if caseSensitive {
		return &literalScanner{needle: []byte(pattern), caseSensitive: true}
	}
	scanner := &literalScanner{needle: asciiLowerBytes(pattern)}
	best := 0
	for index := 0; index+1 < len(scanner.needle); index++ {
		if rank := anchorRank(scanner.needle[index]) + anchorRank(scanner.needle[index+1]); rank > best {
			best, scanner.anchor = rank, index
		}
	}
	return scanner
}

// anchorRank scores how rare a lowercase pattern byte is expected to be.
func anchorRank(character byte) int {
	if character == ' ' {
		return -1
	}
	if position := strings.IndexByte(letterFrequencyOrder, character); position >= 0 {
		return position
	}
	// Digits and punctuation: rarer than the common half of the alphabet.
	return len(letterFrequencyOrder) / 2
}

// mightMatch reports whether decoded text could hold a match. It is exact for
// a case-sensitive pattern.
func (scanner *literalScanner) mightMatch(text []byte) bool {
	if scanner.caseSensitive {
		return bytes.Contains(text, scanner.needle)
	}
	if scanner.containsFolded(text) {
		return true
	}
	return scanner.hasByte('k') && bytes.Contains(text, kelvinSignBytes) ||
		scanner.hasByte('s') && bytes.Contains(text, longSBytes)
}

func (scanner *literalScanner) hasByte(character byte) bool {
	return bytes.IndexByte(scanner.needle, character) >= 0
}

const (
	everyByte     = 0x0101010101010101
	everyHighBit  = 0x8080808080808080
	asciiCaseBit  = 'a' - 'A'
	wordSizeBytes = 8
)

// foldedWord returns the mask and value that make (word|mask)^value zero in
// exactly the bytes equal to character in either case.
func foldedWord(character byte) (mask, value uint64) {
	if character >= 'a' && character <= 'z' {
		mask = asciiCaseBit * everyByte
	}
	return mask, uint64(character) * everyByte
}

// containsFolded is an ASCII case-insensitive substring search. It tests eight
// positions at a time for the anchor byte pair, which stays fast on long
// inputs where a single anchor byte would stop the scan every few dozen bytes.
func (scanner *literalScanner) containsFolded(text []byte) bool {
	last := len(text) - len(scanner.needle) // last possible match start
	if last < 0 {
		return false
	}
	start := 0
	if len(scanner.needle) > 1 {
		firstMask, firstValue := foldedWord(scanner.needle[scanner.anchor])
		secondMask, secondValue := foldedWord(scanner.needle[scanner.anchor+1])
		for ; start+scanner.anchor+wordSizeBytes < len(text); start += wordSizeBytes {
			position := start + scanner.anchor
			first := (binary.LittleEndian.Uint64(text[position:]) | firstMask) ^ firstValue
			second := (binary.LittleEndian.Uint64(text[position+1:]) | secondMask) ^ secondValue
			difference := first | second
			// Flags the high bit of each zero byte (and possibly of bytes above
			// one, which matchesAt rejects).
			for found := (difference - everyByte) &^ difference & everyHighBit; found != 0; found &= found - 1 {
				candidate := start + bits.TrailingZeros64(found)/wordSizeBytes
				if candidate <= last && scanner.matchesAt(text[candidate:]) {
					return true
				}
			}
		}
	}
	// The tail shorter than a word, and one-byte patterns.
	for ; start <= last; start++ {
		if scanner.matchesAt(text[start:]) {
			return true
		}
	}
	return false
}

func (scanner *literalScanner) matchesAt(text []byte) bool {
	for index, expected := range scanner.needle {
		character := text[index]
		if character >= 'A' && character <= 'Z' {
			character += 'a' - 'A'
		}
		if character != expected {
			return false
		}
	}
	return true
}

// searchPrefilter decides from a whole transcript's raw JSON bytes whether any
// of its extracted text could match, so that other files skip JSON parsing.
type searchPrefilter struct{ scanner *literalScanner }

// newSearchPrefilter returns nil when raw bytes prove nothing about extracted
// text: see newLiteralScanner, plus patterns holding a character that JSON
// always escapes, and, under --include-tool-blocks, JSON punctuation, which can
// span whitespace that compacting a tool_use input removes.
func newSearchPrefilter(args searchArgs) *searchPrefilter {
	scanner := newLiteralScanner(args.Pattern, args.Regex, args.CaseSensitive)
	if scanner == nil {
		return nil
	}
	for _, character := range []byte(args.Pattern) {
		if character == '"' || character == '\\' || character < 0x20 || character == 0x7f {
			return nil
		}
	}
	if args.IncludeToolBlocks && strings.ContainsAny(args.Pattern, "{}[],:") {
		return nil
	}
	return &searchPrefilter{scanner: scanner}
}

func (prefilter *searchPrefilter) mightContain(data []byte) bool {
	return prefilter.scanner.mightMatch(data) || prefilter.escapesPatternCharacter(data)
}

// escapesPatternCharacter reports whether data spells any character the
// pattern could match as a JSON escape (`\/` or `\uXXXX`), in which case the
// decoded text can match although the raw bytes do not.
func (prefilter *searchPrefilter) escapesPatternCharacter(data []byte) bool {
	scanner := prefilter.scanner
	if scanner.hasByte('/') && bytes.Contains(data, []byte(`\/`)) {
		return true
	}
	marker := []byte(`\u`)
	for {
		offset := bytes.Index(data, marker)
		if offset < 0 || len(data)-offset < 6 {
			return false
		}
		data = data[offset+len(marker):]
		codePoint, err := strconv.ParseUint(string(data[:4]), 16, 32)
		if err != nil {
			continue
		}
		switch {
		case codePoint < 0x80:
			character := byte(codePoint)
			if !scanner.caseSensitive && character >= 'A' && character <= 'Z' {
				character += 'a' - 'A'
			}
			if scanner.hasByte(character) {
				return true
			}
		case scanner.caseSensitive:
		case codePoint == 0x212a && scanner.hasByte('k'), codePoint == 0x17f && scanner.hasByte('s'):
			return true
		}
	}
}
