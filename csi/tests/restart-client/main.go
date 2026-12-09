// Opt-in lab test client; never packaged in the production plugin image.
package main

import (
	"context"
	"encoding/json"
	"flag"
	"log"
	"time"

	"github.com/container-storage-interface/spec/lib/go/csi"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials/insecure"
)

func main() {
	socket := flag.String("endpoint", "unix:///var/lib/kubelet/plugins/genblock.csi.kirubanandan.me/csi.sock", "CSI socket")
	id := flag.String("id", "", "owned test volume UUID")
	path := flag.String("stage", "", "staging path")
	operation := flag.String("operation", "stage", "stage, unstage or condition")
	mode := flag.Int("access-mode", int(csi.VolumeCapability_AccessMode_SINGLE_NODE_MULTI_WRITER), "saved CSI access mode")
	flag.Parse()
	connection, err := grpc.NewClient(*socket, grpc.WithTransportCredentials(insecure.NewCredentials()))
	if err != nil {
		log.Fatal(err)
	}
	defer connection.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	client := csi.NewNodeClient(connection)
	var response any
	if *operation == "condition" {
		response, err = client.NodeGetVolumeHealth(ctx, &csi.NodeGetVolumeHealthRequest{VolumeId: *id, StagingTargetPath: *path})
	} else if *operation == "unstage" {
		response, err = client.NodeUnstageVolume(ctx, &csi.NodeUnstageVolumeRequest{VolumeId: *id, StagingTargetPath: *path})
	} else {
		response, err = client.NodeStageVolume(ctx, &csi.NodeStageVolumeRequest{
			VolumeId: *id, StagingTargetPath: *path,
			VolumeCapability: &csi.VolumeCapability{
				AccessType: &csi.VolumeCapability_Block{Block: &csi.VolumeCapability_BlockVolume{}},
				AccessMode: &csi.VolumeCapability_AccessMode{Mode: csi.VolumeCapability_AccessMode_Mode(*mode)}},
		})
	}
	if err != nil {
		log.Fatal(err)
	}
	if err := json.NewEncoder(log.Writer()).Encode(response); err != nil {
		log.Fatal(err)
	}
}
