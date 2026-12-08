package driver

import (
	"context"
	"fmt"
	"os"
	"strconv"
	"syscall"

	"github.com/container-storage-interface/spec/lib/go/csi"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/wrapperspb"
)

func parameters(name string, values map[string]string) (uint64, uint64, error) {
	_, seed := Identity(name)
	block := uint64(4096)
	for key, value := range values {
		number, err := strconv.ParseUint(value, 10, 64)
		if err != nil {
			return 0, 0, status.Error(codes.InvalidArgument, "parameters must be unsigned decimal integers")
		}
		switch key {
		case "seed":
			seed = number
		case "blockSize":
			block = number
		default:
			return 0, 0, status.Error(codes.InvalidArgument, "unsupported parameter: "+key)
		}
	}
	if block < 512 || block > 4096 || block&(block-1) != 0 {
		return 0, 0, status.Error(codes.InvalidArgument, "blockSize must be a power of two from 512 to 4096")
	}
	return seed, block, nil
}

func capacity(r *csi.CapacityRange, block uint64) (int64, error) {
	required, limit := r.GetRequiredBytes(), r.GetLimitBytes()
	if required < 0 || limit < 0 || (limit != 0 && limit < required) {
		return 0, status.Error(codes.InvalidArgument, "invalid capacity range")
	}
	size := required
	if size == 0 {
		size = 1 << 30
		if limit != 0 && limit < size {
			size = limit / int64(block) * int64(block)
		}
	}
	if size <= 0 || size > maxCapacity {
		return 0, status.Error(codes.OutOfRange, "capacity exceeds supported logical range")
	}
	size = (size + int64(block) - 1) / int64(block) * int64(block)
	if size > maxCapacity || (limit != 0 && size > limit) {
		return 0, status.Error(codes.OutOfRange, "capacity cannot fit block alignment within range")
	}
	return size, nil
}

func (d *Driver) CreateVolume(ctx context.Context, r *csi.CreateVolumeRequest) (*csi.CreateVolumeResponse, error) {
	if err := required(r.GetName(), "name"); err != nil {
		return nil, err
	}
	if !validCapabilities(r.GetVolumeCapabilities()) {
		return nil, status.Error(codes.InvalidArgument, "only supported single-node block capabilities are allowed")
	}
	if r.GetVolumeContentSource() != nil {
		return nil, status.Error(codes.InvalidArgument, "volume sources are unsupported")
	}
	seed, block, err := parameters(r.Name, r.Parameters)
	if err != nil {
		return nil, err
	}
	size, err := capacity(r.CapacityRange, block)
	if err != nil {
		return nil, err
	}
	if topology := r.GetAccessibilityRequirements(); len(topology.GetRequisite()) != 0 {
		found := false
		for _, candidate := range topology.Requisite {
			found = found || d.accessible(candidate)
		}
		if !found {
			return nil, status.Error(codes.ResourceExhausted, "volume cannot be provisioned on this node")
		}
	}
	id, _ := Identity(r.Name)
	unlock, err := d.lock("volume:" + id)
	if err != nil {
		return nil, err
	}
	defer unlock()
	if err := d.Prepare(); err != nil {
		return nil, err
	}
	present, err := exists(d.volume(id))
	if err != nil {
		return nil, status.Error(codes.Internal, err.Error())
	}
	if !present {
		if err := d.Check(); err != nil {
			return nil, err
		}
		_, createErr := d.backend.Run(ctx, "create", d.volume(id), strconv.FormatInt(size, 10),
			"--directory", "--seed", strconv.FormatUint(seed, 10), "--block-size", strconv.FormatUint(block, 10), "--id", id)
		if createErr != nil {
			present, err = exists(d.volume(id))
			if err != nil || !present {
				return nil, status.Error(codes.Internal, "genblock create failed: "+createErr.Error())
			}
		}
	}
	definition, err := d.inspect(ctx, id)
	if err != nil {
		return nil, err
	}
	if definition.Format != 2 || definition.ID != id || definition.Generator != "splitmix64-v1" ||
		definition.Seed != seed || definition.BlockSize != block ||
		definition.Size < r.CapacityRange.GetRequiredBytes() ||
		(r.CapacityRange.GetLimitBytes() != 0 && definition.Size > r.CapacityRange.GetLimitBytes()) {
		return nil, status.Error(codes.AlreadyExists, "existing volume definition conflicts with request")
	}
	return &csi.CreateVolumeResponse{Volume: &csi.Volume{VolumeId: id, CapacityBytes: definition.Size,
		VolumeContext: map[string]string{"node": d.config.NodeID}, AccessibleTopology: []*csi.Topology{d.topology()}}}, nil
}

