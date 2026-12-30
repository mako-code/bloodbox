#!/usr/bin/env python3
"""Run Ubuntu package installation in a private boot of the staged disk."""
import os
from pathlib import Path
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bloodbox import System, Volume


def provision(path):
    name = "setup-" + uuid.uuid4().hex
    source = Volume.import_raw(name, path)
    try:
        with System(source, cpus=2, memory=768, boot_args="quiet init=/etc/bb-provision") as vm:
            output = vm.expect(b"BB-INSTALL-END", timeout_ms=120000, poll_ms=100)
            if b"BB-PROVISIONED\r\n" not in output:
                raise RuntimeError(f"Ubuntu installation failed. Final output {output[-2400:]!r}")
            print(output[-400:].decode("utf-8", "replace"), flush=True)
            result = vm.save_disk(name + "-ok")
        try:
            staged = result.export_raw(path.with_suffix(".ready"))
            os.replace(staged, path)
        finally:
            result.delete()
    finally:
        source.delete()


if __name__ == "__main__":
    provision(Path(sys.argv[1]))
