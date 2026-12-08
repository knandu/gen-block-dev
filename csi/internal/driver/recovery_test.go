package driver

import (
	"context"
	"errors"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/container-storage-interface/spec/lib/go/csi"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

type recoveryBackend struct {
	*fakeBackend
	mu          sync.Mutex
	calls       []bool
	normalError string
	replacement Process
}

func (b *recoveryBackend) Recover(_ context.Context, _ string, failIO bool) (Process, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.calls = append(b.calls, failIO)
	if !failIO && b.normalError != "" {
		return nil, errors.New(b.normalError)
	}
	if b.replacement != nil {
		return b.replacement, nil
	}
	return &fakeProcess{}, nil
}

func eventually(t *testing.T, test func() bool) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		if test() {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatal("condition did not become true")
}

func stagedFixture(t *testing.T) (*Driver, *recoveryBackend, *csi.NodeStageVolumeRequest) {
	t.Helper()
	d, b, _ := fixture(t)
	backend := &recoveryBackend{fakeBackend: b}
	d.backend = backend
	created, err := d.CreateVolume(context.Background(), createRequest("recovery"))
	if err != nil {
		t.Fatal(err)
	}
	stage := &csi.NodeStageVolumeRequest{VolumeId: created.Volume.VolumeId, StagingTargetPath: "/stage",
		VolumeCapability: blockCapability(csi.VolumeCapability_AccessMode_SINGLE_NODE_WRITER)}
	if _, err := d.NodeStageVolume(context.Background(), stage); err != nil {
		t.Fatal(err)
	}
	return d, backend, stage
}

func startLifecycle(t *testing.T, d *Driver) {
	t.Helper()
	if err := d.Start(context.Background()); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), time.Second)
		defer cancel()
		if err := d.Shutdown(ctx); err != nil {
			t.Error(err)
		}
	})
}

func TestReconcileAndSupervise(t *testing.T) {
	d, backend, stage := stagedFixture(t)
	original := d.process(stage.VolumeId).(*fakeProcess)
	if err := d.Shutdown(context.Background()); err != nil {
		t.Fatal(err)
	}
	if original.detaches.Load() != 1 || original.stops.Load() != 0 {
		t.Fatal("shutdown stopped instead of detached")
	}
	restarted, err := New(d.config, backend, d.mounts, func() error { return nil })
	if err != nil {
		t.Fatal(err)
	}
	startLifecycle(t, restarted)
	eventually(t, func() bool { return restarted.process(stage.VolumeId) != nil })
	first := restarted.process(stage.VolumeId).(*fakeProcess)
	first.dead.Store(true)
	eventually(t, func() bool { return restarted.process(stage.VolumeId) != first })
	eventually(t, func() bool {
		_, err := restarted.NodeStageVolume(context.Background(), stage)
		return err == nil
	})
	backend.mu.Lock()
	defer backend.mu.Unlock()
	if len(backend.calls) != 2 || backend.calls[0] || backend.calls[1] {
		t.Fatal("expected startup and crash recovery", backend.calls)
	}
}

func TestRecoveryTimeoutStaysFailedAcrossRestartAndUnstages(t *testing.T) {
	d, backend, stage := stagedFixture(t)
	d.config.RecoveryTimeout = 100 * time.Millisecond
	backend.normalError = "injected recovery failure"
	d.process(stage.VolumeId).(*fakeProcess).dead.Store(true)
	startLifecycle(t, d)
	eventually(t, func() bool {
		process := d.process(stage.VolumeId)
		if process == nil || !process.Alive() {
			return false
		}
		_, err := d.NodeStageVolume(context.Background(), stage)
		return status.Code(err) == codes.FailedPrecondition && strings.Contains(err.Error(), "time limit")
	})
	if err := d.Shutdown(context.Background()); err != nil {
		t.Fatal(err)
	}
	backend.mu.Lock()
	before := len(backend.calls)
	backend.mu.Unlock()
	restarted, err := New(d.config, backend, d.mounts, func() error { return nil })
	if err != nil {
		t.Fatal(err)
	}
	startLifecycle(t, restarted)
	eventually(t, func() bool { return restarted.process(stage.VolumeId) != nil })
	backend.mu.Lock()
	calls := append([]bool(nil), backend.calls[before:]...)
	backend.mu.Unlock()
	if len(calls) != 1 || !calls[0] {
		t.Fatal("failed volume resumed normal I/O", calls)
	}
	eventually(t, func() bool {
		_, err := restarted.NodePublishVolume(context.Background(), &csi.NodePublishVolumeRequest{
			VolumeId: stage.VolumeId, StagingTargetPath: "/stage", TargetPath: "/target", VolumeCapability: stage.VolumeCapability})
		return status.Code(err) == codes.FailedPrecondition && strings.Contains(err.Error(), "time limit")
	})
	process := restarted.process(stage.VolumeId).(*fakeProcess)
	eventually(t, func() bool {
		_, err := restarted.NodeUnstageVolume(context.Background(), &csi.NodeUnstageVolumeRequest{
			VolumeId: stage.VolumeId, StagingTargetPath: "/stage"})
		return err == nil
	})
	if process.stops.Load() != 1 {
		t.Fatal("unstage did not orderly stop")
	}
	if _, err := os.Stat(restarted.statePath(stage.VolumeId)); !os.IsNotExist(err) {
		t.Fatal("stage state retained", err)
	}
}