func (d *Driver) DeleteVolume(ctx context.Context, r *csi.DeleteVolumeRequest) (*csi.DeleteVolumeResponse, error) {
	if err := required(r.VolumeId, "volume ID"); err != nil {
		return nil, err
	}
	if !uuidPattern.MatchString(r.VolumeId) {
		return &csi.DeleteVolumeResponse{}, nil
	}
	unlock, err := d.lock("volume:" + r.VolumeId)
	if err != nil {
		return nil, err
	}
	defer unlock()
	if err := d.Check(); err != nil {
		return nil, err
	}
	if state, err := d.loadState(r.VolumeId); err != nil {
		return nil, err
	} else if state != nil {
		return nil, status.Error(codes.FailedPrecondition, "volume is staged")
	}
	present, err := exists(d.volume(r.VolumeId))
	if err != nil {
		return nil, status.Error(codes.Internal, err.Error())
	}
	if !present {
		return &csi.DeleteVolumeResponse{}, nil
	}
	if _, err := d.backend.Run(ctx, "delete", d.volume(r.VolumeId)); err != nil {
		return nil, status.Error(codes.FailedPrecondition, "genblock delete refused: "+err.Error())
	}
	return &csi.DeleteVolumeResponse{}, nil
}

func (d *Driver) ValidateVolumeCapabilities(ctx context.Context, r *csi.ValidateVolumeCapabilitiesRequest) (*csi.ValidateVolumeCapabilitiesResponse, error) {
	if err := required(r.VolumeId, "volume ID"); err != nil {
		return nil, err
	}
	if len(r.VolumeCapabilities) == 0 {
		return nil, status.Error(codes.InvalidArgument, "volume capabilities required")
	}
	if !uuidPattern.MatchString(r.VolumeId) {
		return nil, status.Error(codes.NotFound, "volume not found")
	}
	if ok, err := exists(d.volume(r.VolumeId)); err != nil || !ok {
		return nil, status.Error(codes.NotFound, "volume not found")
	}
	if _, err := d.inspect(ctx, r.VolumeId); err != nil {
		return nil, err
	}
	if !validCapabilities(r.VolumeCapabilities) {
		return &csi.ValidateVolumeCapabilitiesResponse{Message: "only single-node block volumes supported"}, nil
	}
	return &csi.ValidateVolumeCapabilitiesResponse{Confirmed: &csi.ValidateVolumeCapabilitiesResponse_Confirmed{
		VolumeCapabilities: r.VolumeCapabilities, VolumeContext: r.VolumeContext, Parameters: r.Parameters}}, nil
}

func (d *Driver) ControllerGetCapabilities(context.Context, *csi.ControllerGetCapabilitiesRequest) (*csi.ControllerGetCapabilitiesResponse, error) {
	result := &csi.ControllerGetCapabilitiesResponse{}
	for _, capability := range []csi.ControllerServiceCapability_RPC_Type{
		csi.ControllerServiceCapability_RPC_CREATE_DELETE_VOLUME,
		csi.ControllerServiceCapability_RPC_GET_CAPACITY,
		csi.ControllerServiceCapability_RPC_SINGLE_NODE_MULTI_WRITER,
	} {
		result.Capabilities = append(result.Capabilities, &csi.ControllerServiceCapability{
			Type: &csi.ControllerServiceCapability_Rpc{Rpc: &csi.ControllerServiceCapability_RPC{Type: capability}}})
	}
	return result, nil
}

func (d *Driver) GetCapacity(_ context.Context, r *csi.GetCapacityRequest) (*csi.GetCapacityResponse, error) {
	if err := d.Check(); err != nil {
		return nil, err
	}
	if !d.accessible(r.AccessibleTopology) || (len(r.VolumeCapabilities) > 0 && !validCapabilities(r.VolumeCapabilities)) {
		return &csi.GetCapacityResponse{}, nil
	}
	_, block, err := parameters("", r.Parameters)
	if err != nil {
		return nil, err
	}
	var filesystem syscall.Statfs_t
	if err := syscall.Statfs(d.config.Backing, &filesystem); err != nil {
		return nil, status.Error(codes.Internal, "stat backing filesystem: "+err.Error())
	}
	free := int64(0)
	if filesystem.Bsize > 0 {
		free = maxCapacity
		if filesystem.Bavail <= uint64(maxCapacity)/uint64(filesystem.Bsize) {
			free = int64(filesystem.Bavail) * filesystem.Bsize
		}
	}
	return &csi.GetCapacityResponse{AvailableCapacity: free,
		MaximumVolumeSize: wrapperspb.Int64(maxCapacity), MinimumVolumeSize: wrapperspb.Int64(int64(block))}, nil
}

func (d *Driver) nodeVolume(ctx context.Context, id string) (Definition, error) {
	if !uuidPattern.MatchString(id) {
		return Definition{}, status.Error(codes.NotFound, "volume not found")
	}
	if _, err := os.Lstat(d.volume(id)); err != nil {
		if os.IsNotExist(err) {
			return Definition{}, status.Error(codes.NotFound, "volume not found")
		}
		return Definition{}, status.Error(codes.Internal, fmt.Sprint(err))
	}
	definition, err := d.inspect(ctx, id)
	if err == nil && (definition.Format != 2 || definition.ID != id) {
		return Definition{}, status.Error(codes.FailedPrecondition, "staged volume UUID/format mismatch")
	}
	return definition, err
}
