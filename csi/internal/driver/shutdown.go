package driver

import (
	"context"
	"errors"
	"fmt"
	"net"
	"time"

	"github.com/godbus/dbus/v5"
)

// HostShuttingDown only permits detach after a positive, healthy host response.
// An unavailable bus during shutdown is not evidence that this is a pod restart.
func HostShuttingDown(ctx context.Context, socket string) (bool, error) {
	raw, err := (&net.Dialer{}).DialContext(ctx, "unix", socket)
	if err != nil {
		return true, err
	}
	bus, err := dbus.NewConn(raw, dbus.WithContext(ctx))
	if err != nil {
		raw.Close()
		return true, err
	}
	defer bus.Close()
	if err := bus.Auth(nil); err != nil {
		return true, err
	}
	if err := bus.Hello(); err != nil {
		return true, err
	}
	property := func(destination string, path dbus.ObjectPath, iface, name string, value any) error {
		var variant dbus.Variant
		if err := bus.Object(destination, path).CallWithContext(ctx,
			"org.freedesktop.DBus.Properties.Get", 0, iface, name).Store(&variant); err != nil {
			return err
		}
		return variant.Store(value)
	}
	var preparing bool
	if err := property("org.freedesktop.login1", "/org/freedesktop/login1",
		"org.freedesktop.login1.Manager", "PreparingForShutdown", &preparing); err != nil {
		return true, err
	}
	if preparing {
		return true, nil
	}
	var state string
	if err := property("org.freedesktop.systemd1", "/org/freedesktop/systemd1",
		"org.freedesktop.systemd1.Manager", "SystemState", &state); err != nil {
		return true, err
	}
	return shutdownState(preparing, state)
}

func shutdownState(preparing bool, state string) (bool, error) {
	if preparing || state == "stopping" {
		return true, nil
	}
	if state != "running" && state != "degraded" {
		return true, fmt.Errorf("ambiguous host system state %q", state)
	}
	return false, nil
}

// Drain keeps the CSI listener and backends available for kubelet cleanup.
// New stages/publications are refused, but unpublish/unstage still work.
func (d *Driver) Drain(ctx context.Context) error {
	d.mu.Lock()
	d.draining = true
	d.mu.Unlock()
	ticker := time.NewTicker(20 * time.Millisecond)
	defer ticker.Stop()
	for {
		d.mu.Lock()
		empty := len(d.processes) == 0 && len(d.operations) == 0
		d.mu.Unlock()
		if empty {
			return nil
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-ticker.C:
		}
	}
}

func (d *Driver) acceptingStages() error {
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.draining || d.stopping {
		return errors.New("node shutdown in progress; new stages and publications are disabled")
	}
	return nil
}