func TestVerificationFailureIsPersisted(t *testing.T) {
	d, backend, stage := stagedFixture(t)
	backend.normalError = "recovery volume UUID mismatch"
	d.process(stage.VolumeId).(*fakeProcess).dead.Store(true)
	startLifecycle(t, d)
	eventually(t, func() bool {
		_, err := d.NodeStageVolume(context.Background(), stage)
		return status.Code(err) == codes.FailedPrecondition && strings.Contains(err.Error(), "UUID mismatch")
	})
}

type relocatedProcess struct{ fakeProcess }

func (*relocatedProcess) Device() string  { return "/dev/replacement" }
func (*relocatedProcess) Recreated() bool { return true }

type reusedPathProcess struct{ fakeProcess }

func (*reusedPathProcess) Recreated() bool { return true }

func TestStageReconcilesStaleStateAndPrunesOldPublications(t *testing.T) {
	d, backend, stage := stagedFixture(t)
	state, err := d.loadState(stage.VolumeId)
	if err != nil {
		t.Fatal(err)
	}
	state.Publications["/old-pod"] = publication{}
	if err := d.saveState(state); err != nil {
		t.Fatal(err)
	}
	d.process(stage.VolumeId).(*fakeProcess).dead.Store(true)
	backend.replacement = &relocatedProcess{}
	if _, err := d.NodeStageVolume(context.Background(), stage); err != nil {
		t.Fatal(err)
	}
	state, err = d.loadState(stage.VolumeId)
	if err != nil || state.Device != "/dev/replacement" || len(state.Publications) != 0 {
		t.Fatal("stale device or publications retained", state, err)
	}
}

func TestReconciliationRefusesReplacingPublishedDevice(t *testing.T) {
	for _, replacement := range []Process{&relocatedProcess{}, &reusedPathProcess{}} {
		t.Run(replacement.Device(), func(t *testing.T) {
			d, _, stage := stagedFixture(t)
			state, _ := d.loadState(stage.VolumeId)
			state.Publications["/mounted"] = publication{}
			d.mounts.(*fakeMounts).targets["/mounted"] = fakeMount{device: state.DeviceID}
			if err := d.adopt(state, replacement); err == nil {
				t.Fatal("replaced a device underneath a published descriptor")
			}
			if replacement.Alive() {
				t.Fatal("refused replacement was not detached")
			}
		})
	}
}

func TestStuckRecoveryConditionAndStageRefusal(t *testing.T) {
	d, backend, stage := stagedFixture(t)
	d.process(stage.VolumeId).(*fakeProcess).dead.Store(true)
	backend.normalError = "stuck recovery: kernel refused START_RECOVERY (EINVAL)"
	_, err := d.NodeStageVolume(context.Background(), stage)
	code(t, err, codes.FailedPrecondition)
	stats, err := d.NodeGetVolumeHealth(context.Background(), &csi.NodeGetVolumeHealthRequest{
		VolumeId: stage.VolumeId, StagingTargetPath: stage.StagingTargetPath})
	if err != nil || len(stats.GetVolumeHealth().GetHealthStatuses()) != 1 ||
		stats.GetVolumeHealth().GetHealthStatuses()[0].GetReason() != "StuckRecovery" {
		t.Fatal("missing abnormal volume condition", stats, err)
	}
	d.recoverVolume(context.Background(), mustState(t, d, stage.VolumeId))
	backend.mu.Lock()
	defer backend.mu.Unlock()
	if len(backend.calls) != 1 {
		t.Fatal("retried a kernel-stuck device or tried an EIO server", backend.calls)
	}
}

func mustState(t *testing.T, d *Driver, id string) *State {
	t.Helper()
	state, err := d.loadState(id)
	if err != nil || state == nil {
		t.Fatal(state, err)
	}
	return state
}

func TestNoReconcileWhileBackingUnmounted(t *testing.T) {
	d, backend, stage := stagedFixture(t)
	d.process(stage.VolumeId).(*fakeProcess).dead.Store(true)
	d.guard = func() error { return errors.New("exact host mount target absent") }
	_, err := d.NodeStageVolume(context.Background(), stage)
	code(t, err, codes.FailedPrecondition)
	d.recoverVolume(context.Background(), mustState(t, d, stage.VolumeId))
	if len(backend.calls) != 0 {
		t.Fatal("started backend on underlying filesystem")
	}
	d.guard = func() error { return nil }
	if _, err := d.NodeStageVolume(context.Background(), stage); err != nil {
		t.Fatal("mount appearing did not allow staging", err)
	}
}

func TestPreviousBootTerminalConditionIsReclassified(t *testing.T) {
	d, _, stage := stagedFixture(t)
	state := mustState(t, d, stage.VolumeId)
	state.BootID = "00000000-0000-0000-0000-000000000001"
	state.Error, state.Condition = "old kernel recovery refused", "StuckRecovery"
	d.process(stage.VolumeId).(*fakeProcess).dead.Store(true)
	d.recoverVolume(context.Background(), state)
	current := mustState(t, d, stage.VolumeId)
	if current.Error != "" || current.Condition != "" || current.BootID != d.bootID {
		t.Fatal("old boot's terminal kernel condition retained", current)
	}
}
