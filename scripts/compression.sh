# Sourced by the image builders. LZ4 costs about a third more disk than zstd
# and makes the first start of a large program noticeably faster, because one
# vCPU has to unpack everything it touches. Choose zstd for the smaller file.
case ${BLOODBOX_COMPRESSION:-lz4} in
    lz4) compression=(-comp lz4 -Xhc) ;;
    zstd) compression=(-comp zstd) ;;
    *) echo "BLOODBOX_COMPRESSION must be lz4 or zstd" >&2; exit 2 ;;
esac
