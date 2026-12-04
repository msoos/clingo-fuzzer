#!/usr/bin/env python3
# Near-threshold mixed-width k-CNF in a few loosely linked blocks: conflicts deep
# in the search, components that split; usage: ./cnf-fuzz-blocks.py -s SEED [-T TYPE] [-n MIN] [-N MAX]
import argparse
import random

ap = argparse.ArgumentParser()
ap.add_argument("-s", type=int, default=0)
ap.add_argument("-T", type=int, default=0)
ap.add_argument("-n", type=int, default=25)
ap.add_argument("-N", type=int, default=140)
a = ap.parse_args()
rnd = random.Random(a.s)

n = rnd.randint(a.n, max(a.n, a.N))
blocks = rnd.choice([1, 1, 2, 3, 5])
cls = []
for b in range(blocks):
    lo = 1 + b * n // blocks
    hi = (b + 1) * n // blocks
    width = hi - lo + 1
    if width < 6:
        continue
    ratio = rnd.uniform(2.5, 4.6)
    for _ in range(int(width * ratio)):
        k = rnd.choice([2, 3, 3, 3, 4, 4, 5, 7])
        vs = rnd.sample(range(lo, hi + 1), min(k, width))
        cls.append([v if rnd.random() < 0.5 else -v for v in vs])
for _ in range(rnd.randint(0, n // 4)):
    vs = rnd.sample(range(1, n + 1), min(3, n))
    cls.append([v if rnd.random() < 0.5 else -v for v in vs])

print(["c t mc", "c t pmc", "c t wmc", "c t pwmc"][a.T])
print(f"p cnf {n} {len(cls)}")
for c in cls:
    print(" ".join(map(str, c)) + " 0")
