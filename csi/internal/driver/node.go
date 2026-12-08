package driver

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"

	"github.com/container-storage-interface/spec/lib/go/csi"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

type publication struct {
	Readonly bool `json:"readonly"`
}
type State struct {
	ID           string                               `json:"volume_id"`
	PID          int                                  `json:"pid"`
	StartTime    string                               `json:"process_start_time"`
	Device       string                               `json:"device"`
	DeviceID     uint64                               `json:"device_id"`
	Stage        string                               `json:"staging_target"`
	Mode         csi.VolumeCapability_AccessMode_Mode `json:"access_mode"`
	Publications map[string]publication               `json:"publications"`
	Error        string                               `json:"recovery_error,omitempty"`
	Condition    string                               `json:"recovery_condition,omitempty"`
	BootID       string                               `json:"boot_id,omitempty"`
}

func (d *Driver) statePath(id string) string { return filepath.Join(d.stateRoot(), id+".json") }

func (d *Driver) loadState(id string) (*State, error) {
	data, err := os.ReadFile(d.statePath(id))
	if errors.Is(err, os.ErrNotExist) {
		return nil, nil
	}
	if err != nil {
		return nil, status.Error(codes.Internal, "read stage state: "+err.Error())
	}
	var state State
	if json.Unmarshal(data, &state) != nil || state.ID != id || state.Publications == nil {
		return nil, status.Error(codes.FailedPrecondition, "invalid volume stage state")
	}
	return &state, nil
}

func syncDir(path string) error {
	file, err := os.Open(path)
	if err != nil {
		return err
	}
	defer file.Close()
	return file.Sync()
}

func (d *Driver) saveState(state *State) error {
	if err := d.Check(); err != nil {
		return err
	}
	if state.BootID == "" {
		state.BootID = d.bootID
	}
	data, err := json.Marshal(state)
	if err != nil {
		return err
	}
	file, err := os.CreateTemp(d.stateRoot(), ".state-")
	if err != nil {
		return err
	}
	defer os.Remove(file.Name())
	if _, err = file.Write(data); err == nil {
		err = file.Sync()
	}
	closeErr := file.Close()
	if err != nil {
		return err
	}
	if closeErr != nil {
		return closeErr
	}
	if err := os.Rename(file.Name(), d.statePath(state.ID)); err != nil {
		return err
	}
	return syncDir(d.stateRoot())
}

func validTarget(path string) bool {
	return filepath.IsAbs(path) && filepath.Clean(path) == path && path != "/"
}

