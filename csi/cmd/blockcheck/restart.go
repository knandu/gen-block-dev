package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"log"
	"net/http"
	"os"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// The append-only workload flushes data before publishing a flushed checkpoint.
// The checkpoint is its acknowledged-write ledger across an orderly reboot.
func restartWorkload(fd int, size uint64) {
	const magic = "GENBLOCK-REBOOT1"
	buffer := alignedBlock()
	read := func(block uint64) {
		n, err := syscall.Pread(fd, buffer, int64(block*4096))
		if err != nil || n != 4096 {
			log.Fatalf("restart read block=%d count=%d error=%v", block, n, err)
		}
	}
	read(0)
	var count uint64
	var previousTerms uint64
	if string(buffer[:len(magic)]) == magic {
		hash := sha256.Sum256(buffer[:4064])
		if !bytes.Equal(hash[:], buffer[4064:]) {
			log.Fatal("torn restart checkpoint")
		}
		count = binary.LittleEndian.Uint64(buffer[32:])
		previousTerms = binary.LittleEndian.Uint64(buffer[40:])
	}
	if count >= size/4096 {
		log.Fatal("invalid restart checkpoint count")
	}
	for block := uint64(1); block <= count; block++ {
		read(block)
		if !bytes.Equal(buffer, recoveryPattern(block, block)) {
			log.Fatalf("TORN OR MISMATCHED flushed block=%d", block)
		}
	}
	uptime, err := os.ReadFile("/proc/uptime")
	if err != nil {
		log.Fatal(err)
	}
	bootSeconds, err := strconv.ParseFloat(strings.Fields(string(uptime))[0], 64)
	if err != nil {
		log.Fatal(err)
	}
	bootVerified := count
	log.Printf("PASS restart verified=%d boot_to_verified_io_seconds=%.3f previous_ignored_sigterm=%d",
		count, bootSeconds, previousTerms)
	requests := make(chan chan map[string]any)
	serve := http.NewServeMux()
	serve.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/status" && r.URL.Path != "/verify" && r.URL.Path != "/flush" {
			http.NotFound(w, r)
			return
		}
		reply := make(chan map[string]any, 1)
		select {
		case requests <- reply:
		case <-r.Context().Done():
			return
		}
		select {
		case result := <-reply:
			_ = json.NewEncoder(w).Encode(result)
		case <-r.Context().Done():
		}
	})
	go func() { log.Fatal(http.ListenAndServe("127.0.0.1:18080", serve)) }()
	write := func(block uint64) {
		n, err := syscall.Pwrite(fd, buffer, int64(block*4096))
		if err != nil || n != 4096 {
			log.Fatalf("restart write block=%d count=%d error=%v", block, n, err)
		}
	}
	flush := func() {
		if err := syscall.Fsync(fd); err != nil {
			log.Fatal(err)
		}
	}
	for {
		select {
		case reply := <-requests:
			for block := uint64(1); block <= count; block++ {
				read(block)
				if !bytes.Equal(buffer, recoveryPattern(block, block)) {
					log.Fatalf("TORN OR MISMATCHED acknowledged block=%d", block)
				}
			}
			reply <- map[string]any{"Flushed": count, "BootVerified": bootVerified,
				"BootToIOSeconds": bootSeconds, "Bad": 0,
				"PreviousIgnoredSIGTERM": previousTerms, "IgnoredSIGTERM": ignoredTerms.Load()}
		default:
		}
		count++
		if count >= size/4096 {
			log.Fatal(fmt.Sprintf("restart workload exhausted device at block=%d", count))
		}
		copy(buffer, recoveryPattern(count, count))
		write(count)
		flush()
		clear(buffer)
		copy(buffer, magic)
		binary.LittleEndian.PutUint64(buffer[32:], count)
		binary.LittleEndian.PutUint64(buffer[40:], ignoredTerms.Load())
		hash := sha256.Sum256(buffer[:4064])
		copy(buffer[4064:], hash[:])
		write(0)
		flush()
		time.Sleep(20 * time.Millisecond)
	}
}
