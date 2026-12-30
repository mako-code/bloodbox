"""Linux file sealing. Some portable Python builds leave these constants out of fcntl.

The numbers are part of the kernel's stable interface on every architecture.
"""
ADD, GET = 1033, 1034
SEAL, SHRINK, GROW, WRITE = 1, 2, 4, 8
FIXED_SIZE = GROW | SHRINK | SEAL
ALL = WRITE | FIXED_SIZE
