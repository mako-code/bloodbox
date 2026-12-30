#!/usr/bin/env python3
"""Extract only complete 2 MiB spans of the compact kernel's executable text."""
import os
from pathlib import Path
import struct
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bloodbox import Box

BLOCK = 2 << 20
RAM_OFFSET = 262144


def code_length(elf):
    # A virtual .text section has to fit in the executable load segment
    # at guest physical 2 MiB. Never include alignment padding or data.
    head = struct.unpack_from("<16sHHIQQQIHHHHHH", elf)
    if head[0][:6] != b"\x7fELF\x02\x01" or head[1:3] != (2,62) or head[9] != 56 or head[11] != 64:
        raise ValueError("expected the compact x86-64 kernel ELF")
    sections = [struct.unpack_from("<IIQQQQIIQQ", elf, head[6]+64*i) for i in range(head[12])]
    names = sections[head[13]]
    table = elf[names[4]:names[4]+names[5]]
    for section in sections:
        if not table.startswith(b".text\0", section[0]) or section[2] & 7 != 6:
            continue
        for i in range(head[10]):
            kind, flags, offset, virtual, physical, length, _, _ = struct.unpack_from(
                "<IIQQQQQQ", elf, head[5]+56*i)
            if (kind == 1 and flags == 5 and physical == BLOCK and virtual == section[3]
                    and offset == section[4] and section[5] <= length <= len(elf)-offset):
                return min(8, section[5] // BLOCK) * BLOCK
    raise ValueError("compact kernel has no suitable executable segment")


def main():
    folder = ROOT / "build"
    count = code_length((folder / "vmlinux").read_bytes())
    if not count:
        raise ValueError("kernel text is shorter than one 2 MiB block")
    # Only use a fresh, trusted boot. Never run a user task or open a project.
    # The sealed checkpoint lives in memory and closes before publication.
    with Box("alpine") as source, source.template() as seed:
        code = os.pread(seed._file.fileno(), count, RAM_OFFSET + BLOCK)
    if len(code) != count:
        raise OSError("incomplete text capture")
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        file = Path(temp) / "kernel-text"
        file.write_bytes(code)
        file.chmod(0o400)
        os.replace(file, folder/"kernel-text")
    print(f"Prepared {count//1024} KiB of post-boot kernel code")


if __name__ == "__main__":
    main()