func (d *Driver) NodeStageVolume(ctx context.Context, r *csi.NodeStageVolumeRequest) (*csi.NodeStageVolumeResponse, error) {
	if err := d.acceptingStages(); err != nil {
		return nil, status.Error(codes.Unavailable, err.Error())
	}
	if err := required(r.VolumeId, "volume ID"); err != nil {
		return nil, err
	}
	if !validTarget(r.StagingTargetPath) {
		return nil, status.Error(codes.InvalidArgument, "absolute staging path required")
	}
	if !validCapabilities([]*csi.VolumeCapability{r.VolumeCapability}) {
		return nil, status.Error(codes.InvalidArgument, "unsupported volume capability")
	}
	if node := r.VolumeContext["node"]; node != "" && node != d.config.NodeID {
		return nil, status.Error(codes.FailedPrecondition, "volume belongs to another node")
	}
	unlock, err := d.lock("volume:" + r.VolumeId)
	if err != nil {
		return nil, err
	}
	defer unlock()
	if err := d.acceptingStages(); err != nil {
		return nil, status.Error(codes.Unavailable, err.Error())
	}
	if err := d.Prepare(); err != nil {
		return nil, err
	}
	if _, err := d.nodeVolume(ctx, r.VolumeId); err != nil {
		return nil, err
	}
	state, err := d.loadState(r.VolumeId)
	if err != nil {
		return nil, err
	}
	if state != nil {
		if state.Stage != r.StagingTargetPath || state.Mode != r.VolumeCapability.AccessMode.Mode {
			return nil, status.Error(codes.AlreadyExists, "volume already staged with incompatible arguments")
		}
		if process := d.process(r.VolumeId); process == nil || !process.Alive() {
			d.recoverVolume(ctx, state)
			state, err = d.loadState(r.VolumeId)
			if err != nil {
				return nil, err
			}
		}
		if state.Error != "" {
			return nil, status.Error(codes.FailedPrecondition, state.Error)
		}
		if process := d.process(r.VolumeId); process != nil && process.Alive() {
			if device, err := d.mounts.Device(state.Device); err == nil && device == state.DeviceID {
				return &csi.NodeStageVolumeResponse{}, nil
			}
		}
		return nil, status.Error(codes.Unavailable, "staged backend recovery pending")
	}
	if err := d.Check(); err != nil {
		return nil, err
	}
	process, err := d.backend.Start(ctx, d.volume(r.VolumeId))
	if err != nil {
		return nil, status.Error(codes.Internal, "start genblock: "+err.Error())
	}
	committed := false
	defer func() {
		if !committed {
			stop, cancel := context.WithTimeout(context.Background(), stopTimeout)
			defer cancel()
			_ = process.Stop(stop)
		}
	}()
	device, err := d.mounts.Device(process.Device())
	if err != nil {
		return nil, status.Error(codes.Internal, "invalid backend device: "+err.Error())
	}
	state = &State{ID: r.VolumeId, PID: process.PID(), StartTime: process.StartTime(), Device: process.Device(),
		DeviceID: device, Stage: r.StagingTargetPath, Mode: r.VolumeCapability.AccessMode.Mode, Publications: map[string]publication{}}
	if err := d.saveState(state); err != nil {
		return nil, status.Error(codes.Internal, err.Error())
	}
	d.setProcess(r.VolumeId, process)
	committed = true
	return &csi.NodeStageVolumeResponse{}, nil
}

func (d *Driver) NodePublishVolume(ctx context.Context, r *csi.NodePublishVolumeRequest) (*csi.NodePublishVolumeResponse, error) {
	if err := d.acceptingStages(); err != nil {
		return nil, status.Error(codes.Unavailable, err.Error())
	}
	if err := required(r.VolumeId, "volume ID"); err != nil {
		return nil, err
	}
	if !validTarget(r.TargetPath) || !validTarget(r.StagingTargetPath) {
		return nil, status.Error(codes.InvalidArgument, "absolute target and staging paths required")
	}
	if !validCapabilities([]*csi.VolumeCapability{r.VolumeCapability}) {
		return nil, status.Error(codes.InvalidArgument, "unsupported volume capability")
	}
	unlock, err := d.lock("volume:" + r.VolumeId)
	if err != nil {
		return nil, err
	}
	defer unlock()
	targetUnlock, err := d.lock("target:" + r.TargetPath)
	if err != nil {
		return nil, err
	}
	defer targetUnlock()
	if err := d.acceptingStages(); err != nil {
		return nil, status.Error(codes.Unavailable, err.Error())
	}
	if err := d.Check(); err != nil {
		return nil, err
	}
	if _, err := d.nodeVolume(ctx, r.VolumeId); err != nil {
		return nil, err
	}
	state, err := d.loadState(r.VolumeId)
	if err != nil {
		return nil, err
	}
	if state == nil || state.Stage != r.StagingTargetPath {
		return nil, status.Error(codes.FailedPrecondition, "volume is not staged at requested path")
	}
	if state.Error != "" {
		return nil, status.Error(codes.FailedPrecondition, state.Error)
	}
	if state.Mode != r.VolumeCapability.AccessMode.Mode {
		return nil, status.Error(codes.AlreadyExists, "staged capability conflicts")
	}
	if process := d.process(r.VolumeId); process == nil || !process.Alive() {
		return nil, status.Error(codes.Unavailable, "backend recovery pending")
	}
	if device, err := d.mounts.Device(state.Device); err != nil || device != state.DeviceID {
		return nil, status.Error(codes.FailedPrecondition, "staged device is no longer available")
	}
	if old, ok := state.Publications[r.TargetPath]; ok && old.Readonly != r.Readonly {
		return nil, status.Error(codes.AlreadyExists, "publication flags conflict")
	}
	if state.Mode == csi.VolumeCapability_AccessMode_SINGLE_NODE_SINGLE_WRITER {
		for path := range state.Publications {
			if path != r.TargetPath {
				return nil, status.Error(codes.FailedPrecondition, "single-writer volume already published")
			}
		}
	}
	mounted, device, readonly, err := d.mounts.Mounted(r.TargetPath)
	if err != nil {
		return nil, status.Error(codes.Internal, err.Error())
	}
	if mounted && (device != state.DeviceID || readonly != r.Readonly) {
		return nil, status.Error(codes.AlreadyExists, "target is occupied by a different mount")
	}
	state.Publications[r.TargetPath] = publication{Readonly: r.Readonly}
	if err := d.saveState(state); err != nil {
		return nil, status.Error(codes.Internal, err.Error())
	}
	if !mounted {
		if err := d.Check(); err != nil {
			return nil, err
		}
		if err := d.mounts.Publish(state.Device, r.TargetPath, r.Readonly); err != nil {
			return nil, status.Error(codes.Internal, "bind mount: "+err.Error())
		}
	}
	return &csi.NodePublishVolumeResponse{}, nil
}

