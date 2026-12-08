package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"sync"
	"syscall"
	"time"
	"unsafe"
)

type workloadState struct {
	sync.Mutex
	Acknowledged         int
	Verified             int
	Bad                  int
	EIO                  int
	FailChecks           int
	MaxLatencyMS         float64
	LastCompletionNS     int64
	LastPauseStartedNS   int64
	LastPauseCompletedNS int64
	LastPauseMS          float64
	InFlight             bool
	ExpectEIO            bool
	ErrorPhase           bool
	PendingRead          bool
	PendingReadEIO       bool
	Failure              string
}

func alignedBlock() []byte {
	storage := make([]byte, 8192)
	offset := int((4096 - uintptr(unsafe.Pointer(&storage[0]))%4096) % 4096)
	return storage[offset : offset+4096]
}

func recoveryPattern(block, generation uint64) []byte {
	data := make([]byte, 4096)
	binary.LittleEndian.PutUint64(data, block)
	binary.LittleEndian.PutUint64(data[8:], generation)
	hash := sha256.Sum256(data[:16])
	for i := 16; i < 4064; i++ {
		data[i] = hash[(i-16)%len(hash)]
	}
	hash = sha256.Sum256(data[:4064])
	copy(data[4064:], hash[:])
	return data
}

func (s *workloadState) failure(text string) {
	s.Lock()
	defer s.Unlock()
	s.Bad++
	s.Failure = text
	log.Print(text)
}

func (s *workloadState) io(operation func() (int, error)) (int, error) {
	s.Lock()
	s.InFlight = true
	s.Unlock()
	start := time.Now()
	n, err := operation()
	s.Lock()
	s.InFlight = false
	s.LastCompletionNS = time.Now().UnixNano()
	latency := float64(time.Since(start)) / float64(time.Millisecond)
	s.MaxLatencyMS = max(s.MaxLatencyMS, latency)
	if latency >= 100 {
		s.LastPauseStartedNS = start.UnixNano()
		s.LastPauseCompletedNS = s.LastCompletionNS
		s.LastPauseMS = latency
	}
	s.Unlock()
	return n, err
}

func workloadCommand(command string) {
	client := &http.Client{Timeout: 120 * time.Second}
	response, err := client.Post("http://127.0.0.1:18080/"+command, "application/json", nil)
	if err != nil {
		log.Fatal(err)
	}
	defer response.Body.Close()
	if _, err := io.Copy(os.Stdout, response.Body); err != nil {
		log.Fatal(err)
	}
	if response.StatusCode != http.StatusOK {
		os.Exit(1)
	}
}

func recoveryWorkload(fd int, size uint64) {
	state := &workloadState{}
	verify := make(chan chan error)
	acknowledged := map[uint64]uint64{}
	serve := http.NewServeMux()
	serve.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/status":
		case "/verify":
			reply := make(chan error, 1)
			select {
			case verify <- reply:
			case <-r.Context().Done():
				return
			}
			select {
			case err := <-reply:
				if err != nil {
					http.Error(w, err.Error(), 500)
					return
				}
			case <-r.Context().Done():
				return
			}
		case "/expect-eio":
			state.Lock()
			state.ExpectEIO = true
			state.Unlock()
		case "/pending-read":
			state.Lock()
			if state.PendingRead {
				state.Unlock()
				http.Error(w, "already pending", 409)
				return
			}
			state.PendingRead = true
			state.Unlock()
			go func() {
				n, err := syscall.Pread(fd, alignedBlock(), 0)
				state.Lock()
				defer state.Unlock()
				if n == -1 && errors.Is(err, syscall.EIO) {
					state.PendingReadEIO = true
				} else {
					state.Bad++
					state.Failure = fmt.Sprintf("pending read: count=%d error=%v", n, err)
				}
			}()
		default:
			http.NotFound(w, r)
			return
		}
		state.Lock()
		defer state.Unlock()
		_ = json.NewEncoder(w).Encode(state)
	})
	go func() { log.Fatal(http.ListenAndServe("127.0.0.1:18080", serve)) }()
	buffer := alignedBlock()
	check := func(block, generation uint64) error {
		n, err := state.io(func() (int, error) { return syscall.Pread(fd, buffer, int64(block*4096)) })
		if err != nil {
			return fmt.Errorf("read block=%d: %w", block, err)
		}
		if n != 4096 {
			return fmt.Errorf("successful short read block=%d count=%d", block, n)
		}
		if !bytes.Equal(buffer, recoveryPattern(block, generation)) {
			return fmt.Errorf("TORN OR MISMATCHED block=%d generation=%d actual_sha256=%x", block, generation, sha256.Sum256(buffer))
		}
		state.Lock()
		state.Verified++
		state.Unlock()
		return nil
	}
	var block uint64
	for {
		select {
		case reply := <-verify:
			var err error
			for number, generation := range acknowledged {
				if err = check(number, generation); err != nil {
					state.failure(err.Error())
					break
				}
			}
			reply <- err
		default:
		}
		state.Lock()
		errorPhase, bad := state.ErrorPhase, state.Bad
		state.Unlock()
		if bad != 0 {
			time.Sleep(20 * time.Millisecond)
			continue
		}
		if errorPhase {
			for _, operation := range []func() (int, error){
				func() (int, error) { return syscall.Pread(fd, buffer, 0) },
				func() (int, error) { return syscall.Pwrite(fd, buffer, 0) },
			} {
				n, err := state.io(operation)
				if n != -1 || !errors.Is(err, syscall.EIO) {
					state.failure(fmt.Sprintf("later I/O not EIO: count=%d error=%v", n, err))
				} else {
					state.Lock()
					state.EIO++
					state.FailChecks++
					state.Unlock()
				}
			}
		} else {
			if (block+1)*4096 > size {
				state.failure("workload exhausted disposable device")
				continue
			}
			copy(buffer, recoveryPattern(block, block+1))
			n, err := state.io(func() (int, error) { return syscall.Pwrite(fd, buffer, int64(block*4096)) })
			if err != nil || n != 4096 {
				state.Lock()
				if state.ExpectEIO && n == -1 && errors.Is(err, syscall.EIO) {
					state.ErrorPhase = true
					state.EIO++
				} else {
					state.Bad++
					state.Failure = fmt.Sprintf("write count=%d error=%v", n, err)
				}
				state.Unlock()
				continue
			}
			acknowledged[block] = block + 1
			state.Lock()
			state.Acknowledged++
			state.Unlock()
			if err := check(block, block+1); err != nil {
				state.Lock()
				expected := state.ExpectEIO && errors.Is(err, syscall.EIO)
				if expected {
					state.ErrorPhase = true
					state.EIO++
				}
				state.Unlock()
				if !expected {
					state.failure(err.Error())
				}
			}
			block++
		}
		time.Sleep(20 * time.Millisecond)
	}
}
