"""Build daemonless linux/amd64 OCI archives from local, trusted build outputs."""

import argparse
import hashlib
import io
import json
import pathlib
import subprocess
import tarfile
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--driver", type=pathlib.Path, required=True)
    parser.add_argument("--genblock", type=pathlib.Path, required=True)
    parser.add_argument("--blockcheck", type=pathlib.Path, required=True)
    parser.add_argument("--output", type=pathlib.Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    plugin = {"/usr/local/bin/genblock-csi": args.driver,
              "/usr/local/bin/genblock": args.genblock}
    dependencies = subprocess.check_output(["ldd", str(args.genblock)], text=True)
    if "not found" in dependencies:
        raise RuntimeError(dependencies)
    for line in dependencies.splitlines():
        fields = line.strip().split()
        if "=>" in fields:
            path = fields[fields.index("=>") + 1]
        else:
            path = fields[0]
        if path.startswith("/"):
            plugin[path] = pathlib.Path(path)
    build(args.output / "plugin.oci.tar", "genblock-csi:dev", plugin,
          "/usr/local/bin/genblock-csi")
    build(args.output / "blockcheck.oci.tar", "genblock-blockcheck:dev",
          {"/blockcheck": args.blockcheck}, "/blockcheck")


def build(output, name, files, entrypoint):
    with tempfile.TemporaryFile() as layer:
        with tarfile.open(fileobj=layer, mode="w") as archive:
            directories = {"/tmp", "/run", "/dev", "/proc"}
            for destination in files:
                directories.update(str(p) for p in pathlib.PurePosixPath(destination).parents if str(p) != "/")
            for directory in sorted(directories, key=lambda x: (x.count("/"), x)):
                info = tarfile.TarInfo(directory.lstrip("/"))
                info.type = tarfile.DIRTYPE
                info.mode = 0o1777 if directory == "/tmp" else 0o755
                archive.addfile(info)
            for destination, source in sorted(files.items()):
                info = tarfile.TarInfo(destination.lstrip("/"))
                info.mode = 0o755
                info.size = source.stat().st_size
                with source.open("rb") as stream:
                    archive.addfile(info, stream)
        layer.seek(0)
        digest = hashlib.file_digest(layer, "sha256").hexdigest()
        size = layer.tell()
        with tarfile.open(output, "w") as archive:
            def put(path, data):
                info = tarfile.TarInfo(path)
                info.size = len(data)
                info.mode = 0o644
                archive.addfile(info, io.BytesIO(data))

            def blob(data, media):
                value = json.dumps(data, separators=(",", ":"), sort_keys=True).encode()
                checksum = hashlib.sha256(value).hexdigest()
                put("blobs/sha256/" + checksum, value)
                return {"mediaType": media, "digest": "sha256:" + checksum, "size": len(value)}

            layer.seek(0)
            info = tarfile.TarInfo("blobs/sha256/" + digest)
            info.size = size
            info.mode = 0o644
            archive.addfile(info, layer)
            config = blob({
                "architecture": "amd64", "os": "linux",
                "config": {"Entrypoint": [entrypoint], "User": "0:0",
                           "Env": ["PATH=/usr/local/bin",
                                   "LD_LIBRARY_PATH=/opt/genblock-deps/ublksrv-v1.9/lib"]},
                "rootfs": {"type": "layers", "diff_ids": ["sha256:" + digest]},
            }, "application/vnd.oci.image.config.v1+json")
            manifest = blob({"schemaVersion": 2, "config": config, "layers": [{
                "mediaType": "application/vnd.oci.image.layer.v1.tar",
                "digest": "sha256:" + digest, "size": size,
            }]}, "application/vnd.oci.image.manifest.v1+json")
            manifest["annotations"] = {"org.opencontainers.image.ref.name": "docker.io/library/" + name,
                                       "io.containerd.image.name": "docker.io/library/" + name}
            put("index.json", json.dumps({"schemaVersion": 2, "manifests": [manifest]}).encode())
            put("oci-layout", b'{"imageLayoutVersion":"1.0.0"}')
    print(output.name, hashlib.sha256(output.read_bytes()).hexdigest())


if __name__ == "__main__":
    main()
