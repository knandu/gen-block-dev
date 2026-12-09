package driver

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"golang.org/x/sys/unix"

	"github.com/container-storage-interface/spec/lib/go/csi"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

type fakeBackend struct {
	mu              sync.Mutex
	definitions     map[string]Definition
	createHook      func()
	creates, starts int
}

func (b *fakeBackend) Run(_ context.Context, args ...string) ([]byte, error) {
	if args[0] == "create" && b.createHook != nil {
		b.createHook()
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	switch args[0] {
	case "create":
		size, _ := strconv.ParseInt(args[2], 10, 64)
		seed, _ := strconv.ParseUint(args[5], 10, 64)
		block, _ := strconv.ParseUint(args[7], 10, 64)
		attached := false
		b.definitions[args[1]] = Definition{Format: 2, ID: args[9], Seed: seed, BlockSize: block,
			BlockCount: uint64(size) / block, Size: size, Generator: "splitmix64-v1", Attached: &attached}
		b.creates++
		return nil, os.Mkdir(args[1], 0700)
	case "inspect":
		definition, ok := b.definitions[args[1]]
		if !ok {
			return nil, os.ErrNotExist
		}
		return json.Marshal(definition)
	case "delete":
		delete(b.definitions, args[1])
		return nil, os.Remove(args[1])
	}
	return nil, errors.New("unexpected fake genblock command")
}
func (b *fakeBackend) Start(context.Context, string) (Process, error) {
	b.starts++
	return &fakeProcess{}, nil
}
func (b *fakeBackend) Recover(context.Context, string, bool) (Process, error) {
	return &fakeProcess{}, nil
}

type fakeProcess struct {
	dead     atomic.Bool
	stops    atomic.Int32
	detaches atomic.Int32
}

func (*fakeProcess) Device() string               { return "/dev/fake" }
func (*fakeProcess) Recreated() bool              { return false }
func (*fakeProcess) PID() int                     { return 123 }
func (*fakeProcess) StartTime() string            { return "456" }
func (p *fakeProcess) Alive() bool                { return !p.dead.Load() }
func (p *fakeProcess) Stop(context.Context) error { p.stops.Add(1); p.dead.Store(true); return nil }
func (p *fakeProcess) Detach(context.Context) error {
	p.detaches.Add(1)
	p.dead.Store(true)
	return nil
}

type fakeMount struct {
	device   uint64
	readonly bool
}
type fakeMounts struct{ targets map[string]fakeMount }

func (*fakeMounts) Device(string) (uint64, error) { return 42, nil }
func (m *fakeMounts) Mounted(path string) (bool, uint64, bool, error) {
	v, ok := m.targets[path]
	return ok, v.device, v.readonly, nil
}
func (m *fakeMounts) Publish(_ string, path string, readonly bool) error {
	m.targets[path] = fakeMount{42, readonly}
	return nil
}
func (m *fakeMounts) Unpublish(path string) error { delete(m.targets, path); return nil }

func fixture(t *testing.T) (*Driver, *fakeBackend, *fakeMounts) {
	t.Helper()
	backend := &fakeBackend{definitions: map[string]Definition{}}
	mounts := &fakeMounts{targets: map[string]fakeMount{}}
	driver, err := New(Config{Backing: t.TempDir(), NodeID: "test-node"}, backend, mounts, func() error { return nil })
	if err != nil {
		t.Fatal(err)
	}
	return driver, backend, mounts
}

func blockCapability(mode csi.VolumeCapability_AccessMode_Mode) *csi.VolumeCapability {
	return &csi.VolumeCapability{AccessType: &csi.VolumeCapability_Block{Block: &csi.VolumeCapability_BlockVolume{}},
		AccessMode: &csi.VolumeCapability_AccessMode{Mode: mode}}
}
func createRequest(name string) *csi.CreateVolumeRequest {
	return &csi.CreateVolumeRequest{Name: name, CapacityRange: &csi.CapacityRange{RequiredBytes: 1048576},
		VolumeCapabilities: []*csi.VolumeCapability{blockCapability(csi.VolumeCapability_AccessMode_SINGLE_NODE_WRITER)}}
}
func code(t *testing.T, err error, want codes.Code) {
	t.Helper()
	if status.Code(err) != want {
		t.Fatalf("code=%v want=%v err=%v", status.Code(err), want, err)
	}
}

func TestCreateIdempotencyAndConflicts(t *testing.T) {
	d, b, _ := fixture(t)
	ctx := context.Background()
	r := createRequest("claim-a")
	r.Parameters = map[string]string{"seed": "18446744073709551615", "blockSize": "1024"}
	first, err := d.CreateVolume(ctx, r)
	if err != nil {
		t.Fatal(err)
	}
	second, err := d.CreateVolume(ctx, r)
	if err != nil {
		t.Fatal(err)
	}
	if first.Volume.VolumeId != second.Volume.VolumeId || b.creates != 1 {
		t.Fatal("retried create did not reuse definition")
	}
	definition := b.definitions[d.volume(first.Volume.VolumeId)]
	if definition.Seed != ^uint64(0) || definition.BlockSize != 1024 {
		t.Fatal("explicit parameters lost precision")
	}
	r.CapacityRange.RequiredBytes = 4096
	if _, err := d.CreateVolume(ctx, r); err != nil {
		t.Fatal("compatible smaller minimum must succeed", err)
	}
	r.CapacityRange.RequiredBytes = 2097152
	_, err = d.CreateVolume(ctx, r)
	code(t, err, codes.AlreadyExists)
	r.CapacityRange.RequiredBytes = 1048576
	r.Parameters["seed"] = "1"
	_, err = d.CreateVolume(ctx, r)
	code(t, err, codes.AlreadyExists)
	r.Parameters = map[string]string{"blockSize": "513"}
	_, err = d.CreateVolume(ctx, r)
	code(t, err, codes.InvalidArgument)
	r = createRequest("claim-default")
	a, err := d.CreateVolume(ctx, r)
	if err != nil {
		t.Fatal(err)
	}
	id, seed := Identity("claim-default")
	if a.Volume.VolumeId != id || b.definitions[d.volume(id)].Seed != seed || id[14] != '5' {
		t.Fatal("default identity/seed mismatch")
	}
	_, err = d.DeleteVolume(ctx, &csi.DeleteVolumeRequest{VolumeId: id})
	if err != nil {
		t.Fatal(err)
	}
	_, err = d.DeleteVolume(ctx, &csi.DeleteVolumeRequest{VolumeId: id})
	if err != nil {
		t.Fatal(err)
	}
	r = createRequest("align")
	r.CapacityRange = &csi.CapacityRange{RequiredBytes: 4097, LimitBytes: 8192}
	a, err = d.CreateVolume(ctx, r)
	if err != nil || a.Volume.CapacityBytes != 8192 {
		t.Fatal("size must round up", a, err)
	}
}

func TestConcurrentVolumeOperationAborted(t *testing.T) {
	d, b, _ := fixture(t)
	entered, release, done := make(chan struct{}), make(chan struct{}), make(chan error, 1)
	b.createHook = func() { close(entered); <-release }
	r := createRequest("concurrent")
	go func() { _, err := d.CreateVolume(context.Background(), r); done <- err }()
	<-entered
	_, err := d.CreateVolume(context.Background(), r)
	code(t, err, codes.Aborted)
	id, _ := Identity(r.Name)
	_, err = d.DeleteVolume(context.Background(), &csi.DeleteVolumeRequest{VolumeId: id})
	code(t, err, codes.Aborted)
	close(release)
	if err := <-done; err != nil {
		t.Fatal(err)
	}
}

func TestMountGuardFailsBeforeFiles(t *testing.T) {
	d, b, _ := fixture(t)
	d.guard = func() error { return errors.New("not mounted") }
	ctx := context.Background()
	_, err := d.Probe(ctx, &csi.ProbeRequest{})
	code(t, err, codes.FailedPrecondition)
	_, err = d.CreateVolume(ctx, createRequest("guard"))
	code(t, err, codes.FailedPrecondition)
	id, _ := Identity("guard")
	capability := blockCapability(csi.VolumeCapability_AccessMode_SINGLE_NODE_WRITER)
	_, err = d.NodeStageVolume(ctx, &csi.NodeStageVolumeRequest{VolumeId: id, StagingTargetPath: "/stage", VolumeCapability: capability})
	code(t, err, codes.FailedPrecondition)
	_, err = d.NodePublishVolume(ctx, &csi.NodePublishVolumeRequest{VolumeId: id, StagingTargetPath: "/stage", TargetPath: "/target", VolumeCapability: capability})
	code(t, err, codes.FailedPrecondition)
	entries, err := os.ReadDir(d.config.Backing)
	if err != nil || len(entries) != 0 || b.creates != 0 {
		t.Fatal("guard must prevent filesystem writes", entries, err)
	}
}

func TestHostMountInfoNotContainerBind(t *testing.T) {
	root := t.TempDir()
	host, self := filepath.Join(root, "host"), filepath.Join(root, "self")
	line := "24 1 8:1 / / rw - ext4 /dev/root rw\n"
	if err := os.WriteFile(host, []byte(line), 0600); err != nil {
		t.Fatal(err)
	}
	target := filepath.Join(root, "backing")
	if err := os.Mkdir(target, 0700); err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(target)
	if err != nil {
		t.Fatal(err)
	}
	device := uint64(info.Sys().(*syscall.Stat_t).Dev)
	mountLine := fmt.Sprintf("25 24 %d:%d / %s rw - xfs /dev/backing rw\n", unix.Major(device), unix.Minor(device), target)
	if err := os.WriteFile(self, []byte(line+mountLine), 0600); err != nil {
		t.Fatal(err)
	}
	if CheckMount(host, target) == nil {
		t.Fatal("ordinary host directory must not pass")
	}
	if err := CheckMount(self, target); err != nil {
		t.Fatal("fixture bind mount should be visible", err)
	}
	if err := os.WriteFile(host, []byte(line+mountLine), 0600); err != nil {
		t.Fatal(err)
	}
	if err := CheckMount(host, target); err != nil {
		t.Fatal(err)
	}
}

func TestStagePublishAndOrderlyTeardown(t *testing.T) {
	d, b, mounts := fixture(t)
	ctx := context.Background()
	capability := blockCapability(csi.VolumeCapability_AccessMode_SINGLE_NODE_SINGLE_WRITER)
	request := createRequest("stage")
	request.VolumeCapabilities = []*csi.VolumeCapability{capability}
	created, err := d.CreateVolume(ctx, request)
	if err != nil {
		t.Fatal(err)
	}
	id := created.Volume.VolumeId
	stage := &csi.NodeStageVolumeRequest{VolumeId: id, StagingTargetPath: "/stage", VolumeCapability: capability}
	for range 2 {
		if _, err := d.NodeStageVolume(ctx, stage); err != nil {
			t.Fatal(err)
		}
	}
	if b.starts != 1 {
		t.Fatal("stage retry launched another backend")
	}
	publish := &csi.NodePublishVolumeRequest{VolumeId: id, StagingTargetPath: "/stage", TargetPath: "/target", VolumeCapability: capability}
	for range 2 {
		if _, err := d.NodePublishVolume(ctx, publish); err != nil {
			t.Fatal(err)
		}
	}
	publish.TargetPath = "/second"
	_, err = d.NodePublishVolume(ctx, publish)
	code(t, err, codes.FailedPrecondition)
	_, err = d.DeleteVolume(ctx, &csi.DeleteVolumeRequest{VolumeId: id})
	code(t, err, codes.FailedPrecondition)
	unstage := &csi.NodeUnstageVolumeRequest{VolumeId: id, StagingTargetPath: "/stage"}
	_, err = d.NodeUnstageVolume(ctx, unstage)
	code(t, err, codes.FailedPrecondition)
	for range 2 {
		if _, err := d.NodeUnpublishVolume(ctx, &csi.NodeUnpublishVolumeRequest{VolumeId: id, TargetPath: "/target"}); err != nil {
			t.Fatal(err)
		}
	}
	if len(mounts.targets) != 0 {
		t.Fatal("publication leaked")
	}
	for range 2 {
		if _, err := d.NodeUnstageVolume(ctx, unstage); err != nil {
			t.Fatal(err)
		}
	}
	if d.process(id) != nil {
		t.Fatal("backend process retained")
	}
	if _, err := d.DeleteVolume(ctx, &csi.DeleteVolumeRequest{VolumeId: id}); err != nil {
		t.Fatal(err)
	}
}

func TestStageReconcilesBeforeBackgroundScan(t *testing.T) {
	d, b, mounts := fixture(t)
	ctx := context.Background()
	created, err := d.CreateVolume(ctx, createRequest("restart"))
	if err != nil {
		t.Fatal(err)
	}

	id := created.Volume.VolumeId
	stage := &csi.NodeStageVolumeRequest{VolumeId: id, StagingTargetPath: "/stage", VolumeCapability: blockCapability(csi.VolumeCapability_AccessMode_SINGLE_NODE_WRITER)}
	if _, err := d.NodeStageVolume(ctx, stage); err != nil {
		t.Fatal(err)
	}
	restarted, err := New(d.config, b, mounts, func() error { return nil })
	if err != nil {
		t.Fatal(err)
	}
	_, err = restarted.NodeStageVolume(ctx, stage)
	code(t, err, codes.OK)
	if b.starts != 1 {
		t.Fatal("recovery bypassed the backend reconciliation path")
	}
}

func TestUnpublishCleansUncommittedTargetButPreservesContents(t *testing.T) {
	target := filepath.Join(t.TempDir(), "target")
	if err := os.WriteFile(target, nil, 0600); err != nil {
		t.Fatal(err)
	}
	mounts := HostMounts{}
	for range 2 {
		if err := mounts.Unpublish(target); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(target, []byte("not ours"), 0600); err != nil {
		t.Fatal(err)
	}
	if mounts.Unpublish(target) == nil {
		t.Fatal("must not remove a nonempty target")
	}
	if data, err := os.ReadFile(target); err != nil || string(data) != "not ours" {
		t.Fatal("foreign target was changed", err)
	}
}

func TestBackingDeviceMismatchGuardsWrites(t *testing.T) {
	d, _, _ := fixture(t)
	mountinfo := filepath.Join(t.TempDir(), "mountinfo")
	info, err := os.Stat(d.config.Backing)
	if err != nil {
		t.Fatal(err)
	}
	device := uint64(info.Sys().(*syscall.Stat_t).Dev)
	line := fmt.Sprintf("25 24 %d:%d / %s rw - xfs /dev/backing rw\n",
		unix.Major(device), unix.Minor(device)+1, d.config.Backing)
	if err := os.WriteFile(mountinfo, []byte(line), 0600); err != nil {
		t.Fatal(err)
	}
	d.guard = func() error { return CheckMount(mountinfo, d.config.Backing) }
	_, err = d.CreateVolume(context.Background(), createRequest("stale-bind"))
	code(t, err, codes.FailedPrecondition)
	if err := d.saveState(&State{}); status.Code(err) != codes.FailedPrecondition {
		t.Fatal(err)
	}
	entries, err := os.ReadDir(d.config.Backing)
	if err != nil || len(entries) != 0 {
		t.Fatal("mismatched mount created files", err)
	}
}

func TestGetCapacityReportsFilesystemAvailability(t *testing.T) {
	d, _, _ := fixture(t)
	response, err := d.GetCapacity(context.Background(), &csi.GetCapacityRequest{})
	if err != nil {
		t.Fatal(err)
	}
	var filesystem syscall.Statfs_t
	if err := syscall.Statfs(d.config.Backing, &filesystem); err != nil {
		t.Fatal(err)
	}
	if response.AvailableCapacity < 0 || response.AvailableCapacity > int64(filesystem.Blocks)*filesystem.Bsize || response.AvailableCapacity == maxCapacity {
		t.Fatal("reported logical rather than filesystem capacity", response)
	}
	d.config.Backing = "/proc"
	response, err = d.GetCapacity(context.Background(), &csi.GetCapacityRequest{})
	if err != nil || response.AvailableCapacity != 0 {
		t.Fatal("zero-available filesystem must report zero", response, err)
	}
	d.guard = func() error { return errors.New("unmounted") }
	_, err = d.GetCapacity(context.Background(), &csi.GetCapacityRequest{})
	code(t, err, codes.FailedPrecondition)
}

func TestStartupFailureCollectsLateDeviceID(t *testing.T) {
	for _, scenario := range []string{"late", "unterminated", "unknown"} {
		t.Run(scenario, func(t *testing.T) {
			root := t.TempDir()
			log := filepath.Join(root, "commands")
			binary := filepath.Join(root, "genblock")
			script := "#!/bin/sh\ncase \"$1\" in\nstart)\ntrap 'exit 0' TERM\nsleep .15\n"
			if scenario == "late" {
				script += "printf '/dev/ublkb999999\\n'\n"
			}
			if scenario == "unterminated" {
				script += "printf '/dev/ublkb999999'\n"
			}
			script += "while :; do sleep .02; done;;\nstop)\nprintf '%s\\n' \"$*\" >> '" + log + "'\nkill -TERM \"$4\";;\ncleanup)\nprintf '%s\\n' \"$*\" >> '" + log + "';;\nesac\n"
			if err := os.WriteFile(binary, []byte(script), 0700); err != nil {
				t.Fatal(err)
			}
			ctx, cancel := context.WithTimeout(context.Background(), 50*time.Millisecond)
			defer cancel()
			_, err := (CommandBackend{Binary: binary}).Start(ctx, root)
			if err == nil {
				t.Fatal("expected cancelled startup")
			}
			data, _ := os.ReadFile(log)
			if scenario == "unknown" {
				if !strings.Contains(err.Error(), "allocation ID unavailable") {
					t.Fatal("unidentified allocation risk must be explicit", err)
				}
				if len(data) != 0 {
					t.Fatal("must not guess an allocation ID", string(data))
				}
			} else if !strings.Contains(string(data), "cleanup 999999 --expected-pid ") {
				t.Fatal("late/unterminated announcement was not cleaned by ID", string(data), err)
			}
		})
	}
}
