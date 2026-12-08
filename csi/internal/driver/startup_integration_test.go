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

func TestRealRefusedStartPreservesWaitingDevice(t *testing.T) {
	binary := os.Getenv("GENBLOCK_REAL_BINARY")
	if binary == "" || os.Geteuid() != 0 {
		t.Skip("opt-in root test: set GENBLOCK_REAL_BINARY to a built genblock")
	}
	volume := filepath.Join(t.TempDir(), "volume")
	backend := CommandBackend{Binary: binary}
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	if output, err := backend.Run(ctx, "create", volume, "1048576", "--directory"); err != nil {
		t.Fatal(string(output), err)
	}
	process, err := backend.Start(ctx, volume)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if process.Alive() {
			_ = process.Stop(context.Background())
		} else {
			_, _ = backend.Run(context.Background(), "stop", "--volume", volume)
		}
	})
	device := process.Device()
	if err := process.Detach(ctx); err != nil {
		t.Fatal(err)
	}
	if second, err := backend.Start(ctx, volume); err == nil {
		_ = second.Stop(ctx)
		t.Fatal("second start accepted an existing runtime")
	}
	if _, err := os.Stat(device); err != nil {
		t.Fatal("refused start removed waiting device", err)
	}
	for {
		recovered, err := backend.Recover(ctx, volume, false)
		if err == nil {
			process = recovered
			break
		}
		if ctx.Err() != nil {
			t.Fatal(err)
		}
		time.Sleep(20 * time.Millisecond)
	}
	if process.Device() != device {
		t.Fatal("recovered a different device")
	}
}
