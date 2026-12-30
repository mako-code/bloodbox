"""Offline QCOW2 exchange for immutable, self-contained machine disks.

This module only handles file descriptors supplied by the operator. It
never resolves filenames or mounts a filesystem from an image. Import the
active disk view, not the source VMM's RAM, snapshots or backing chain.
Format: https://www.qemu.org/docs/master/interop/qcow2.html
"""
import errno
import fcntl
import os
import struct
import zlib


_MAGIC = b"QFI\xfb"
_HEADER = struct.Struct(">4sIQIIQIIQQIIQ")
_V3 = struct.Struct(">QQQII")
_U64 = struct.Struct(">Q")
_EXTENDED = struct.Struct(">QQ")
_COPIED = 1 << 63
_COMPRESSED = 1 << 62
_ADDRESS = ((1 << 56)-1) & ~511
_MIB = 1 << 20


def _check(test, reason):
    if not test:
        raise ValueError(f"QCOW2: {reason}")


def _size(n):
    _check(n % _MIB == 0 and 32 <= n // _MIB <= 131072, "use a disk of 32–131072 whole MiB")


def _read(fd, offset, count):
    data = os.pread(fd, count, offset)
    _check(len(data) == count, "short input")
    return data


def _write(fd, offset, data):
    if os.pwrite(fd, data, offset) != len(data):
        raise OSError("incomplete disk write")


def _copy(src, dst, start, target, n):
    """Clone whole extents where possible. Both outputs start as empty files."""
    if not (start | target | n) & 4095:
        try:
            request = struct.pack("=qQQQ", src, start, n, target)
            fcntl.ioctl(dst, getattr(fcntl, "FICLONERANGE", 0x4020940D), request)
            return
        except OSError as exc:
            if exc.errno not in (errno.ENOTTY, errno.EXDEV, errno.EINVAL, errno.EOPNOTSUPP):
                raise
    for pos in range(0,n,_MIB):
        chunk = _read(src, start+pos, min(n-pos, _MIB))
        if chunk.count(0) != len(chunk):
            _write(dst, target+pos, chunk)


def _decode(data, cluster, compression):
    if compression == 0:
        decoder = zlib.decompressobj(-12)
        error = zlib.error
    else:
        try:
            from compression import zstd
        except ImportError as exc:
            raise ValueError("QCOW2: zstd images require Python 3.14 or newer") from exc
        decoder = zstd.ZstdDecompressor(options={zstd.DecompressionParameter.window_log_max:23})
        error = zstd.ZstdError
    try:
        # The final sector may also contain the next compressed cluster.
        result = decoder.decompress(data, cluster + 1)
    except error as exc:
        raise ValueError("QCOW2: invalid compressed cluster") from exc
    _check(len(result) == cluster and decoder.eof, "wrong decoded cluster length")
    return result


def _allocated(bitmap, size):
    """Contiguous runs of allocated subclusters in an extended L2 entry."""
    unit = size // 32
    i = 0
    while i < 32:
        if not (bitmap >> i) & 1:
            i += 1
            continue
        first = i
        while i < 32 and (bitmap >> i) & 1:
            i += 1
        yield first * unit, (i-first) * unit


def unpack(src, dst, length):
    """Expand v2/v3 into a sparse raw disk. Return its virtual byte length."""
    (magic, version, backing, name_size, bits, size, encryption, entries, table,
     refcounts, ref_size, _, _) = _HEADER.unpack(_read(src,0,_HEADER.size))
    _check(magic == _MAGIC and version in (2,3), "expected version 2 or 3")
    _check(not (backing or name_size), "backing chains are unsupported")
    _check(not encryption, "encrypted images are unsupported")
    _check(9 <= bits <= 21, "invalid cluster size")
    _size(size)
    cluster = 1 << bits
    extended = False
    compression = 0
    if version == 3:
        flags, _, _, order, hdr_size = _V3.unpack(_read(src,72,_V3.size))
        _check(104 <= hdr_size <= cluster and not hdr_size % 8 and order <= 6, "invalid v3 header")
        _check(not flags & ~0x18, "dirty, corrupt, external or unsupported image features")
        if hdr_size >= 112:
            compression = _read(src,104,1)[0]
        _check(compression == int(bool(flags & 8)), "unsupported compression type")
        extended = bool(flags & 16)
        _check(not extended or bits >= 14, "invalid extended cluster size")
    entry = _EXTENDED if extended else _U64
    l2_count = cluster // entry.size
    coverage = cluster * l2_count
    needed = (size + coverage - 1) // coverage

    def bounds(offset, count):
        _check(cluster <= offset and not offset % cluster and offset + count <= length,
               "unaligned or out-of-range cluster")

    _check(needed <= entries <= 1 << 22, "invalid L1 coverage")
    _check(0 < ref_size * cluster <= 8 * _MIB, "invalid refcount table size")
    bounds(refcounts, ref_size * cluster)
    bounds(table, entries * 8)
    # Read-only expansion needs no updates to refcounts, but every referenced
    # refcount block must be present, including blocks after the last data.
    for pos in range(0, ref_size * cluster, 65536):
        refs = _read(src, refcounts + pos, min(65536, ref_size * cluster - pos))
        for (off,) in _U64.iter_unpack(refs):
            if off:
                bounds(off, cluster)
    os.ftruncate(dst,size)
    zero = bytes(cluster)
    for begin in range(0,needed,8192):
        chunk = _read(src,table+8*begin,min(needed-begin,8192)*8)
        for i,(l1,) in enumerate(_U64.iter_unpack(chunk),begin):
            if not l1:
                continue
            _check(not l1 & ~(_ADDRESS|_COPIED), "reserved L1 bits")
            off = l1 & _ADDRESS
            bounds(off, cluster)
            l2 = _read(src,off,cluster)
            # Adjacent plain clusters can share one reflink system call.
            source = target = run = 0
            for j,item in enumerate(entry.iter_unpack(l2)):
                pos = i * coverage + j * cluster
                if pos >= size:
                    break
                n = min(size - pos,cluster)
                value = item[0]
                mask = item[1] if extended else 0
                if not (value or mask):
                    continue
                if value & _COMPRESSED:
                    _check(not value & _COPIED and not mask, "invalid compressed descriptor")
                    shift = 62 - (bits - 8)
                    start = value & ((1 << shift)-1)
                    sectors = 1 + ((value & (_COMPRESSED-1)) >> shift)
                    end = (start & ~511) + sectors * 512
                    _check(cluster <= start < 1 << 56 and end <= length, "compressed data out of range")
                    decoded = _decode(_read(src,start,end-start),cluster,compression)
                    if decoded != zero:
                        _write(dst,pos,decoded[:n])
                    continue
                allowed = _COPIED | _ADDRESS | int(version == 3 and not extended)
                _check(not value & ~allowed, "reserved data descriptor bits")
                address = value & _ADDRESS
                if address:
                    bounds(address,cluster)
                else:
                    _check(not value & _COPIED, "missing cluster offset")
                if extended:
                    allocated = mask & 0xffffffff
                    _check(not allocated & (mask >> 32) and (address or not allocated),
                           "inconsistent subcluster bitmap")
                    if allocated != 0xffffffff:
                        for part,length_in_bytes in _allocated(allocated,cluster):
                            if part < n:
                                _copy(src,dst,address+part,pos+part,min(n-part,length_in_bytes))
                        continue
                if not address or value & 1:
                    continue
                if run and (source+run != address or target+run != pos):
                    _copy(src,dst,source,target,run)
                    run = 0
                if not run:
                    source,target = address,pos
                run += n
            if run:
                _copy(src,dst,source,target,run)
    return size


def pack(src, dst, size, extents):
    """Write a standalone v3 image. Emit only populated 64 KiB clusters."""
    _size(size)
    bits = 16
    cluster = 1 << bits
    entries = cluster // 8
    groups = (size + cluster*entries - 1) // (cluster*entries)
    # Up through 128 GiB, the header, refcount table and L1 fit one
    # cluster each. L2 tables are allocated lazily in guest address order.
    header = _HEADER.pack(_MAGIC,3,0,0,bits,size,0,groups,2*cluster,cluster,1,0,0)
    _write(dst,0,header+_V3.pack(0,0,0,4,104))
    l1 = bytearray(groups * 8)
    tail = 3 * cluster
    prev = -1
    l2_at = 0
    past = 0
    for first,end in extents:
        pos = max(first // cluster,past)
        past = (end + cluster - 1) // cluster
        while pos < past:
            group, slot = divmod(pos,entries)
            if group != prev:
                if prev >= 0:
                    _write(dst,l2_at,l2)
                _U64.pack_into(l1,group*8,_COPIED | tail)
                prev,l2_at,l2 = group,tail,bytearray(cluster)
                tail += cluster
            count = min(past-pos,entries-slot)
            _copy(src,dst,pos * cluster,tail,count * cluster)
            for k in range(count):
                _U64.pack_into(l2,(slot+k)*8,_COPIED | tail)
                tail += cluster
            pos += count
    if prev >= 0:
        _write(dst,l2_at,l2)
    _write(dst,2*cluster,l1)
    # Refcount blocks count themselves. All physical clusters in this
    # tightly packed file have one reference, including its metadata.
    per_block = cluster // 2
    used = tail // cluster
    blocks = (used+per_block-2) // (per_block-1)
    remaining = used + blocks
    for i in range(blocks):
        _write(dst,cluster+i*8,_U64.pack(tail))
        count = min(remaining,per_block)
        _write(dst,tail,b"\x00\x01"*count)
        remaining -= count
        tail += cluster
    os.ftruncate(dst,tail)
    return tail
