#!/usr/bin/env python3
# Random ground ASP program generator in gringo 5 syntax, after FuzzASP. Usage: gen.py --seed N [opts] > prog.lp
# One statement per line, so minim.py can delta-debug by line.

import argparse
import os
import random
import subprocess
import sys

p = argparse.ArgumentParser()
p.add_argument("--seed", type=int, default=None)
p.add_argument("--size", choices=["small", "normal", "big"], default="normal")
p.add_argument("--opt", action="store_true", help="add #minimize / weak constraints")
p.add_argument("--proj", action="store_true", help="#project the same atoms as #show")
p.add_argument("--reifiable", action="store_true", help="only what the meta encodings handle")
p.add_argument("--neg", action="store_true", help="use classical negation")
p.add_argument("--clingo6", action="store_true", help="positive conditions in disjunctions only over c/0 choice atoms")
a = p.parse_args()
rnd = random.Random(a.seed)

GEN = os.path.join(os.path.dirname(os.path.realpath(__file__)), "cnfgen")
# size arguments of the CNF generators (as in count_fuzzer)
CNF_SIZES = {
    "small": {"biere": "20 50 1", "brummayer": "-i 10 -I 40", "csp": "-n 10 -N 25", "blocks": "-n 40 -N 100"},
    "normal": {"biere": "150 500 2", "brummayer": "-i 30 -I 120", "csp": "-n 100 -N 400", "blocks": "-n 500 -N 2000"},
    "big": {"biere": "300 800 3", "brummayer": "-i 50 -I 220", "csp": "-n 200 -N 800", "blocks": "-n 700 -N 2800"},
}


def gen_cnf():
    """A structured CNF (circuits, layers, CSPs, linked blocks) from count_fuzzer's generators."""
    gen = rnd.choice(["biere", "brummayer", "csp", "blocks"])
    seed, size = rnd.randint(0, 10**9), CNF_SIZES[a.size][gen].split()
    if gen == "biere":
        exe = os.path.join(GEN, "biere-fuzz")
        if not os.path.exists(exe):  # build once; parallel instances may race, hence the rename
            tmp = f"{exe}.{os.getpid()}"
            subprocess.check_call(["g++", "-O2", "-o", tmp, os.path.join(GEN, "cnf-fuzz-biere.c")])
            os.replace(tmp, exe)
        cmd = [exe, str(seed), "0", *size]
    else:
        cmd = [sys.executable, os.path.join(GEN, f"cnf-fuzz-{gen}.py"), "-s", str(seed), "-T", "0", *size]
    nv, cls = 0, []
    for line in subprocess.run(cmd, capture_output=True, text=True, check=True).stdout.splitlines():
        if line.startswith("p cnf"):
            nv = int(line.split()[2])
        elif line and not line.startswith("c"):
            cls.append([int(x) for x in line.split()[:-1]])
    return gen, max(nv, 1), cls


# a structured CNF as the core of the program, so that the solver has to search
core = rnd.random() < 0.85
if core:
    cnfgen, natoms, cnf = gen_cnf()
else:
    lo, hi = {"small": (2, 8), "normal": (4, 25), "big": (15, 80)}[a.size]
    natoms = rnd.randint(lo, hi)
