package driver

import (
	"context"
	"errors"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// Start reconciles staged volumes independently; one stalled device must not
// prevent another volume, or the CSI socket, from becoming available.
func (d *Driver) Start(ctx context.Context) error {
	if err := d.Prepare(); err != nil {
		return err
	}
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.cancel != nil || d.stopping {
		return errors.New("driver lifecycle already started or stopped")
	}
	ctx, d.cancel = context.WithCancel(ctx)
	d.monitorDone = make(chan struct{})
	go func() {
		defer close(d.monitorDone)
		ticker := time.NewTicker(250 * time.Millisecond)
		defer ticker.Stop()
		for {
			d.scan(ctx)
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
			}
		}
	}()
	return nil
}

func (d *Driver) scan(ctx context.Context) {
	if ctx.Err() != nil || d.Check() != nil {
		return
	}
	entries, err := os.ReadDir(d.stateRoot())
	if err != nil {
		log.Printf("read recovery state: %v", err)
		return
	}
	for _, entry := range entries {
		id := strings.TrimSuffix(entry.Name(), ".json")
		if !uuidPattern.MatchString(id) || entry.Name() != id+".json" {
			continue
		}
		unlock, err := d.lock("volume:" + id)
		if err != nil {
			continue
		}
		state, err := d.loadState(id)
		if err != nil {
			log.Printf("recovery state %s: %v", id, err)
			unlock()
			continue
		}
		if state == nil {
			unlock()
			continue
		}
		if process := d.process(id); process != nil && process.Alive() {
			unlock()
			continue
		}
		d.recoveries.Add(1)
		go func() {
			defer d.recoveries.Done()
			defer unlock()
			d.recoverVolume(ctx, state)
		}()
	}
}

func permanentRecoveryError(err error) bool {
	for _, text := range []string{"mismatch", "another boot", "corrupt", "invalid recovery",
		"not created with", "open recovery runtime record", "stuck recovery"} {
		if strings.Contains(err.Error(), text) {
			return true
		}
	}
	return false
}

func (d *Driver) recoverVolume(ctx context.Context, state *State) {
	if ctx.Err() != nil {
		return
	}
	if err := d.Check(); err != nil {
		return
	}
	if state.BootID != "" && state.BootID != d.bootID {
		// A terminal error belongs to the old kernel allocation, not to the
		// intact directory. genblock still verifies the runtime before restart.
		state.Error, state.Condition = "", ""
		state.BootID = d.bootID
	}
	if state.Condition == "StuckRecovery" {
		return
	}
	started := time.Now()
	recoverCtx, cancel := context.WithTimeout(ctx, d.config.RecoveryTimeout)
	defer cancel()
	var last error
	if state.Error == "" {
		for recoverCtx.Err() == nil {
			if _, err := d.nodeVolume(recoverCtx, state.ID); err != nil {
				last = err
				break
			}
			if err := d.Check(); err != nil {
				return
			}
			process, err := d.backend.Recover(recoverCtx, d.volume(state.ID), false)
			if err == nil {
				if err = d.adopt(state, process); err == nil {
					log.Printf("recovered volume %s on %s after %s", state.ID, state.Device, time.Since(started))
					return
				}
				last = err
				break
			}
			last = err
			if permanentRecoveryError(err) {
				break
			}
			select {
			case <-recoverCtx.Done():
			case <-time.After(100 * time.Millisecond):
			}
		}
		if ctx.Err() != nil {
			return
		}
		state.Error = fmt.Sprintf("recovery failed: %v", last)
		state.Condition = "RecoveryFailed"
		if last != nil && strings.Contains(last.Error(), "stuck recovery") {
			state.Condition = "StuckRecovery"
		}
		if recoverCtx.Err() != nil {
			state.Error = fmt.Sprintf("recovery time limit %s exceeded: %v", d.config.RecoveryTimeout, last)
		}
		if err := d.saveState(state); err != nil {
			log.Printf("persist recovery failure %s: %v", state.ID, err)
			return
		}
		log.Printf("volume condition abnormal=true volume=%s reason=%s message=%s", state.ID, state.Condition, state.Error)
	}
	if ctx.Err() != nil || state.Condition == "StuckRecovery" || d.Check() != nil {
		return
	}
	// Failed volumes remain failed across restarts. The same strict genblock
	// identity checks apply to this EIO-only replacement; never guess an ID.
	failCtx, failCancel := context.WithTimeout(ctx, 10*time.Second)
	defer failCancel()
	process, err := d.backend.Recover(failCtx, d.volume(state.ID), true)
	if err == nil {
		err = d.adopt(state, process)
	}
	if err != nil {
		log.Printf("volume %s remains in error (%s); cannot attach EIO server: %v", state.ID, state.Error, err)
	} else {
		log.Printf("volume %s serving EIO until unstage: %s", state.ID, state.Error)
	}
}