func (d *Driver) NodeUnpublishVolume(_ context.Context, r *csi.NodeUnpublishVolumeRequest) (*csi.NodeUnpublishVolumeResponse, error) {
	if err := required(r.VolumeId, "volume ID"); err != nil {
		return nil, err
	}
	if !validTarget(r.TargetPath) {
		return nil, status.Error(codes.InvalidArgument, "absolute target path required")
	}
	if !uuidPattern.MatchString(r.VolumeId) {
		return &csi.NodeUnpublishVolumeResponse{}, nil
	}
	unlock, err := d.lock("volume:" + r.VolumeId)
	if err != nil {
		return nil, err
	}
	defer unlock()
	targetUnlock, err := d.lock("target:" + r.TargetPath)
	if err != nil {
		return nil, err
	}
	defer targetUnlock()
	if err := d.Check(); err != nil {
		return nil, err
	}
	state, err := d.loadState(r.VolumeId)
	if err != nil {
		return nil, err
	}
	if state == nil {
		return &csi.NodeUnpublishVolumeResponse{}, nil
	}
	if _, ok := state.Publications[r.TargetPath]; !ok {
		return &csi.NodeUnpublishVolumeResponse{}, nil
	}
	mounted, device, _, err := d.mounts.Mounted(r.TargetPath)
	if err != nil {
		return nil, status.Error(codes.Internal, err.Error())
	}
	if mounted {
		if device != state.DeviceID {
			return nil, status.Error(codes.FailedPrecondition, "refusing to unmount a different device")
		}
	}
	if err := d.mounts.Unpublish(r.TargetPath); err != nil {
		return nil, status.Error(codes.Internal, err.Error())
	}
	delete(state.Publications, r.TargetPath)
	if err := d.saveState(state); err != nil {
		return nil, status.Error(codes.Internal, err.Error())
	}
	return &csi.NodeUnpublishVolumeResponse{}, nil
}

func (d *Driver) NodeUnstageVolume(ctx context.Context, r *csi.NodeUnstageVolumeRequest) (*csi.NodeUnstageVolumeResponse, error) {
	if err := required(r.VolumeId, "volume ID"); err != nil {
		return nil, err
	}
	if !validTarget(r.StagingTargetPath) {
		return nil, status.Error(codes.InvalidArgument, "absolute staging path required")
	}
	if !uuidPattern.MatchString(r.VolumeId) {
		return &csi.NodeUnstageVolumeResponse{}, nil
	}
	unlock, err := d.lock("volume:" + r.VolumeId)
	if err != nil {
		return nil, err
	}
	defer unlock()
	if err := d.Check(); err != nil {
		return nil, err
	}
	state, err := d.loadState(r.VolumeId)
	if err != nil {
		return nil, err
	}
	if state == nil {
		return &csi.NodeUnstageVolumeResponse{}, nil
	}
	if state.Stage != r.StagingTargetPath {
		return nil, status.Error(codes.InvalidArgument, "staging path does not match")
	}
	if len(state.Publications) != 0 {
		return nil, status.Error(codes.FailedPrecondition, "volume remains published")
	}
	if process := d.process(r.VolumeId); process != nil && process.Alive() {
		if err := process.Stop(ctx); err != nil {
			return nil, status.Error(codes.Internal, "orderly stop failed: "+err.Error())
		}
		d.setProcess(r.VolumeId, nil)
	} else {
		if err := d.stopWaiting(ctx, r.VolumeId); err != nil {
			return nil, status.Error(codes.FailedPrecondition, "cannot stop waiting backend: "+err.Error())
		}
		d.setProcess(r.VolumeId, nil)
	}
	if err := os.Remove(d.statePath(r.VolumeId)); err != nil {
		return nil, status.Error(codes.Internal, err.Error())
	}
	if err := syncDir(d.stateRoot()); err != nil {
		return nil, status.Error(codes.Internal, err.Error())
	}
	return &csi.NodeUnstageVolumeResponse{}, nil
}