nrules = rnd.randint(natoms // 2 + 1, int(natoms * 2.2) + 2)

w = {k: rnd.randint(0, 10) for k in
     ["normal", "constraint", "disj", "choice", "headagg", "fact", "condhead"]}
w["normal"] += 3
w["choice"] += 2
w["constraint"] //= 3
p_not = rnd.choice([0, 20, 40, 60])
p_notnot = rnd.choice([0, 0, 5, 15])
p_neg = rnd.choice([0, 10, 30]) if a.neg else 0
p_agg = rnd.choice([0, 0, 10, 25, 50])
p_cond = rnd.choice([0, 10, 30])
maxbody = rnd.randint(1, 5)
maxhead = rnd.randint(2, 5)
maxwt = rnd.choice([1, 3, 10, 1000])
neg_wt = rnd.choice([False, True])
if core:
    w["fact"] = w["constraint"] = 0
    nrules = rnd.randint(0, {"small": 4, "normal": 8, "big": 12}[a.size])  # each may decide the program


def atom(i=None):
    if i is None:
        i = rnd.randrange(natoms)
    s = f"x{i}"
    if rnd.randint(1, 100) <= p_neg:
        s = "-" + s
    return s


def lit():
    s = atom()
    r = rnd.randint(1, 100)
    if r <= p_notnot:
        return "not not " + s
    if r <= p_notnot + p_not:
        return "not " + s
    return s


def weight():
    return rnd.randint(-maxwt if neg_wt else 0, maxwt)


def cond(maxlen=2):
    return ", ".join(lit() for _ in range(rnd.randint(1, maxlen)))


def agg_range(fun, ws):
    """Values the aggregate can take (mostly), so that its bound is not trivially out of reach."""
    if rnd.random() < 0.1:
        span = len(ws) * maxwt
        return (-span if neg_wt else 0), span
    if fun == "#count":
        return 0, len(ws)
    if fun in ("#min", "#max"):
        return min(ws), max(ws)
    if fun == "#sum+":
        return 0, sum(x for x in ws if x > 0)
    return sum(x for x in ws if x < 0), sum(x for x in ws if x > 0)


def guards(wmin, wmax):
    rel = ["<", "<=", ">", ">=", "=", "!="]
    out = 0.1  # bounds just outside the range
    left = right = ""
    if rnd.random() < 0.7:
        left = f"{rnd.randint(wmin - 1, wmax + 1) if rnd.random() < out else rnd.randint(wmin, wmax)} {rnd.choice(rel)} "
    if not left or rnd.random() < 0.3:
        right = f" {rnd.choice(rel)} {rnd.randint(wmin - 1, wmax + 1) if rnd.random() < out else rnd.randint(wmin, wmax)}"
    return left, right


def body_agg():
    n = rnd.randint(1, 5)
    fun = rnd.choice(["#count", "#sum", "#sum+", "#min", "#max", "set"])
    if fun == "set":
        left, right = guards(0, n)
        return left + "{ " + "; ".join(head_elem(50, lit()) for _ in range(n)) + " }" + right
    elems, ws = [], []
    for _ in range(n):
        tid = rnd.randint(0, n)  # tuple collisions on purpose
        ws.append(weight())
        t = f"{tid}" if fun == "#count" else f"{ws[-1]},{tid}"
        elems.append(f"{t} : {cond(2)}")
    left, right = guards(*agg_range(fun, ws))
    return left + fun + " { " + "; ".join(elems) + " }" + right


def body(minlen=0):
    parts = []
    for _ in range(rnd.randint(minlen, maxbody)):
        r = rnd.randint(1, 100)
        if r <= p_agg:
            parts.append(body_agg())
        elif r <= p_agg + p_cond:
            parts.append(f"{atom()} : {cond(2)}")
        else:
            parts.append(lit())
    return parts


def rule(head, minbody=0):
    b = body(minbody)
    if not b:
        return head + "."
    return f"{head} :- " + "; ".join(b) + "."


used_c = False


def disj_cond(maxlen=2):
    """clingo 6 rejects positive conditions of disjunction elements that depend on the disjunction."""
    global used_c
    lits = []
    for _ in range(rnd.randint(1, maxlen)):
        s = lit()
        if not s.startswith("not "):
            s, used_c = f"c{rnd.randrange(3)}", True
        lits.append(s)
    return ", ".join(lits)


def head_elem(c, e=None, disj=False):
    e = e or atom()
    if rnd.randint(1, 100) <= c:
        return f"{e} : {disj_cond(2) if disj and a.clingo6 else cond(2)}"
    return e


def gen_rule(kind):
    if kind == "fact":
        return atom() + "."
    if kind == "normal":
        return rule(atom(), 1)
    if kind == "constraint":
        return ":- " + "; ".join(body(1)) + "."
    if kind in ("disj", "condhead"):
        c = 40 if kind == "condhead" else 0
        h = rnd.choice([" ; ", " | "]).join(head_elem(c, disj=True) for _ in range(rnd.randint(2, maxhead)))
        return rule(h)
    if kind == "choice":
        n = rnd.randint(1, maxhead)
        h = "{ " + "; ".join(head_elem(p_cond) for _ in range(n)) + " }"
        if rnd.random() < 0.4:
            left, right = guards(0, n)
            h = left + h + right
        return rule(h)
    if kind == "headagg":
        n = rnd.randint(1, maxhead)
        fun = rnd.choice(["#count", "#sum"])
        elems, ws = [], []
        for _ in range(n):
            tid = rnd.randint(0, n)
            ws.append(weight())
            t = f"{tid}" if fun == "#count" else f"{ws[-1]},{tid}"
            e = f"{t} : {atom()}"
            if rnd.randint(1, 100) <= p_cond:
                e += f" : {cond(2)}"
            elems.append(e)
        left, right = guards(*agg_range(fun, ws))
        return rule(left + fun + " { " + "; ".join(elems) + " }" + right)
    raise ValueError(kind)


def gen_core():
    """The CNF's clauses as constraints, rules, disjunctions or aggregates over partly guessed atoms."""
    guessed = set(rnd.sample(range(natoms), int(natoms * rnd.choice([1.0, 1.0, 0.9, 0.7]))))
    res = []
    order = sorted(guessed)
    i = 0
    while i < len(order):
        n = rnd.choice([1, 1, 1, 2, 3])
        res.append("{ " + "; ".join(f"x{g}" for g in order[i:i + n]) + " }.")
        i += n
    enc = {k: rnd.randint(0, 10) for k in ["constraint", "rule", "disj", "agg"]}
    enc["constraint"] += 5
    def neg(l):  # the body literal falsifying clause literal l
        return f"not x{l - 1}" if l > 0 else f"x{-l - 1}"
    for c in cnf:
        kind = rnd.choices(list(enc), list(enc.values()))[0]
        pos = [l for l in c if l > 0]
        if kind == "rule" and pos:
            # prefer a head that is not guessed: its truth then depends on this support
            h = min(pos, key=lambda l: ((l - 1) in guessed, rnd.random()))
            body = [neg(l) for l in c if l != h]
            res.append(f"x{h - 1}" + (" :- " + ", ".join(body) if body else "") + ".")
        elif kind == "disj" and len(pos) > 1:
            body = [neg(l) for l in c if l < 0]
            res.append(" | ".join(f"x{l - 1}" for l in pos) + (" :- " + ", ".join(body) if body else "") + ".")
        elif kind == "agg" and len(c) > 1:
            lits = [f"x{l - 1}" if l > 0 else f"not x{-l - 1}" for l in c]
            if rnd.random() < 0.5:
                res.append(":- #count { " + "; ".join(f"{j} : {l}" for j, l in enumerate(lits)) + " } < 1.")
            else:
                ws = [rnd.randint(1, 3) for _ in lits]
                res.append(f":- #sum {{ " + "; ".join(f"{w},{j} : {l}" for j, (w, l) in enumerate(zip(ws, lits))) +
                           f" }} < {rnd.randint(1, min(ws))}.")
        else:
            res.append(":- " + ", ".join(neg(l) for l in c) + "." if c else ":- .")
    return res


out = gen_core() if core else []
kinds = list(w)
weights = [w[k] for k in kinds]
for i in range(natoms):
    if not core and rnd.random() < 0.9:  # undefined atoms make many constraints trivially violated
        out.append(rule(atom(i)) if rnd.random() < 0.65 else "{ " + atom(i) + " }.")
for _ in range(nrules):
    out.append(gen_rule(rnd.choices(kinds, weights)[0]))

if a.opt:
    for _ in range(rnd.randint(1, 6)):
        prio = rnd.randint(0, 2)
        if rnd.random() < 0.5:
            elems = "; ".join(f"{weight()}@{prio},{rnd.randint(0, 3)} : {cond(2)}"
                              for _ in range(rnd.randint(1, 4)))
            out.append(rnd.choice(["#minimize", "#maximize"]) + " { " + elems + " }.")
        else:
            out.append(f":~ {cond(3)}. [{weight()}@{prio},{rnd.randint(0, 3)}]")

if not a.reifiable:
    # conflicting duplicate externals have no defined order
    for i in rnd.sample(range(natoms), min(natoms, rnd.choice([0, 0, 1, 3]))):
        out.append(f"#external x{i}." +
                   rnd.choice(["", " [true]", " [false]", " [free]"]))
    for _ in range(rnd.choice([0, 0, 2, 6])):
        mod = rnd.choice(["level", "sign", "true", "false", "init", "factor"])
        out.append(f"#heuristic x{rnd.randrange(natoms)} : {cond(2)}. "
                   f"[{rnd.randint(-3, 5)}@{rnd.randint(0, 2)},{mod}]")
    if rnd.random() < 0.15:
        nodes = rnd.randint(2, 5)
        for _ in range(rnd.randint(1, 8)):
            u = rnd.randrange(nodes)
            v = u if rnd.random() < 0.1 else (u + rnd.randrange(1, nodes)) % nodes
            out.append(f"#edge ({u},{v}) : {cond(2)}.")

if a.proj or rnd.random() < 0.5:
    shown = sorted(rnd.sample(range(natoms), rnd.randint(0, natoms)))
    out.append("#show.")
    for i in shown:
        out.append(f"#show x{i}/0.")
        if a.proj:
            out.append(f"#project x{i}/0.")
    if not a.proj and rnd.random() < 0.3:
        for j in range(rnd.randint(1, 3)):
            out.append(f"#show s({j}) : {cond(2)}.")

if used_c:
    out.append("{ c0; c1; c2 }.")
rnd.shuffle(out)
if core:
    out.insert(0, f"% core: {cnfgen}")
print("\n".join(out))
