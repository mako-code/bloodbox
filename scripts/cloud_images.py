#!/usr/bin/env python3
"""Supply image-matched, direct Linux boot files for two pinned cloud disks.

All filesystem inspection is done inside a temporary VM with no network.
The host trusts the pinned archive, disk, kernel and initramfs digests.
"""
import argparse
from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bloodbox import System, Volume


@dataclass(frozen=True)
class Image:
    profile: str
    url: str
    digest: str
    disk: str
    release: str
    kernel: tuple[int, str]
    initramfs: tuple[int, str]
    boot_part: int | None = None

    @property
    def raw(self):
        return ROOT / "build/systems" / (self.profile + ".raw")

    @property
    def files(self):
        return ROOT / "build/kernels" / self.profile


IMAGES = {
    "debian": Image("debian13-cloud",
        "https://cloud.debian.org/images/cloud/trixie/20261217-2695/"
        "debian-13-genericcloud-amd64-20261217-2695.qcow2",
        "95353a3ba8480eb3560ccbb6cff82738d9d0fb066cc30fff9ce8d6978468f8cb"
        "82d5b935b8f150d3f481f33dba62be6b2236e7a79111e33569762269867a2e42",
        "4d07d43bd486c62fe899812e001eebe3940f78e2349df9261984cb81880669db",
        "6.12.122+deb13-cloud-amd64",
        (11769792, "bedb91c1e9d46402fd5fff6831533429c4861b66918eb201eb2bd9c63bba47b4"),
        (18307442, "e14dfeb7e16857e7a567b24445470a4877e6370e589ec5b9c174d6ff0ba948b9")),
    "ubuntu": Image("ubuntu2404-cloud",
        "https://cloud-images.ubuntu.com/noble/20261215/noble-server-cloudimg-amd64.img",
        "8b30889c4dd7210ebb9a875fb57ea0a678064afcbeea2c73fc921352dacf8757",
        "da738e39e4bc8a9635a40514a7fc31b5143eed6eacbcb14914bc6a9d4e209a5c",
        "6.8.0-155-generic",
        (15124872, "83c9ad01c3198d234cdf451e416bb10f969c369b04855be1b5bcf9133b0c13cd"),
        (30736325, "0b16dcd0caa974e76c0cf3db6f8a0e94bcc3a68bd2f1f7672b52e249a706800a"),
        boot_part=16),
}


def verify(path, expected):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"expected regular file {path}")
    with path.open("rb") as f:
        digest = hashlib.file_digest(f, "sha512" if len(expected) == 128 else "sha256")
    if digest.hexdigest() != expected:
        raise ValueError(f"checksum mismatch for {path}")


def source(url, digest, offline):
    cache = ROOT / ".tools/cloud"
    cache.mkdir(parents=True, exist_ok=True)
    path = cache / url.rsplit("/", 1)[-1]
    if path.exists() or offline:
        verify(path, digest)
    else:
        with tempfile.TemporaryDirectory(dir=cache) as tmp:
            download = Path(tmp)/"source"
            subprocess.run(["curl", "--proto", "=https", "--retry", "3", "-fsSL",
                            url, "-o", download], check=True)
            verify(download, digest)
            os.link(download, path)
    return path


def ubuntu_driver(image, offline):
    """Provide the matching signed VM generation ID driver to the test seed.

    The official virtual kernel's minimal package set omits this module.
    The pinned modules-extra digest is from the signed noble-updates index.
    """
    target = image.files/"vmgenid.ko"
    expected = "70152d6d08adb868d790c2c9a3fd409068fd31cb1818ea5669f0457a52cf9ef0"
    if target.exists():
        verify(target, expected)
        return
    package = source(
        "https://snapshot.ubuntu.com/ubuntu/20261216T000000Z/pool/main/l/linux/"
        "linux-modules-extra-6.8.0-155-generic_6.8.0-155.155_amd64.deb",
        "e16dad6c29516913092289d544d9a396ee1b2ff3e869d9e09c89dd17624c73a4", offline)
    member = f"./lib/modules/{image.release}/kernel/drivers/virt/vmgenid.ko.zst"
    with subprocess.Popen(["dpkg-deb", "--fsys-tarfile", package], stdout=subprocess.PIPE) as pkg:
        module = subprocess.check_output(["tar", "-xOf", "-", member], stdin=pkg.stdout)
        if pkg.wait() != 0:
            raise RuntimeError("could not unpack Ubuntu kernel driver")
    with tempfile.NamedTemporaryFile(dir=image.files) as temp:
        subprocess.run(["zstd", "-qd"], input=module, stdout=temp, check=True)
        verify(Path(temp.name), expected)
        os.link(temp.name, target)


