"""Convert the environment of an OCI image configuration on stdin to NUL-separated pairs."""
import json
import re
import sys

MAX_BYTES, MAX_PAIRS = 16383, 64


def pairs(config):
    found = {}
    for item in (config.get("config") or {}).get("Env") or []:
        name, equal, value = item.partition("=")
        if not equal or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or "\0" in value:
            raise ValueError(f"unsupported image variable {name!r}")
        if name not in ("HOME", "USER"):
            found[name] = value
    data = b"".join(f"{k}={v}\0".encode() for k, v in found.items())
    if len(found) > MAX_PAIRS or len(data) > MAX_BYTES:
        raise ValueError("the image environment exceeds 64 variables or 16 KiB")
    return data


if __name__ == "__main__":
    sys.stdout.buffer.write(pairs(json.load(sys.stdin)))
