package driver

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"syscall"
	"time"

	"golang.org/x/sys/unix"
)

const stopTimeout = 20 * time.Second

func unescape(path string) string {
	return strings.NewReplacer(`\040`, " ", `\011`, "\t", `\012`, "\n", `\134`, `\`).Replace(path)
}

func mountEntry(info, target string) ([]string, error) {
	file, err := os.Open(info)
	if err != nil {
		return nil, err
	}
	defer file.Close()
	scanner := bufio.NewScanner(file)
	scanner.Buffer(make([]byte, 4096), 1024*1024)
	for scanner.Scan() {
		fields := strings.Fields(scanner.Text())
		if len(fields) >= 10 && unescape(fields[4]) == target {
			return fields, nil
		}
	}
	return nil, scanner.Err()
}

func CheckMount(info, target string) error {
	entry, err := mountEntry(info, target)
	if err != nil {
		return err
	}
	if entry == nil {
		return errors.New("exact host mount target absent")
	}
	infoStat, err := os.Stat(target)
	if err != nil {
		return err
	}
	device := uint64(infoStat.Sys().(*syscall.Stat_t).Dev)
	actual := fmt.Sprintf("%d:%d", unix.Major(device), unix.Minor(device))
	if entry[2] != actual {
		return fmt.Errorf("container backing device %s differs from host mount device %s", actual, entry[2])
	}
	return nil
}

type HostMounts struct{}

func (HostMounts) Device(path string) (uint64, error) {
	info, err := os.Stat(path)
	if err != nil {
		return 0, err
	}
	if info.Mode()&os.ModeDevice == 0 || info.Mode()&os.ModeCharDevice != 0 {
		return 0, errors.New("not a block device")
	}
	return uint64(info.Sys().(*syscall.Stat_t).Rdev), nil
}

func (h HostMounts) Mounted(path string) (bool, uint64, bool, error) {
	entry, err := mountEntry("/proc/self/mountinfo", path)
	if err != nil || entry == nil {
		return false, 0, false, err
	}
	device, err := h.Device(path)
	if err != nil {
		return false, 0, false, fmt.Errorf("target mount is not an owned block device: %w", err)
	}
	return true, device, strings.Contains(","+entry[5]+",", ",ro,"), nil
}

func safeParents(path string) error {
	parent := filepath.Dir(path)
	if parent != "/" {
		if err := safeParents(parent); err != nil {
			return err
		}
	}
	if err := os.Mkdir(parent, 0750); err != nil && !errors.Is(err, os.ErrExist) {
		return err
	}
	info, err := os.Lstat(parent)
	if err != nil {
		return err
	}
	if !info.IsDir() || info.Mode()&os.ModeSymlink != 0 {
		return errors.New("target parent is not a real directory")
	}
	return nil
}

func (HostMounts) Publish(device, target string, readonly bool) error {
	if err := safeParents(target); err != nil {
		return err
	}
	file, err := os.OpenFile(target, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err == nil {
		if err := file.Close(); err != nil {
			return err
		}
	} else if errors.Is(err, os.ErrExist) {
		info, err := os.Lstat(target)
		if err != nil {
			return err
		}
		if !info.Mode().IsRegular() || info.Size() != 0 {
			return errors.New("target is not an empty regular file")
		}
	} else {
		return err
	}
	if err := syscall.Mount(device, target, "", syscall.MS_BIND, ""); err != nil {
		return err
	}
	if readonly {
		if err := syscall.Mount("", target, "", syscall.MS_BIND|syscall.MS_REMOUNT|syscall.MS_RDONLY, ""); err != nil {
			_ = syscall.Unmount(target, 0)
			return err
		}
	}
	return nil
}

func (h HostMounts) Unpublish(target string) error {
	mounted, _, _, err := h.Mounted(target)
	if err != nil {
		return err
	}
	if mounted {
		if err := syscall.Unmount(target, 0); err != nil {
			return err
		}
	}
	info, err := os.Lstat(target)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	if !info.Mode().IsRegular() || info.Size() != 0 {
		return errors.New("refusing to remove a nonempty or non-regular target")
	}
	if err := os.Remove(target); err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	return nil
}

type CommandBackend struct{ Binary string }

func (b CommandBackend) Run(ctx context.Context, args ...string) ([]byte, error) {
	command := exec.CommandContext(ctx, b.Binary, args...)
	var stderr strings.Builder
	command.Stderr = &stderr
	output, err := command.Output()
	if err != nil {
		return nil, fmt.Errorf("%s: %w", strings.TrimSpace(stderr.String()), err)
	}
	return output, nil
}

type commandProcess struct {
	command   *exec.Cmd
	done      chan struct{}
	err       error
	device    string
	recreated bool
	start     string
	binary    string
}

func processStart(pid int) (string, error) {
	data, err := os.ReadFile(fmt.Sprintf("/proc/%d/stat", pid))
	if err != nil {
		return "", err
	}
	end := strings.LastIndex(string(data), ")")
	if end < 0 {
		return "", errors.New("invalid process stat")
	}
	fields := strings.Fields(string(data[end+1:]))
	if len(fields) <= 19 {
		return "", errors.New("missing process start time")
	}
	return fields[19], nil
}

func (p *commandProcess) Device() string    { return p.device }
func (p *commandProcess) Recreated() bool   { return p.recreated }
func (p *commandProcess) PID() int          { return p.command.Process.Pid }
func (p *commandProcess) StartTime() string { return p.start }
func (p *commandProcess) Alive() bool {
	select {
	case <-p.done:
		return false
	default:
	}
	start, err := processStart(p.PID())
	return err == nil && start == p.start
}
func (p *commandProcess) Stop(ctx context.Context) error {
	select {
	case <-p.done:
		return nil
	default:
	}
	if !p.Alive() {
		return errors.New("backend PID identity changed; refusing signal")
	}
	stop, cancel := context.WithTimeout(ctx, stopTimeout)
	defer cancel()
	if p.device == "" {
		if err := p.command.Process.Signal(syscall.SIGTERM); err != nil && !errors.Is(err, os.ErrProcessDone) {
			return err
		}
	} else {
		command := exec.CommandContext(stop, p.binary, "stop", strings.TrimPrefix(p.device, "/dev/ublkb"),
			"--expected-pid", strconv.Itoa(p.PID()))
		if output, err := command.CombinedOutput(); err != nil {
			return fmt.Errorf("genblock stop: %s: %w", strings.TrimSpace(string(output)), err)
		}
	}
	select {
	case <-p.done:
		return p.err
	case <-stop.Done():
		return stop.Err()
	}
}

func (p *commandProcess) Detach(ctx context.Context) error {
	if !p.Alive() {
		return nil
	}
	if err := p.command.Process.Signal(syscall.SIGTERM); err != nil && !errors.Is(err, os.ErrProcessDone) {
		return err
	}
	select {
	case <-p.done:
		return p.err
	case <-ctx.Done():
		// SIGKILL also preserves a recoverable device, even if flushing stalled.
		if p.Alive() {
			_ = p.command.Process.Kill()
		}
		return ctx.Err()
	}
}

var devicePattern = regexp.MustCompile(`^/dev/ublkb[0-9]+$`)

func (b CommandBackend) Start(ctx context.Context, volume string) (result Process, startErr error) {
	return b.launch(ctx, volume, false, false)
}

func (b CommandBackend) Recover(ctx context.Context, volume string, failIO bool) (Process, error) {
	return b.launch(ctx, volume, true, failIO)
}

func (b CommandBackend) launch(ctx context.Context, volume string, recovering, failIO bool) (result Process, startErr error) {
	args := []string{"start", volume, "--recoverable", "--detach-on-signal"}
	if recovering {
		args = []string{"recover", "--volume", volume, "--detach-on-signal", "--restart-if-missing"}
		if failIO {
			args = append(args, "--fail-io")
		}
	}
	command := exec.Command(b.Binary, args...)
	var stderr strings.Builder
	command.Stderr = io.MultiWriter(os.Stderr, &stderr)
	// Own both pipe ends: Cmd.Wait must not close a delayed announcement reader.
	stdout, writer, err := os.Pipe()
	if err != nil {
		return nil, err
	}
	command.Stdout = writer
	if err := command.Start(); err != nil {
		stdout.Close()
		writer.Close()
		return nil, err
	}
	writer.Close()
	process := &commandProcess{command: command, done: make(chan struct{}), binary: b.Binary}
	process.start, err = processStart(command.Process.Pid)
	if err != nil {
		_ = command.Process.Kill()
		_ = command.Wait()
		stdout.Close()
		return nil, err
	}
	announced := make(chan string, 1)
	go func() {
		defer stdout.Close()
		reader := bufio.NewReader(stdout)
		line, _ := reader.ReadString('\n')
		announced <- strings.TrimSpace(line)
		_, _ = io.Copy(io.Discard, reader)
	}()
	go func() { process.err = command.Wait(); close(process.done) }()
	ready := false
	announcementSeen := false
	setDevice := func(path string) {
		announcementSeen = true
		if strings.HasPrefix(path, "fresh ") {
			process.recreated = true
			path = strings.TrimPrefix(path, "fresh ")
		}
		if devicePattern.MatchString(path) {
			process.device = path
		}
	}
	defer func() {
		if !ready {
			if !announcementSeen {
				select {
				case path := <-announced:
					setDevice(path)
				case <-process.done:
				case <-time.After(time.Second):
				}
			}
			stop, cancel := context.WithTimeout(context.Background(), stopTimeout)
			defer cancel()
			if err := process.Detach(stop); err != nil && process.Alive() {
				_ = process.command.Process.Kill()
			}
			select {
			case <-process.done:
			case <-time.After(5 * time.Second):
				startErr = errors.Join(startErr, errors.New("startup backend exit unconfirmed; allocation may require manual cleanup"))
				return
			}
			if message := strings.TrimSpace(stderr.String()); message != "" {
				startErr = errors.Join(startErr, errors.New(message))
			}
			if !announcementSeen {
				select {
				case path := <-announced:
					setDevice(path)
				case <-time.After(5 * time.Second):
					stdout.Close()
				}
			}
			// A cancelled recovery must never delete an already-published device.
			if recovering {
				return
			}
			cleanup, cleanupCancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cleanupCancel()
			if _, err := os.Lstat(filepath.Join(volume, ".genblock-runtime")); err == nil {
				record, err := os.ReadFile(filepath.Join(volume, ".genblock-runtime"))
				if err != nil || !strings.Contains("\n"+string(record), fmt.Sprintf("\nserver_pid %d\n", process.PID())) {
					// A refused second start must not clean up the first server's allocation.
					return
				}
				for {
					_, err = b.Run(cleanup, "stop", "--volume", volume)
					if err == nil {
						break
					}
					if cleanup.Err() != nil || !strings.Contains(err.Error(), "not waiting for recovery") {
						startErr = errors.Join(startErr, fmt.Errorf("startup device cleanup failed: %w", err))
						break
					}
					time.Sleep(20 * time.Millisecond)
				}
				return
			}
			if process.device == "" {
				startErr = errors.Join(startErr, errors.New("startup allocation ID unavailable; partial ublk allocation may require manual cleanup"))
				return
			}
			if _, err := b.Run(cleanup, "cleanup", strings.TrimPrefix(process.device, "/dev/ublkb"),
				"--expected-pid", strconv.Itoa(process.PID())); err != nil {
				startErr = errors.Join(startErr, fmt.Errorf("startup device cleanup failed: %w", err))
			}
		}
	}()
	select {
	case path := <-announced:
		setDevice(path)
		if process.device == "" {
			return nil, errors.New("backend did not announce a block device")
		}
	case <-process.done:
		return nil, fmt.Errorf("backend exited during startup: %v", process.err)
	case <-ctx.Done():
		return nil, ctx.Err()
	case <-time.After(20 * time.Second):
		return nil, errors.New("backend startup timed out")
	}
	deadline := time.NewTimer(5 * time.Second)
	defer deadline.Stop()
	ticker := time.NewTicker(20 * time.Millisecond)
	defer ticker.Stop()
	for {
		if _, err := (HostMounts{}).Device(process.device); err == nil {
			ready = true
			return process, nil
		}
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-process.done:
			return nil, errors.New("backend exited before device appeared")
		case <-deadline.C:
			return nil, errors.New("announced device did not appear")
		case <-ticker.C:
		}
	}
}
