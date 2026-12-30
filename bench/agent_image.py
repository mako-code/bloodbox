#!/usr/bin/env python3
"""Package the verified rootfs as OCI and docker-save, without running Docker."""
import gzip
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SUMS = {
    "alpine": "b1382140c8e6c1b83d2aa7a1e2f1ea96d049110e9e75f79ea64af63ec0fa5a53",
    "ubuntu": "e77b6f10c2590cef872b33ee9f635a0e3fd1f57fb074c0e52b5c7f56147a0c86",
}
DEVELOPERS = {"task-python", "task-node", "task-gcc"}


def package(image, layers):
    with layers.open('rb') as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()
    if image in SUMS and digest != SUMS[image]:
        raise RuntimeError(f"source mismatch for {image}")
    directory = ROOT / "build" / "agent-images"
    directory.mkdir(exist_ok=True, mode=0o700)
    # Use one flat, content-addressed image layer with the same payload the
    # SquashFS builder consumes. Pin config metadata and use a sleeping init.
    blobs = directory / image / "blobs/sha256"
    blobs.mkdir(exist_ok=True, parents=True)

    def store(kind, data):
        data = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
        key = hashlib.sha256(data).hexdigest()
        (blobs / key).write_bytes(data)
        return dict(mediaType="application/vnd.oci.image." + kind, size=len(data),
                    digest="sha256:" + key)

    with gzip.open(layers) as f:
        diff = hashlib.file_digest(f, "sha256").hexdigest()
    # Make the layout independently usable. An engine cannot change an input
    # archive by modifying one of the packaged layers.
    subprocess.run(["cp", "--reflink=auto", layers, blobs / digest], check=True)
    env = ["PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"]
    config = store("config.v1+json", dict(
        architecture="amd64", os="linux", config=dict(Env=env, Entrypoint=["/bin/sleep"], Cmd=["3600"]),
        rootfs=dict(type="layers", diff_ids=["sha256:" + diff]),
        history=[dict(created_by="bloodbox agent benchmark")]))
    layer = dict(mediaType="application/vnd.oci.image.layer.v1.tar+gzip",
                 size=layers.stat().st_size, digest="sha256:" + digest)
    manifest = store("manifest.v1+json", dict(schemaVersion=2,
                     mediaType="application/vnd.oci.image.manifest.v1+json",
                     config=config, layers=[layer]))
    manifest["annotations"] = {"org.opencontainers.image.ref.name": "latest"}
    (directory / image / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}\n')
    index = directory / image / "index.json"
    index.write_text(json.dumps(dict(schemaVersion=2, manifests=[manifest])) + "\n")
    tag = f"bb-{image}:{diff[:24]}" if image in DEVELOPERS else image + ":latest"
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        target = Path(tmp) / (image + ".tar")
        subprocess.run(["skopeo", "copy", "--quiet", f"oci:{directory/image}:latest",
                        f"docker-archive:{target}:localhost/{tag}"], check=True)
        if image in DEVELOPERS:
            (directory / (image + ".ref")).write_text(f"localhost/{tag}\n")
        target.replace(directory / target.name)


def developer(image):
    # Export the installed SquashFS itself. The runtimes see the very same
    # toolchain even if a registry changes a tag between trials.
    with tempfile.TemporaryDirectory(dir=ROOT / "build") as tmp:
        layer = Path(tmp) / "layer.tar.gz"
        with layer.open("wb") as stream, subprocess.Popen(
               ["sqfs2tar", "-r", ".", "-s", "-X", ROOT / f"build/{image}.sqfs"],
               stdout=subprocess.PIPE) as archive:
            try:
                subprocess.run(["gzip", "-1", "-n"], stdin=archive.stdout, stdout=stream, check=True)
            finally:
                archive.stdout.close()
            if archive.wait():
                raise RuntimeError("could not export guest filesystem")
        package(image, layer)


if __name__ == "__main__":
    if len(sys.argv) != 2 or os.geteuid() == 0:
        raise SystemExit("run as a regular user with one image name")
    image = sys.argv[1]
    if image in SUMS:
        package(image, ROOT / ".tools" / (image + ".tar.gz"))
    elif image in DEVELOPERS:
        developer(image)
    else:
        raise SystemExit("unknown benchmark image")
