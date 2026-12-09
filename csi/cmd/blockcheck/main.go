package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"flag"
	"fmt"
	"log"
	"os"
	"os/signal"
	"sync/atomic"
	"syscall"
	"time"
	"unsafe"
)

var ignoredTerms atomic.Uint64

func main() {
	device := flag.String("device", "/dev/genblock", "disposable test block device")
	hold := flag.Bool("hold", false, "keep reading with the same open device descriptor")
	recovery := flag.Bool("recovery-workload", false, "checksummed write/verify workload with loopback test control")
	restart := flag.Bool("restart-workload", false, "flushed append-only workload with an on-device reboot checkpoint")
	ignoreTerm := flag.Bool("ignore-sigterm", false, "test shutdown grace expiry while checked I/O continues")
	control := flag.String("workload-command", "", "send status, verify, expect-eio or pending-read to the workload")
	flag.Parse()
	if *control != "" {
		workloadCommand(*control)
		return
	}
	if *ignoreTerm {
		signals := make(chan os.Signal, 1)
		signal.Notify(signals, syscall.SIGTERM)
		go func() {
			for range signals {
				ignoredTerms.Add(1)
				log.Print("ignoring SIGTERM; continuing checked writes until SIGKILL")
			}
		}()
	}
	fd, err := syscall.Open(*device, syscall.O_RDWR|syscall.O_DIRECT, 0)
	if err != nil {
		log.Fatal(err)
	}
	defer syscall.Close(fd)
	var size uint64
	if _, _, errno := syscall.Syscall(syscall.SYS_IOCTL, uintptr(fd), 0x80081272, uintptr(unsafe.Pointer(&size))); errno != 0 {
		log.Fatal(errno)
	}
	if *recovery {
		recoveryWorkload(fd, size)
		return
	}
	if *restart {
		restartWorkload(fd, size)
		return
	}
	if size != 4<<50 {
		log.Fatalf("expected 4 PiB, got %d bytes", size)
	}
	storage := make([]byte, 8192)
	alignment := int((4096 - uintptr(unsafe.Pointer(&storage[0]))%4096) % 4096)
	buffer := storage[alignment : alignment+4096]
	offsets := []int64{1<<50 + 4096, int64(size) - 4096}
	for i, offset := range offsets {
		pattern := bytes.Repeat([]byte{byte(0x51 + i)}, 4096)
		copy(buffer, pattern)
		if n, err := syscall.Pwrite(fd, buffer, offset); err != nil || n != len(buffer) {
			log.Fatalf("write offset=%d count=%d error=%v", offset, n, err)
		}
		if err := syscall.Fsync(fd); err != nil {
			log.Fatal(err)
		}
		clear(buffer)
		if n, err := syscall.Pread(fd, buffer, offset); err != nil || n != len(buffer) || !bytes.Equal(pattern, buffer) {
			log.Fatalf("readback offset=%d count=%d error=%v", offset, n, err)
		}
		fmt.Printf("PASS pattern offset=%d bytes=%d\n", offset, len(buffer))
	}
	if n, err := syscall.Pread(fd, buffer, 65536); err != nil || n != len(buffer) {
		log.Fatalf("generated read: %d %v", n, err)
	}
	first := bytes.Clone(buffer)
	clear(buffer)
	if n, err := syscall.Pread(fd, buffer, 65536); err != nil || n != len(buffer) || !bytes.Equal(first, buffer) {
		log.Fatalf("determinism: %d %v", n, err)
	}
	fmt.Printf("PASS deterministic sha256=%x direct_io=true\n", sha256.Sum256(first))
	if !*hold {
		return
	}
	ctx, cancel := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer cancel()
	ticker := time.NewTicker(time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			n, err := syscall.Pread(fd, buffer, offsets[0])
			if err != nil || n != len(buffer) {
				fmt.Printf("HOLD io-error count=%d error=%v\n", n, err)
			} else if !bytes.Equal(buffer, bytes.Repeat([]byte{0x51}, 4096)) {
				fmt.Println("HOLD data-mismatch")
			} else {
				fmt.Println("HOLD io-ok")
			}
		}
	}
}
