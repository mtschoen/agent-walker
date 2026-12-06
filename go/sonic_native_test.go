package main

import (
	"runtime"
	"testing"

	"github.com/bytedance/sonic"
)

// TestSonicNativeDecoderActive fails when sonic compiled its encoding/json
// fallback for the toolchain go.mod selects. The fallback is roughly four
// times slower, prints a warning to stderr on every run, and ignores the
// CaseSensitive option the transcript decoder relies on. A toolchain bump past
// the range the pinned sonic supports lands here first: bump sonic with it.
func TestSonicNativeDecoderActive(t *testing.T) {
	if runtime.GOARCH != "amd64" && runtime.GOARCH != "arm64" {
		t.Skipf("sonic has no native decoder for %s", runtime.GOARCH)
	}
	if sonic.APIKind != sonic.UseSonicJSON {
		t.Fatalf("sonic uses its encoding/json fallback under %s; bump github.com/bytedance/sonic to a release that supports this toolchain", runtime.Version())
	}
}
