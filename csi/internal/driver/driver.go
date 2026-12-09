package driver

import (
	"context"
	"crypto/sha1"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"time"

	"github.com/container-storage-interface/spec/lib/go/csi"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/wrapperspb"
)

const Name = "genblock.csi.kirubanandan.me"
const Version = "0.2.0-dev"
const TopologyKey = Name + "/node"
const maxCapacity int64 = (1<<63 - 1) &^ 4095

var uuidPattern = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)

type Config struct {
	Backing, MountInfo, NodeID string
	RecoveryTimeout            time.Duration
}

type Definition struct {
	Format     int    `json:"format_version"`
	ID         string `json:"volume_id"`
	Seed       uint64 `json:"seed"`
	BlockSize  uint64 `json:"block_size"`
	BlockCount uint64 `json:"block_count"`
	Size       int64  `json:"size_bytes"`
	Generator  string `json:"generator"`
	Attached   *bool  `json:"attached"`
}

type Process interface {
	Device() string
	Recreated() bool
	PID() int
	StartTime() string
	Alive() bool
	Stop(context.Context) error
	Detach(context.Context) error
}

type Backend interface {
	Run(context.Context, ...string) ([]byte, error)
	Start(context.Context, string) (Process, error)
	Recover(context.Context, string, bool) (Process, error)
}

type Mounts interface {
	Device(string) (uint64, error)
	Mounted(string) (bool, uint64, bool, error)
	Publish(string, string, bool) error
	Unpublish(string) error
}

type Driver struct {
	csi.UnimplementedIdentityServer
	csi.UnimplementedControllerServer
	csi.UnimplementedNodeServer
	config      Config
	bootID      string
	backend     Backend
	mounts      Mounts
	guard       func() error
	mu          sync.Mutex
	operations  map[string]bool
	processes   map[string]Process
	stopping    bool
	draining    bool
	cancel      context.CancelFunc
	monitorDone chan struct{}
	recoveries  sync.WaitGroup
	active      sync.WaitGroup
}

func New(config Config, backend Backend, mounts Mounts, guard func() error) (*Driver, error) {
	if !filepath.IsAbs(config.Backing) || config.NodeID == "" {
		return nil, errors.New("absolute backing path and node ID are required")
	}
	config.Backing = filepath.Clean(config.Backing)
	if config.RecoveryTimeout == 0 {
		config.RecoveryTimeout = 60 * time.Second
	}
	if config.RecoveryTimeout < 0 {
		return nil, errors.New("recovery timeout must be positive")
	}
	if guard == nil {
		guard = func() error { return CheckMount(config.MountInfo, config.Backing) }
	}
	boot, err := os.ReadFile("/proc/sys/kernel/random/boot_id")
	if err != nil || !uuidPattern.MatchString(strings.TrimSpace(string(boot))) {
		return nil, errors.New("cannot identify current node boot")
	}
	return &Driver{config: config, bootID: strings.TrimSpace(string(boot)), backend: backend, mounts: mounts, guard: guard,
		operations: map[string]bool{}, processes: map[string]Process{}}, nil
}

func (d *Driver) Check() error {
	if err := d.guard(); err != nil {
		return status.Error(codes.FailedPrecondition, "backing filesystem is not mounted: "+err.Error())
	}
	return nil
}

func (d *Driver) Prepare() error {
	if err := d.Check(); err != nil {
		return err
	}
	for _, path := range []string{d.config.Backing, d.volumeRoot(), d.stateRoot()} {
		if err := d.Check(); err != nil {
			return err
		}
		if err := os.Mkdir(path, 0700); err != nil {
			if !errors.Is(err, os.ErrExist) {
				return err
			}
		} else if err := syncDir(filepath.Dir(path)); err != nil {
			return err
		}
		info, err := os.Lstat(path)
		if err != nil {
			return err
		}
		if !info.IsDir() || info.Mode()&os.ModeSymlink != 0 {
			return fmt.Errorf("unsafe backing directory: %s", path)
		}
	}
	return nil
}

func (d *Driver) volumeRoot() string      { return filepath.Join(d.config.Backing, "volumes") }
func (d *Driver) stateRoot() string       { return filepath.Join(d.config.Backing, ".csi-state") }
func (d *Driver) volume(id string) string { return filepath.Join(d.volumeRoot(), id) }

