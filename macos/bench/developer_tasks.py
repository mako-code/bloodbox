"""Deterministic local developer tasks. Every call must produce one exact, newline-free answer."""
from dataclasses import dataclass
import hashlib
from functools import lru_cache
import shlex


# All trials get the same paths and locale, including the process-only runners.
ENV = "export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C; cd /tmp || exit 1; "
TOOLS = {"python": "python3", "node": "node", "gcc": "gcc"}
PROBE = "p=$(command -v %s) && set -- $(sha256sum \"$p\") && printf '%%s|%%s|%%s' \"$1\" \"$(id -u)\" \"$(uname -r)\""


@lru_cache(maxsize=256)
def answer(seed, factor):
    return str(sum((i * factor + seed) % 65521 for i in range(32768)))


def steps(image, seed):
    if image == "python":
        name = "test.py"
        lines = ["import sys", "seed = int(sys.argv[1])", "factor = 17",
                 "print(sum((i * factor + seed) % 65521 for i in range(32768)), end='')"]
        invoke = "python3 -B test.py"
        rerun = invoke
    elif image == "node":
        name = "test.js"
        lines = ["'use strict'", "const seed = Number(process.argv[2])", "const factor = 17",
                 "let total = 0", "for(let i = 0; i < 32768; ++i) total += (i * factor + seed) % 65521",
                 "process.stdout.write(String(total))"]
        invoke = "node test.js"
        rerun = invoke
    elif image == "gcc":
        name = "test.c"
        lines = ["#include <stdio.h>", "#include <stdlib.h>", "int main(int argc, char **argv) {",
                 "  const unsigned seed = atoi(argv[1]), factor = 17;", "  unsigned long total = 0;",
                 "  for(unsigned i=0; i<32768; ++i) total += (i * factor + seed) % 65521;",
                 '  printf("%lu", total);', "  return 0;", "}"]
        invoke = "gcc -O2 -std=c11 test.c -o test-app && ./test-app"
        rerun = "./test-app"
    else:
        raise ValueError(image)
    source = "\n".join(lines) + "\n"
    expected = hashlib.sha256(source.encode()).hexdigest()
    write = "printf '%s\\n' " + " ".join(map(shlex.quote, lines)) + " >" + name
    original = answer(seed, 17)
    repaired = answer(seed, 19)
    if original == repaired:
        raise ValueError("the broken program must be distinguishable")
    return [
        (ENV + f"{write} && {invoke} {seed}", original),
        (ENV + f"set -- $(sha256sum {name}) && printf %s \"$1\"", expected),
        (ENV + f"sed -i 's/factor = 17/factor = 19/' {name} && printf edited", "edited"),
        (ENV + f"{invoke} {seed}", repaired),
        (ENV + f"{rerun} {seed+7}", answer(seed+7, 19)),
    ]


@dataclass(frozen=True)
class Task:
    image: str
    steps: list
    probe: str


def task(image, index):
    seed = 1200 + index * 13
    actions = steps(image, seed)
    if any("\n" in line or "\n" in result or len(line) > 4000 for line, result in actions):
        raise ValueError("expected single-line commands and answers")
    return Task(image, actions, ENV + PROBE % TOOLS[image])
