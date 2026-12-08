package driver

import (
	"context"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
)

func TestRealStartupCleanup(t *testing.T) {
	binary := os.Getenv("GENBLOCK_REAL_BINARY")
	if binary == "" || os.Geteuid() != 0 {
		t.Skip("opt-in root test: set GENBLOCK_REAL_BINARY to a built genblock")
	}
	for _, delay := range []string{".2", "1.5"} {
		t.Run(delay, func(t *testing.T) {
			before, err := filepath.Glob("/sys/class/ublk-char/ublkc*")
			if err != nil {
				t.Fatal(err)
			}
			root := t.TempDir()
			volume := filepath.Join(root, "volume")
			if output, err := exec.Command(binary, "create", volume, "1048576", "--directory").CombinedOutput(); err != nil {
				t.Fatal(string(output), err)
			}
			wrapper := filepath.Join(root, "genblock")
			script := fmt.Sprintf("#!/bin/bash\nif [[ \"$1\" == start ]]; then\nexec %q \"$@\" > >(sleep %s; cat)\nelse\nexec %q \"$@\"\nfi\n", binary, delay, binary)
			if err := os.WriteFile(wrapper, []byte(script), 0700); err != nil {
				t.Fatal(err)
			}
			ctx, cancel := context.WithTimeout(context.Background(), 50*time.Millisecond)
			defer cancel()
			_, err = (CommandBackend{Binary: wrapper}).Start(ctx, volume)
			if err == nil || strings.Contains(err.Error(), "cleanup failed") || strings.Contains(err.Error(), "ID unavailable") || strings.Contains(err.Error(), "exit unconfirmed") {
				t.Fatal("late real-device startup was not cleaned", err)
			}
			after, err := filepath.Glob("/sys/class/ublk-char/ublkc*")
			if err != nil || !slices.Equal(before, after) {
				t.Fatal("kernel control allocation leaked", before, after, err)
			}
		})
	}
}
