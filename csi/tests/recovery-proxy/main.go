// Test-image-only fault injector. Production images do not contain this proxy.
package main

import (
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"syscall"
)

func main() {
	if len(os.Args) > 3 && os.Args[1] == "recover" && !slices.Contains(os.Args, "--fail-io") {
		root := filepath.Dir(filepath.Dir(os.Args[3]))
		if _, err := os.Stat(filepath.Join(root, ".test-block-recovery")); err == nil {
			fmt.Fprintln(os.Stderr, "test injection: normal recovery blocked")
			os.Exit(1)
		}
	}
	if err := syscall.Exec("/usr/local/libexec/genblock", os.Args, os.Environ()); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