func (d *Driver) adopt(state *State, process Process) error {
	device, err := d.mounts.Device(process.Device())
	// Reconciliation may allocate a fresh device after a reboot, including
	// when another volume now occupies the old ID. genblock is the authority
	// for runtime/UUID/boot/diskseq identity; a saved dev_t is only a hint.
	for path := range state.Publications {
		if err != nil {
			break
		}
		var mounted bool
		var mountedDevice uint64
		mounted, mountedDevice, _, err = d.mounts.Mounted(path)
		if err == nil && mounted && (process.Recreated() || mountedDevice != device || process.Device() != state.Device || device != state.DeviceID) {
			err = errors.New("cannot replace a device with an existing publication; unpublish first")
		}
		if err == nil && !mounted {
			delete(state.Publications, path)
		}
	}
	if err == nil {
		state.BootID = d.bootID
		state.Device, state.DeviceID = process.Device(), device
		state.PID, state.StartTime = process.PID(), process.StartTime()
		err = d.saveState(state)
	}
	if err != nil {
		detach, cancel := context.WithTimeout(context.Background(), stopTimeout)
		defer cancel()
		_ = process.Detach(detach)
		return err
	}
	d.setProcess(state.ID, process)
	return nil
}

func (d *Driver) Shutdown(ctx context.Context) error {
	return d.shutdown(ctx, false)
}

func (d *Driver) ShutdownNode(ctx context.Context) error {
	return d.shutdown(ctx, true)
}

func (d *Driver) shutdown(ctx context.Context, nodeShutdown bool) error {
	d.mu.Lock()
	d.stopping = true
	cancel, done := d.cancel, d.monitorDone
	d.mu.Unlock()
	if cancel != nil {
		cancel()
		<-done
	}
	d.recoveries.Wait()
	d.active.Wait()
	d.mu.Lock()
	processes := make(map[string]Process, len(d.processes))
	for id, process := range d.processes {
		processes[id] = process
	}
	d.mu.Unlock()
	var result error
	if !nodeShutdown {
		for _, process := range processes {
			result = errors.Join(result, process.Detach(ctx))
		}
		return result
	}
	// Include failed/waiting volumes with no running child. Never enumerate
	// kernel IDs: stop --volume applies the runtime identity checks.
	if err := d.Check(); err != nil {
		return err
	}
	entries, err := os.ReadDir(d.stateRoot())
	if err != nil {
		return err
	}
	for _, entry := range entries {
		id := strings.TrimSuffix(entry.Name(), ".json")
		if uuidPattern.MatchString(id) && entry.Name() == id+".json" {
			if _, found := processes[id]; !found {
				processes[id] = nil
			}
		}
	}
	results := make(chan error, len(processes))
	for id, process := range processes {
		go func() {
			var err error
			if process != nil && process.Alive() {
				err = process.Stop(ctx)
			} else {
				err = d.stopWaiting(ctx, id)
			}
			if err != nil {
				err = fmt.Errorf("shutdown volume %s: %w", id, err)
			} else {
				log.Printf("node shutdown orderly stopped volume %s", id)
			}
			results <- err
		}()
	}
	for range processes {
		result = errors.Join(result, <-results)
	}
	return result
}

func (d *Driver) stopWaiting(ctx context.Context, id string) error {
	if _, err := os.Lstat(filepath.Join(d.volume(id), ".genblock-runtime")); err == nil {
		_, err = d.backend.Run(ctx, "stop", "--volume", d.volume(id))
		return err
	} else if !errors.Is(err, os.ErrNotExist) {
		return err
	}
	definition, err := d.inspect(ctx, id)
	if err != nil {
		return err
	}
	if definition.Attached == nil || *definition.Attached {
		return errors.New("backend ownership unknown; refusing unstage")
	}
	return nil
}