def temporary(stack, method, *args):
    disk = method("cloud-" + uuid4().hex, *args)
    stack.callback(disk.delete)
    return disk


def extract(image):
    """Use a separate stock-kernel reader and blank scratch disk for /boot."""
    with ExitStack() as stack:
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=ROOT/"build")))
        reader = temporary(stack, Volume.import_raw, ROOT / "build/systems/ubuntu.ext4")
        cloud = temporary(stack, Volume.import_raw, image.raw)
        scratch = tmp/"scratch"
        with scratch.open("xb") as f:
            f.truncate(320 << 20)
        output = temporary(stack, Volume.import_raw, scratch)
        mount = "mkdir /inspect; mount -o ro,noload /dev/vdb1 /inspect; "
        if image.boot_part:
            mount += f"mount -o ro,noload /dev/vdb{image.boot_part} /inspect/boot; "
        files = [(0, "vmlinuz", image.kernel), (64, "initrd.img", image.initramfs)]
        script = "set -eu; " + mount
        for offset, prefix, (size, _) in files:
            path = f"/inspect/boot/{prefix}-{image.release}"
            script += (f'test "$(stat -Lc %s {path})" = {size}; '
                       f"dd if={path} of=/dev/vdc bs=1M seek={offset} conv=notrunc,fsync status=none; ")
        with System(reader, drives=[cloud, output], memory=768, cpus=2) as vm:
            vm.expect(b"bb# ", timeout_ms=90000)
            result = vm.shell(script, timeout_ms=90000)
            if not result["ok"]:
                raise RuntimeError(f"guest could not extract verified boot files for {image.profile}")
            saved = temporary(stack, lambda name: vm.save_disk(name, index=2))
            saved.export_raw(tmp/"boot")
        with (tmp/"boot").open("rb") as f:
            for offset, prefix, (size, digest) in files:
                f.seek(offset << 20)
                blob = f.read(size)
                if len(blob) != size or hashlib.sha256(blob).hexdigest() != digest:
                    raise RuntimeError(f"{prefix} differs from pinned {image.profile} contents")
                (tmp/prefix).write_bytes(blob)
        subprocess.run([ROOT/"bloodbox", "kernel", "import", image.profile, tmp/"vmlinuz",
                        "--boot-initrd", tmp/"initrd.img"], cwd=ROOT, check=True)


def prepare(image, offline):
    print("Checking", image.profile, flush=True)
    if not image.raw.exists():
        archive = source(image.url, image.digest, offline)
        with ExitStack() as stack:
            disk = temporary(stack, Volume.import_qcow2, archive)
            tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=image.raw.parent)))
            decoded = disk.export_raw(tmp/"disk")
            verify(decoded, image.disk)
            os.link(decoded, image.raw)
    else:
        verify(image.raw, image.disk)
    if not image.files.exists():
        extract(image)
    verify(image.files/"vmlinuz", image.kernel[1])
    verify(image.files/"boot-initrd", image.initramfs[1])
    if image == IMAGES["ubuntu"]:
        ubuntu_driver(image, offline)
    print("Verified", image.profile, image.release, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--images", nargs="+", choices=IMAGES, default=list(IMAGES))
    parser.add_argument("--offline", action="store_true", help="Require a verified local cache")
    args = parser.parse_args()
    os.umask(0o077)
    for distro in args.images:
        prepare(IMAGES[distro], args.offline)


if __name__ == "__main__":
    main()
