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
}

func (b *recoveryBackend) Recover(_ context.Context, _ string, failIO bool) (Process, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.calls = append(b.calls, failIO)
	if !failIO && b.normalError != "" {
		return nil, errors.New(b.normalError)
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
