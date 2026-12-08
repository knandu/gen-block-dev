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

	"github.com/container-storage-interface/spec/lib/go/csi"
	"github.com/knandu/gen-block-dev/csi/internal/driver"
	"google.golang.org/grpc"
)

func main() {
	endpoint := flag.String("endpoint", "unix:///csi/csi.sock", "CSI Unix socket")
	backing := flag.String("backing", "/var/lib/genblock-backing", "mounted backing filesystem")
	mountinfo := flag.String("host-mountinfo", "/proc/self/mountinfo", "host mountinfo file")
	node := flag.String("node-id", os.Getenv("NODE_NAME"), "Kubernetes node name")
	binary := flag.String("genblock", "/usr/local/bin/genblock", "genblock executable")
	flag.Parse()
	d, err := driver.New(driver.Config{Backing: *backing, MountInfo: *mountinfo, NodeID: *node},
		driver.CommandBackend{Binary: *binary}, driver.HostMounts{}, nil)
	if err != nil {
		log.Fatal(err)
	}
	if err := d.Prepare(); err != nil {
		log.Fatal(err)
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
	ctx, cancel := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer cancel()
	go func() { <-ctx.Done(); server.Stop() }()
	log.Printf("%s %s serving CSI", driver.Name, driver.Version)
	if err := server.Serve(listener); err != nil && ctx.Err() == nil {
		log.Fatal(err)
	}
}