func (d *Driver) NodeGetInfo(context.Context, *csi.NodeGetInfoRequest) (*csi.NodeGetInfoResponse, error) {
	return &csi.NodeGetInfoResponse{NodeId: d.config.NodeID, AccessibleTopology: d.topology()}, nil
}

func (d *Driver) NodeGetCapabilities(context.Context, *csi.NodeGetCapabilitiesRequest) (*csi.NodeGetCapabilitiesResponse, error) {
	result := &csi.NodeGetCapabilitiesResponse{}
	for _, capability := range []csi.NodeServiceCapability_RPC_Type{
		csi.NodeServiceCapability_RPC_STAGE_UNSTAGE_VOLUME, csi.NodeServiceCapability_RPC_SINGLE_NODE_MULTI_WRITER,
		csi.NodeServiceCapability_RPC_GET_VOLUME_HEALTH} {
		result.Capabilities = append(result.Capabilities, &csi.NodeServiceCapability{Type: &csi.NodeServiceCapability_Rpc{Rpc: &csi.NodeServiceCapability_RPC{Type: capability}}})
	}

	return result, nil
}

func (d *Driver) NodeGetVolumeHealth(ctx context.Context, r *csi.NodeGetVolumeHealthRequest) (*csi.NodeGetVolumeHealthResponse, error) {
	if err := required(r.VolumeId, "volume ID"); err != nil {
		return nil, err
	}
	if !uuidPattern.MatchString(r.VolumeId) ||
		(r.StagingTargetPath != "" && !validTarget(r.StagingTargetPath)) ||
		(r.VolumePublishPath != "" && !validTarget(r.VolumePublishPath)) {
		return nil, status.Error(codes.InvalidArgument, "valid volume ID and absolute volume paths required")
	}
	unlock, err := d.lock("volume:" + r.VolumeId)
	if err != nil {
		return nil, err
	}
	defer unlock()
	if err := d.Check(); err != nil {
		return nil, err
	}
	state, err := d.loadState(r.VolumeId)
	if err != nil {
		return nil, err
	}
	if state == nil {
		return nil, status.Error(codes.NotFound, "volume is not staged")
	}
	if r.StagingTargetPath != "" && r.StagingTargetPath != state.Stage {
		return nil, status.Error(codes.NotFound, "volume is not staged at requested path")
	}
	if _, err := d.nodeVolume(ctx, r.VolumeId); err != nil {
		return nil, err
	}
	health := &csi.VolumeHealth{VolumeId: state.ID}
	if state.Error != "" {
		reason := state.Condition
		if reason == "" {
			reason = "RecoveryFailed"
		}
		health.HealthStatuses = []*csi.VolumeHealth_VolumeHealthEntry{{
			Status: csi.VolumeHealthErrorType_INACCESSIBLE, Reason: reason, Message: state.Error}}
	} else if process := d.process(state.ID); process == nil || !process.Alive() {
		health.HealthStatuses = []*csi.VolumeHealth_VolumeHealthEntry{{
			Status: csi.VolumeHealthErrorType_INACCESSIBLE, Reason: "RecoveryPending", Message: "backend recovery pending"}}
	}
	return &csi.NodeGetVolumeHealthResponse{VolumeHealth: health}, nil
}
