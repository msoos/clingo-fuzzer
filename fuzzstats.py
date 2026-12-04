#!/usr/bin/env python3
# Distribution statistics of fuzzing runs. Usage: ./fuzzstats.py out/stats_*.json (merges and prints them)
import collections
import json
import os
import sys
import time

TIME_BOUNDS = [0.01, 0.1, 0.5, 1, 5]
COUNT_BOUNDS = [1, 2, 10, 100, 1000, 10000]


def bucket(x, bounds):
    lo = 0
    for b in bounds:
        if x < b:
            return f"[{lo},{b})"
        lo = b
    return f">={bounds[-1]}"


class Stats:
    def __init__(self):
        self.dist = collections.defaultdict(collections.Counter)
        self.time = collections.defaultdict(lambda: [0, 0.0, 0.0])  # n, total, max
        self.start = time.time()
        self.elapsed = 0.0

    def count(self, cat, key, n=1):
        self.dist[cat][str(key)] += n

    def size(self, cat, x):
        self.count(cat, bucket(x, COUNT_BOUNDS))

    def timing(self, cat, secs):
        t = self.time[cat]
        t[0], t[1], t[2] = t[0] + 1, t[1] + secs, max(t[2], secs)
        self.count(cat + " time", bucket(secs, TIME_BOUNDS))

    def to_json(self, counters):
        return {"elapsed": self.elapsed + time.time() - self.start, "counters": counters,
                "dist": {k: dict(v.most_common()) for k, v in sorted(self.dist.items())},
                "time": {k: {"n": n, "total": tot, "mean": tot / n if n else 0, "max": mx}
                         for k, (n, tot, mx) in sorted(self.time.items())}}

    def write(self, path, counters):
        with open(path + ".tmp", "w") as f:
            json.dump(self.to_json(counters), f, indent=1)
        os.replace(path + ".tmp", path)

    def summary(self, counters, width=150):
        return summary(self.to_json(counters), width)


def summary(js, width=150):
    lines = [f"elapsed {js['elapsed']:.0f}s  " + "  ".join(f"{k} {v}" for k, v in js["counters"].items())]
    for k, t in js["time"].items():
        lines.append(f"  time {k:22} n {t['n']:6}  mean {t['mean']:7.3f}s  max {t['max']:7.2f}s  total {t['total']:8.0f}s")
    for k, d in js["dist"].items():
        tot = sum(d.values())
        line = f"  {k:27} " + "  ".join(f"{key} {100 * n / tot:.0f}%" for key, n in d.items())
        lines.append(line if len(line) <= width else line[:width - 4] + " ...")
    return "\n".join(lines)


def merge(files):
    out = {"elapsed": 0.0, "counters": collections.Counter(), "dist": {}, "time": {}}
    for fn in files:
        js = json.load(open(fn))
        out["elapsed"] = max(out["elapsed"], js["elapsed"])
        out["counters"].update(js["counters"])
        for k, d in js["dist"].items():
            out["dist"].setdefault(k, collections.Counter()).update(d)
        for k, t in js["time"].items():
            m = out["time"].setdefault(k, {"n": 0, "total": 0.0, "max": 0.0})
            m["n"], m["total"], m["max"] = m["n"] + t["n"], m["total"] + t["total"], max(m["max"], t["max"])
    for t in out["time"].values():
        t["mean"] = t["total"] / t["n"] if t["n"] else 0
    out["dist"] = {k: dict(v.most_common()) for k, v in sorted(out["dist"].items())}
    out["counters"] = dict(out["counters"])
    return out


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("usage: fuzzstats.py STATS.json...")
    print(f"{len(sys.argv) - 1} files")
    print(summary(merge(sys.argv[1:]), width=10**6))
