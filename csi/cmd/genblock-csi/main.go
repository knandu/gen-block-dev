package main

import (
	"context"
	"flag"
	"log"
	"net"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	"github.com/container-storage-interface/spec/lib/go/csi"
	"github.com/knandu/gen-block-dev/csi/internal/driver"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

func main() {
	endpoint := flag.String("endpoint", "unix:///csi/csi.sock", "CSI Unix socket")
	backing := flag.String("backing", "/var/lib/genblock-backing", "mounted backing filesystem")
	mountinfo := flag.String("host-mountinfo", "/proc/self/mountinfo", "host mountinfo file")
	node := flag.String("node-id", os.Getenv("NODE_NAME"), "Kubernetes node name")
	binary := flag.String("genblock", "/usr/local/bin/genblock", "genblock executable")
	recoveryTimeout := flag.Duration("recovery-timeout", 60*time.Second, "time to recover a backend before serving EIO until unstage")
	hostBus := flag.String("host-system-bus", "/run/dbus/system_bus_socket", "host system D-Bus socket for shutdown detection")
	flag.Parse()
	if *recoveryTimeout <= 0 {
		log.Fatal("recovery-timeout must be positive")
	}
	ctx, cancel := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer cancel()
	d, err := driver.New(driver.Config{Backing: *backing, MountInfo: *mountinfo, NodeID: *node, RecoveryTimeout: *recoveryTimeout},
		driver.CommandBackend{Binary: *binary}, driver.HostMounts{}, nil)
	if err != nil {
		log.Fatal(err)
	}
	for {
		err := d.Prepare()
		if err == nil {
			break
		}
		if status.Code(err) != codes.FailedPrecondition {
			log.Fatal(err)
		}
		log.Printf("waiting for backing mount: %v", err)
		select {
		case <-ctx.Done():
			return
		case <-time.After(time.Second):
		}
	}
	path := strings.TrimPrefix(*endpoint, "unix://")
	if !strings.HasPrefix(*endpoint, "unix://") || !filepath.IsAbs(path) {
		log.Fatal("endpoint must be an absolute unix:// path")
	}
	if err := os.MkdirAll(filepath.Dir(path), 0750); err != nil {
		log.Fatal(err)
	}
	if info, err := os.Lstat(path); err == nil {
		if info.Mode()&os.ModeSocket == 0 {
			log.Fatal("endpoint exists and is not a socket")
		}
		connection, err := net.Dial("unix", path)
		if err == nil {
			connection.Close()
			log.Fatal("endpoint already has a listener")
		}
		if err := os.Remove(path); err != nil {
			log.Fatal(err)
		}
	} else if !os.IsNotExist(err) {
		log.Fatal(err)
	}
	listener, err := net.Listen("unix", path)
	if err != nil {
		log.Fatal(err)
	}
	defer listener.Close()
	if err := os.Chmod(path, 0600); err != nil {
		log.Fatal(err)
	}
	server := grpc.NewServer()
	csi.RegisterIdentityServer(server, d)
	csi.RegisterControllerServer(server, d)
	csi.RegisterNodeServer(server, d)
	if err := d.Start(context.Background()); err != nil {
		log.Fatal(err)
	}
	finished := make(chan struct{})
	go func() {
		defer close(finished)
		<-ctx.Done()
		detect, detectCancel := context.WithTimeout(context.Background(), 2*time.Second)
		nodeShutdown, err := driver.HostShuttingDown(detect, *hostBus)
		detectCancel()
		if err != nil {
			log.Printf("host shutdown detection failed; preferring orderly stop over restart availability: %v", err)
		}
		if nodeShutdown {
			log.Printf("node shutdown: allowing 5s for kubelet unpublish/unstage")
			drain, drainCancel := context.WithTimeout(context.Background(), 5*time.Second)
			if err := d.Drain(drain); err != nil {
				log.Printf("kubelet drain ended: %v; stopping remaining backends", err)
			}
			drainCancel()
		} else {
			log.Printf("plugin restart: detaching recoverable backends")
		}
		server.Stop()
		shutdown, shutdownCancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer shutdownCancel()
		if nodeShutdown {
			err = d.ShutdownNode(shutdown)
		} else {
			err = d.Shutdown(shutdown)
		}
		if err != nil {
			log.Printf("backend shutdown: %v", err)
		}
	}()
	log.Printf("%s %s serving CSI", driver.Name, driver.Version)
	if err := server.Serve(listener); err != nil && ctx.Err() == nil {
		log.Printf("CSI server stopped: %v", err)
		cancel()
	}
	<-finished
}
