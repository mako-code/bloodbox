"""A deterministic five-call coding loop with no model or network dependency."""
import time

# Each step is its own /bin/sh -c. Keep stdout one line for the bwrap fixture.
STEPS = [
    ("printf '%s' 'echo $(( $1 - $2 ))' > /tmp/total.sh && printf created", "created"),
    ("cat /tmp/total.sh", "echo $(( $1 - $2 ))"),
    ('if [ "$(sh /tmp/total.sh 7 3)" = 10 ]; then printf pass; else printf fail; fi', "fail"),
    ("sed -i 's/ - / + /' /tmp/total.sh && printf patched", "patched"),
    ('test "$(sh /tmp/total.sh 7 3)" = 10 && test "$(sh /tmp/total.sh 2 3)" = 5 && printf pass', "pass"),
]


def replay(count, call):
    times = []
    for i in range(count + 1):
        start = time.perf_counter_ns()
        for cmd, expected in STEPS:
            actual = call(cmd)
            if actual != expected:
                raise RuntimeError(f"{cmd!r}: got {actual!r}, expected {expected!r}")
        if i:
            times.append((time.perf_counter_ns() - start) / 1000)
    return times
