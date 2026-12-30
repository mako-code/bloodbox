"""Network fixtures for the Alpine system shell."""
from shlex import quote


def serve_once(port, contents):
    # A backgrounded nc can still be waiting for its first time slice.
    # Check LISTEN without consuming the only connection or changing TCP
    # state in a checkpoint. BusyBox can bind to either address family.
    return (
        "ip addr add 10.77.0.1/30 dev eth0 && ip link set eth0 up && "
        f"echo {quote(contents)} >/root/blob && ("
        f"nc -l -p {port} </root/blob >/dev/null 2>&1 & pid=$!; "
        "for i in $(seq 1 200); do kill -0 \"$pid\" || exit 1; "
        f"grep -Eq ':{port:04X} [0-9A-F]+:0000 0A ' /proc/net/tcp* && exit 0; "
        "sleep 0.01; done; exit 1)"
    )
