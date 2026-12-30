"""A rewind restores guest page tables. Cached translations must not survive it."""
import unittest

from bloodbox import Box, ROOT

# Each page starts with its own index. A round points every address at
# another page and reads through it, so the CPU caches the new translation.
SETUP = """
import ctypes, mmap, os
PAGES = 64
libc = ctypes.CDLL(None, use_errno=True)
libc.mmap.restype = ctypes.c_void_p
libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_long]
fd = os.open("pages", os.O_RDWR | os.O_CREAT, 0o600)
os.write(fd, b"".join(bytes([i]) * 4096 for i in range(2 * PAGES)))
base = libc.mmap(None, PAGES * 4096, 3, mmap.MAP_SHARED, fd, 0)
def read(): return [ctypes.c_ubyte.from_address(base + i * 4096).value for i in range(PAGES)]
def swap():
    for i in range(PAGES):
        libc.mmap(base + i * 4096, 4096, 3, mmap.MAP_SHARED | 0x10, fd, (2 * PAGES - 1 - i) * 4096)
print(read() == list(range(PAGES)))
"""


@unittest.skipUnless((ROOT/"build/python.sqfs").exists(), "run make dev-images")
class Translations(unittest.TestCase):
    def test_remapped_pages_after_rewind(self):
        for prefetch in (True, False):
            with self.subTest(prefetch=prefetch), Box("python", memory=128, prefetch=prefetch) as vm:
                self.assertEqual(vm.checked("python", source=SETUP)["stdout"], "True\n")
                vm.mark()
                for _ in range(150):
                    seen = vm.checked("python", source="swap(); print(read() == list(range(127, 63, -1)))")
                    self.assertEqual(seen["stdout"], "True\n")
                    vm.rewind()
                    seen = vm.checked("python", source="print(read() == list(range(PAGES)))")
                    self.assertEqual(seen["stdout"], "True\n")


if __name__ == "__main__":
    unittest.main()
