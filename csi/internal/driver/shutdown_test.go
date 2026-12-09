package driver

import (
	"context"
	"errors"
	"net"
	"os"
	"path/filepath"
	"sync/atomic"
	"testing"
	"time"

	"github.com/container-storage-interface/spec/lib/go/csi"
	"google.golang.org/grpc/codes"
)

func TestShutdownStateFailsClosed(t *testing.T) {
	for _, test := range []struct {
		preparing bool
		state     string
		shutdown  bool
		ambiguous bool
	}{
		{false, "running", false, false}, {false, "degraded", false, false},
		{true, "running", true, false}, {false, "stopping", true, false},
		{false, "starting", true, true}, {false, "", true, true},
	} {
		shutdown, err := shutdownState(test.preparing, test.state)
		if shutdown != test.shutdown || (err != nil) != test.ambiguous {
			t.Fatalf("%+v: shutdown=%v err=%v", test, shutdown, err)
		}
	}
}

func TestHostShutdownDetectionMissingOrStalledBus(t *testing.T) {
	path := filepath.Join(t.TempDir(), "bus")
	if shutdown, err := HostShuttingDown(context.Background(), path); !shutdown || err == nil {
		t.Fatal("missing host bus permitted detach", shutdown, err)
	}
	listener, err := net.Listen("unix", path)
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	accepted := make(chan net.Conn, 1)
	go func() {
		connection, err := listener.Accept()
		if err == nil {
			accepted <- connection
		}
	}()
	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel()
	started := time.Now()
	shutdown, err := HostShuttingDown(ctx, path)
	if !shutdown || err == nil || time.Since(started) > time.Second {
		t.Fatal("stalled authentication did not fail closed within deadline", shutdown, err)
	}
	select {
	case connection := <-accepted:
		connection.Close()
	case <-time.After(time.Second):
		t.Fatal("host bus connection was not established")
	}
}

func TestNodeShutdownOrderlyStopsInsteadOfDetaching(t *testing.T) {
	d, _, stage := stagedFixture(t)
	process := d.process(stage.VolumeId).(*fakeProcess)
	if err := d.ShutdownNode(context.Background()); err != nil {
		t.Fatal(err)
	}
	if process.stops.Load() != 1 || process.detaches.Load() != 0 {
		t.Fatal("node shutdown left a recoverable device waiting")
	}
}

func TestShutdownDrainAllowsCleanupButNotNewStages(t *testing.T) {
	d, _, stage := stagedFixture(t)
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	publish := &csi.NodePublishVolumeRequest{VolumeId: stage.VolumeId, StagingTargetPath: stage.StagingTargetPath,
		TargetPath: "/target", VolumeCapability: stage.VolumeCapability}
	if _, err := d.NodePublishVolume(ctx, publish); err != nil {
		t.Fatal(err)
	}
	done := make(chan error, 1)
	go func() { done <- d.Drain(ctx) }()
	eventually(t, func() bool { return d.acceptingStages() != nil })
	_, err := d.NodeStageVolume(ctx, stage)
	code(t, err, codes.Unavailable)
	_, err = d.NodePublishVolume(ctx, publish)
	code(t, err, codes.Unavailable)
	if _, err := d.NodeUnpublishVolume(ctx, &csi.NodeUnpublishVolumeRequest{
		VolumeId: stage.VolumeId, TargetPath: publish.TargetPath}); err != nil {
		t.Fatal(err)
	}
	if _, err := d.NodeUnstageVolume(ctx, &csi.NodeUnstageVolumeRequest{
		VolumeId: stage.VolumeId, StagingTargetPath: stage.StagingTargetPath}); err != nil {
		t.Fatal(err)
	}
	if err := <-done; err != nil {
		t.Fatal("drain failed after kubelet cleanup", err)
	}
}

type waitingShutdownBackend struct {
	Backend
	stops atomic.Int32
}

func (b *waitingShutdownBackend) Run(ctx context.Context, args ...string) ([]byte, error) {
	if len(args) == 3 && args[0] == "stop" && args[1] == "--volume" {
		b.stops.Add(1)
		return nil, nil
	}
	return b.Backend.Run(ctx, args...)
}

func TestNodeShutdownAlsoStopsWaitingVolumeWithoutChild(t *testing.T) {
	d, _, stage := stagedFixture(t)
	backend := &waitingShutdownBackend{Backend: d.backend}
	d.backend = backend
	d.setProcess(stage.VolumeId, nil)
	if err := os.WriteFile(filepath.Join(d.volume(stage.VolumeId), ".genblock-runtime"), nil, 0600); err != nil {
		t.Fatal(err)
	}
	if err := d.ShutdownNode(context.Background()); err != nil {
		t.Fatal(err)
	}
	if backend.stops.Load() != 1 {
		t.Fatal("waiting allocation was skipped")
	}
}

func TestShutdownDrainDeadlineKeepsBackendServingUntilStop(t *testing.T) {
	d, _, stage := stagedFixture(t)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Millisecond)
	defer cancel()
	if err := d.Drain(ctx); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatal(err)
	}
	process := d.process(stage.VolumeId).(*fakeProcess)
	if !process.Alive() || process.detaches.Load() != 0 {
		t.Fatal("drain abandoned the backend")
	}
	if err := d.ShutdownNode(context.Background()); err != nil {
		t.Fatal(err)
	}
	if process.stops.Load() != 1 {
		t.Fatal("drain timeout did not end in orderly stop")
	}
}
