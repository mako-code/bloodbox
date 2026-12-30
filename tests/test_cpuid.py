"""CPUID is answered inside the guest, without a change in what programs see."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from bloodbox import Box

ROOT = Path(__file__).resolve().parent.parent
LEAVE = "89c7b83c0000000f05"  # exit(eax)


def program(code):
    """The smallest ELF file that runs this code."""
    header = bytes.fromhex("7f454c46020101" + "00" * 9 + "02003e0001000000" + "7800400000000000" + "4000000000000000"
                           + "00" * 12 + "4000380001000000" + "00000000")
    return header + bytes.fromhex("0100000005000000" + "00" * 8 + "0000400000000000" * 2) \
        + (120 + len(code)).to_bytes(8, "little") * 2 + bytes.fromhex("0010000000000000") + code


@unittest.skipUnless(sys.platform == "linux", "x86 guest kernel")
class Cpuid(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as where:
            out = Path(where) / "probe"
            subprocess.run(["musl-gcc", "-O1", "-static", "-no-pie", "-s", ROOT / "tests/cpuid.c", "-o", out],
                           check=True)
            cls.probe = out.read_bytes()

    def install(self, vm):
        vm.write("probe", self.probe)
        vm.checked("exec", cmd="chmod +x probe")

    def test_programs_see_the_same_answers(self):
        kernels = [(1, "alpine")]
        if (ROOT / "build/vmlinux-smp").exists():
            kernels.append((4, "ubuntu"))
        for cpus, image in kernels:
            with self.subTest(cpus=cpus), Box(image, cpus=cpus, memory=128) as vm:
                self.install(vm)
                first = vm.checked("exec", cmd="./probe dump")["stdout"]
                for _ in range(3):  # later processes run the replaced instruction
                    self.assertEqual(vm.checked("exec", cmd="./probe dump")["stdout"], first)
                    result = vm.checked("exec", cmd="./probe")["stdout"]
                    self.assertNotIn("BAD", result)
                    self.assertEqual(len(result.splitlines()), 15, result)

    def test_only_private_memory_changes(self):
        with Box(checkpoints=True) as vm:
            self.install(vm)
            digest = vm.checked("exec", cmd="sha256sum probe")["stdout"]
            self.assertEqual(vm.checked("exec", cmd="./probe site; ./probe site")["stdout"], "cda2\ncda2\n")
            self.assertEqual(vm.checked("exec", cmd="sha256sum probe")["stdout"], digest)
            with vm.fork() as child:
                self.assertEqual(child.checked("exec", cmd="./probe site")["stdout"], "cda2\n")
                self.assertNotIn("BAD", child.checked("exec", cmd="./probe")["stdout"])
                child.rewind()
                self.assertEqual(child.checked("exec", cmd="./probe site")["stdout"], "cda2\n")

    def test_sandboxed_program_cannot_mark_code_for_others(self):
        # mov eax, 0xc3a20f contains "cpuid; ret". A jump into it is a real
        # CPUID, but the bytes must stay an operand for everyone else.
        with Box() as vm:
            self.install(vm)
            vm.write("p", program(bytes.fromhex("31c0b80fa2c300" + "9090909090" + "83e07f" + LEAVE)))
            vm.checked("exec", cmd="chmod +x p")
            self.assertEqual(vm.exec("./p")["code"], 0x0f)
            self.assertEqual(vm.exec("cp p q; chmod +x q; ./q")["code"], 0x0f)
            for _ in range(3):
                self.assertEqual(vm.checked("exec", cmd="./probe poison p 123")["stdout"], "cd\n")
                self.assertEqual(vm.exec("./p; ./probe site >/dev/null; ./p")["code"], 0x0f)
            # Another CPUID in the same file must not carry the mark along.
            vm.write("r", program(bytes.fromhex("31c00fa2" + "31c0b80fa2c300" + "9090909090" + "83e07f" + LEAVE)))
            vm.checked("exec", cmd="chmod +x r")
            for _ in range(3):
                vm.checked("exec", cmd="./probe poison r 127")
                self.assertEqual(vm.exec("./r")["code"], 0x0f)

    def test_changed_file_is_not_touched(self):
        # The bytes 0f a2 move into an operand of a file with the same inode.
        cpuid = program(bytes.fromhex("31c00fa2" + "9090909090" + "b807000000" + LEAVE))
        data = program(bytes.fromhex("90b80fa200009090" + "83e07f90" + LEAVE))
        with Box() as vm:
            vm.write("p", cpuid)
            self.assertEqual(vm.exec("chmod +x p; ./p; ./p; ./p")["code"], 7)
            vm.write("q", data)
            for _ in range(3):
                self.assertEqual(vm.exec("cat q >p; ./p")["code"], 0x0f)
                vm.write("r", cpuid)
                self.assertEqual(vm.exec("cat r >p; ./p")["code"], 7)


if __name__ == "__main__":
    unittest.main()