func (d *Driver) lock(key string) (func(), error) {
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.stopping {
		return nil, status.Error(codes.Unavailable, "plugin is shutting down")
	}
	if d.operations[key] {
		return nil, status.Error(codes.Aborted, "operation in progress")
	}
	d.operations[key] = true
	d.active.Add(1)
	return func() { d.mu.Lock(); delete(d.operations, key); d.mu.Unlock(); d.active.Done() }, nil
}

func (d *Driver) process(id string) Process {
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.processes[id]
}

func (d *Driver) setProcess(id string, process Process) {
	d.mu.Lock()
	defer d.mu.Unlock()
	if process == nil {
		delete(d.processes, id)
	} else {
		d.processes[id] = process
	}
}

func Identity(name string) (string, uint64) {
	text := Name + "/" + name
	namespace := []byte{0x6b, 0xa7, 0xb8, 0x11, 0x9d, 0xad, 0x11, 0xd1, 0x80, 0xb4, 0x00, 0xc0, 0x4f, 0xd4, 0x30, 0xc8}
	sum := sha1.Sum(append(namespace, []byte(text)...))
	sum[6] = (sum[6] & 15) | 80
	sum[8] = (sum[8] & 63) | 128
	id := hex.EncodeToString(sum[:16])
	seed := sha256.Sum256([]byte(text))
	return id[:8] + "-" + id[8:12] + "-" + id[12:16] + "-" + id[16:20] + "-" + id[20:], binary.BigEndian.Uint64(seed[:8])
}

func (d *Driver) inspect(ctx context.Context, id string) (Definition, error) {
	var definition Definition
	data, err := d.backend.Run(ctx, "inspect", d.volume(id))
	if err != nil {
		return definition, status.Error(codes.FailedPrecondition, "cannot inspect volume: "+err.Error())
	}
	if err := json.Unmarshal(data, &definition); err != nil {
		return definition, status.Error(codes.Internal, "invalid genblock inspect JSON")
	}
	return definition, nil
}

func validCapabilities(capabilities []*csi.VolumeCapability) bool {
	if len(capabilities) == 0 {
		return false
	}
	for _, capability := range capabilities {
		if capability.GetBlock() == nil {
			return false
		}
		switch capability.GetAccessMode().GetMode() {
		case csi.VolumeCapability_AccessMode_SINGLE_NODE_WRITER,
			csi.VolumeCapability_AccessMode_SINGLE_NODE_SINGLE_WRITER,
			csi.VolumeCapability_AccessMode_SINGLE_NODE_MULTI_WRITER:
		default:
			return false
		}
	}
	return true
}

func (d *Driver) topology() *csi.Topology {
	return &csi.Topology{Segments: map[string]string{TopologyKey: d.config.NodeID}}
}

func (d *Driver) accessible(topology *csi.Topology) bool {
	return topology == nil || len(topology.Segments) == 0 ||
		(len(topology.Segments) == 1 && topology.Segments[TopologyKey] == d.config.NodeID)
}

func exists(path string) (bool, error) {
	_, err := os.Lstat(path)
	if errors.Is(err, os.ErrNotExist) {
		return false, nil
	}
	return err == nil, err
}

func (d *Driver) GetPluginInfo(context.Context, *csi.GetPluginInfoRequest) (*csi.GetPluginInfoResponse, error) {
	return &csi.GetPluginInfoResponse{Name: Name, VendorVersion: Version}, nil
}

func (d *Driver) GetPluginCapabilities(context.Context, *csi.GetPluginCapabilitiesRequest) (*csi.GetPluginCapabilitiesResponse, error) {
	response := &csi.GetPluginCapabilitiesResponse{}
	for _, capability := range []csi.PluginCapability_Service_Type{
		csi.PluginCapability_Service_CONTROLLER_SERVICE, csi.PluginCapability_Service_VOLUME_ACCESSIBILITY_CONSTRAINTS,
	} {
		response.Capabilities = append(response.Capabilities, &csi.PluginCapability{
			Type: &csi.PluginCapability_Service_{Service: &csi.PluginCapability_Service{Type: capability}}})
	}
	return response, nil
}

func (d *Driver) Probe(context.Context, *csi.ProbeRequest) (*csi.ProbeResponse, error) {
	if err := d.Check(); err != nil {
		return nil, err
	}
	return &csi.ProbeResponse{Ready: wrapperspb.Bool(true)}, nil
}

func required(value, what string) error {
	if strings.TrimSpace(value) == "" {
		return status.Error(codes.InvalidArgument, what+" is required")
	}
	return nil
}
