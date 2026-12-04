#!/usr/bin/env python3
# Differential fuzzer for clingo: random programs, random option sets, checked against a no-preprocessing run.
# Usage: ./fuzz.py [--seed S] [--only N] [--tout T] ; ./fuzz.py --check FILE --task T --pipe P --cand "OPTS"

import argparse
import copy
import json
import os
import random
import re
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time

import fuzzstats

HERE = os.path.dirname(os.path.realpath(__file__))
RED, GREEN, YELLOW, MAGENTA, NC = "\033[31m", "\033[32m", "\033[33m", "\033[35m", "\033[0m"
# /etc/ld.so.preload puts a lib before the ASan runtime
ENV = dict(os.environ,
           ASAN_OPTIONS="verify_asan_link_order=0:detect_leaks=1:abort_on_error=1",
           UBSAN_OPTIONS="print_stacktrace=1:halt_on_error=1")
REF = ["--eq=0", "--no-backprop", "--trans-ext=no", "--sat-prepro=no"]
OK_RC = {0, 10, 20, 30}
MAX_OUT = 64 << 20
BAD_OUT = ["AddressSanitizer", "LeakSanitizer", "runtime error:", "Assertion", "*** ERROR"]
TASKS = ["solve", "enum", "opt", "proj"]
OPT_ERR = ["*** ERROR: (clingo): <config>", "*** ERROR: (clingo): In context",
           "*** ERROR: (clasp): <config>", "*** ERROR: (clasp): In context"]
# already reported, see bugs/; --no-known turns this off
KNOWN = {}

options: argparse.Namespace
current_proc = None


def _cleanup_and_exit(_signum, _frame):
    if current_proc is not None and current_proc.poll() is None:
        current_proc.kill()
        current_proc.wait()
    write_stats()
    sys.exit(0)


signal.signal(signal.SIGHUP, _cleanup_and_exit)
signal.signal(signal.SIGTERM, _cleanup_and_exit)


class Bug(Exception):
    pass


class Skip(Exception):
    pass


class Timeout(Skip):
    def __init__(self, cmd):
        super().__init__("timeout: " + cmd_str(cmd))
        self.cmd = cmd


def unique_file(prefix, suffix=".lp", max_num_files=100000):
    counter = 1
    while True:
        path = os.path.join(options.outdir, f"{prefix}_{counter}{suffix}")
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL, stat.S_IREAD | stat.S_IWRITE)
            os.close(fd)
            return path
        except OSError:
            pass
        counter += 1
        if counter > max_num_files:
            print(f"Cannot create unique_file, last try was: {path}")
            sys.exit(-1)


def cmd_str(cmd):
    return " ".join(shlex.quote(str(x)) for x in cmd)


def run(cmd, outfile=None, tout=None):
    global current_proc
    if options.verbose:
        print(f"{MAGENTA}--> {cmd_str(cmd)}{NC}")
    # a file instead of a pipe, so that huge outputs (millions of models) can be skipped without reading them
    out = open(outfile, "w") if outfile else tempfile.TemporaryFile("w+")
    proc = subprocess.Popen(cmd, stdout=out, stderr=subprocess.PIPE, text=True, env=ENV)
    current_proc = proc
    try:
        so, se = proc.communicate(timeout=tout or options.tout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        current_proc = None
        raise Timeout(cmd)
    finally:
        if outfile:
            out.close()
    current_proc = None
    if not outfile:
        size = out.seek(0, os.SEEK_END)
    if any(e in se for e in OPT_ERR):
        stats["opt_errs"] += 1
        raise Skip("option error: " + se.strip().splitlines()[0])
    if options.known:
        for name, pat in KNOWN.items():
            if pat in se:
                stats["known"] += 1
                raise Skip(f"known bug {name}")
    if proc.returncode not in OK_RC or any(b in se for b in BAD_OUT):
        lines = se.strip().splitlines()
        first = next((i for i, l in enumerate(lines) if "runtime error:" in l or "ERROR: " in l or "leak of" in l), None)
        tail = "\n".join(lines[first:first + 40] if first is not None else lines[-15:])
        raise Bug(f"crash/error rc={proc.returncode}\n{tail}\n--> {cmd_str(cmd)}")
    if outfile:
        return ""
    with out:
        if size > MAX_OUT:
            raise Skip(f"output too large ({size >> 20} MB): {cmd_str(cmd)}")
        out.seek(0)
        return out.read()


class Result:
    def __init__(self, js, cmd):
        self.cmd = cmd
        self.status = js["Result"]
        calls = js.get("Call", [])
        wits = calls[-1].get("Witnesses", []) if calls else []
        # hierarchical optimization reports lower bounds as {"Lower": [...]}
        wits = [w for w in wits if "Value" in w]
        self.models = [frozenset(w["Value"]) for w in wits]
        self.costs = [tuple(w.get("Costs", [])) for w in wits]
        m = js.get("Models", {})
        self.number = m.get("Number", 0)
        self.more = m.get("More", "no")
        self.optimum = tuple(m["Costs"]) if "Costs" in m else None
        self.opt_found = m.get("Optimum") == "yes"
        self.optimal = m.get("Optimal")
        self.stats = js.get("Stats", {})


def solve(binary, inputs, opts, pre=(), ref=False, complete=True):
    cmd = [binary, *pre, "--outf=2", *opts, *inputs]
    try:
        js = run(cmd)
    except Bug as e:
        # the program itself does not parse: not a bug, e.g. while minimizing
        if ref and "parsing failed" in str(e):
            raise Skip("invalid input program")
        raise
    try:
        res = Result(json.loads(js), cmd)
    except (json.JSONDecodeError, KeyError) as e:
        raise Bug(f"bad JSON output ({e})\n--> {cmd_str(cmd)}")
    # optN -n k stops after k optimal models: the optimum is still proven
    if res.status == "UNKNOWN" or (complete and res.more != "no" and not res.opt_found):
        raise Skip("unfinished: " + cmd_str(cmd))
    return res


def rnd_opts(task, threads_ok=True):
    pool = [
        lambda: f"--configuration={random.choice(['frumpy', 'jumpy', 'tweety', 'handy', 'crafty', 'trendy', 'auto'])}",
        lambda: "--heuristic=" + random.choice(["berkmin", "vmtf", "vsids", "domain", "unit", "none",
                                                "berkmin,3", "vmtf,2", "vsids,70"]),
        lambda: f"--eq={random.choice([0, 1, 3, 5, -1])}",
        lambda: random.choice(["--backprop", "--no-backprop"]),
        lambda: "--trans-ext=" + random.choice(["no", "all", "choice", "card", "weight", "scc", "integ", "dynamic"]),
        lambda: "--sat-prepro=" + random.choice(["no", "1", "2", "3", "2,iter=1", "3,occ=5", "1,size=1"]),
        lambda: random.choice(["--no-gamma", "--dlp-old-map", "--eq-dfs"]),
        lambda: "--lookahead=" + random.choice(["atom", "body", "hybrid", "atom,3", "no"]),
        lambda: "--no-lookback",
        lambda: f"--rand-freq={random.choice([0.01, 0.1, 0.5, 1.0])}",
        lambda: f"--seed={random.randint(0, 2**31 - 1)}",
        lambda: "--sign-def=" + random.choice(["asp", "pos", "neg", "rnd"]),
        lambda: "--sign-fix",
        lambda: "--restarts=" + random.choice(["F,10", "L,5", "x,10,1.5", "+,5,3", "D,50,0.8", "no", "L,1"]),
        lambda: "--local-restarts",
        lambda: "--deletion=" + random.choice(["basic,50", "sort,90,lbd", "ipSort,20,mixed", "ipHeap", "no"]),
        lambda: "--del-max=" + random.choice(["10,0", "100,1"]),
        lambda: "--strengthen=" + random.choice(["local", "recursive,short", "recursive,binary,no", "no"]),
        lambda: f"--otfs={random.randint(0, 2)}",
        lambda: f"--reverse-arcs={random.randint(0, 3)}",
        lambda: "--contraction=" + random.choice(["3", "5,allUIP", "10,dynamic", "no"]),
        lambda: "--loops=" + random.choice(["common", "shared", "distinct", "no"]),
        lambda: "--partial-check=" + random.choice(["50", "10,2", "100"]),
        lambda: random.choice(["--init-moms", "--no-init-moms"]),
        lambda: "--score-res=" + random.choice(["auto", "min", "set", "multiset"]),
        lambda: "--score-other=" + random.choice(["auto", "no", "loop", "all"]),
        lambda: "--update-lbd=" + random.choice(["less", "glucose", "pseudo", "no"]),
        lambda: "--counter-restarts=" + random.choice(["3", "7,1023"]),
        lambda: "--shuffle=" + random.choice(["1,1", "5,2"]),
        lambda: "--save-progress=" + random.choice(["0", "1", "10"]),
        lambda: "--init-watches=" + random.choice(["rnd", "first", "least"]),
        lambda: "--update-mode=" + random.choice(["propagate", "conflict"]),
        lambda: "--learn-explicit",
        lambda: "--dom-mod=" + random.choice(["level", "pos,show", "neg,scc", "true,all", "false,disj", "init", "factor,opt"]),
    ]
    if not options.clingo6:  # grounder options removed in clingo 6
        pool += [lambda: "--keep-facts",
                 lambda: "--preserve-facts=" + random.choice(["none", "body", "symtab", "all"])]
    if threads_ok:
        pool.append(lambda: f"-t{random.randint(2, 4)},{random.choice(['compete', 'split'])}")
    if task in ("solve", "enum"):
        pool.append(lambda: "--enum-mode=" + random.choice(["bt", "record"]))
    if task == "opt":
        pool += [
            lambda: "--opt-strategy=" + random.choice(
                ["bb", "bb,lin", "bb,hier", "bb,inc", "bb,dec", "usc", "usc,oll", "usc,one", "usc,k,2", "usc,pmres",
                 "usc,oll,disjoint", "usc,one,succinct", "usc,k,0,stratify", "usc,pmres,disjoint,succinct"]),
            lambda: "--opt-usc-shrink=" + random.choice(["lin", "inv", "bin", "rgs", "exp", "min", "lin,3"]),
            lambda: "--opt-heuristic=" + random.choice(["sign", "model", "sign,model"]),
            lambda: "--restart-on-model",
        ]
    k = random.choice([0, 1, 2, 3, 5, 8])
    opts = [f() for f in random.sample(pool, min(k, len(pool)))]
    if "--no-lookback" in opts:
        nolb = ("--heuristic", "--restarts", "--deletion", "--del-max", "--configuration", "--local-restarts",
                "--counter-restarts", "--strengthen", "--otfs", "--reverse-arcs", "--contraction", "--update-lbd",
                "--score-", "--init-moms", "--shuffle", "--opt-strategy=usc", "--opt-usc")
        opts = [o for o in opts if not o.startswith(nolb)]
    return opts


def task_opts(t, cand=False):
    """At most k models: no full enumeration, so that hard programs remain usable."""
    if t["task"] == "opt":
        return ["--opt-mode=opt", "-n0"] if t["k"] == 1 else ["--opt-mode=optN", f"-n{t['k']}"]
    if t["task"] == "proj":
        mode = random.choice(["auto", "show", "project", "auto,1", "show,3", "project,2"]) if cand else "show"
        return [f"-n{t['k']}", "--project=" + mode]
    return [f"-n{t['k']}"]


def distinct(models):
    return set(models)


def optimal_set(res):
    if res.status == "UNSATISFIABLE":
        return set()
    return {m for m, c in zip(res.models, res.costs) if c == res.optimum}


def fmt_models(ms):
    out = []
    for m in sorted(sorted(x) for x in ms)[:4]:
        out.append("{" + " ".join(m[:12]) + (" ..." if len(m) > 12 else "") + "}")
    return " ".join(out) + (" ..." if len(ms) > 4 else "")


def diff_msg(a, b, an, bn):
    only_a = fmt_models(a - b)
    only_b = fmt_models(b - a)
    return f"{len(a)} models vs {len(b)}; only in {an}: {only_a}; only in {bn}: {only_b}"


def align_levels(a, b):
    # regrounding may drop a minimize level whose cost is always 0: drop such levels from the longer one
    def n(r):
        return len(r.optimum) if r.optimum is not None else 0
    if n(a) == n(b):
        return a, b
    if a.optimum is None or b.optimum is None:
        a, b = copy.copy(a), copy.copy(b)
        a.optimum, b.optimum = a.optimum or (), b.optimum or ()
    swap = n(a) < n(b)
    long_, short = (b, a) if swap else (a, b)
    vecs = [long_.optimum or ()] + long_.costs
    zero = [i for i in range(n(long_)) if all(len(v) > i and v[i] == 0 for v in vecs)]
    drop = set(zero[:n(long_) - n(short)])
    out = copy.copy(long_)
    out.optimum = tuple(x for i, x in enumerate(long_.optimum or ()) if i not in drop)
    out.costs = [tuple(x for i, x in enumerate(c) if i not in drop) for c in long_.costs]
    return (a, out) if swap else (out, b)


TERM_SHOW = re.compile(r"^#show (s\(\d+\)) : (.*)\.$", re.M)


def term_conds(prog):
    """gen.py's conditional show terms as {term: [cube]}, a cube being [(atom, positive)]."""
    conds = {}
    for term, cond in TERM_SHOW.findall(open(prog).read()):
        cube = []
        for lit in cond.split(", "):
            if lit.startswith("not not "):
                cube.append((lit[8:], None))
            elif lit.startswith("not "):
                cube.append((lit[4:], False))
            else:
                cube.append((lit, True))
        conds.setdefault(term, []).append(cube)
    return conds


def cube_str(cube):
    return ", ".join(("not not " if pos is None else "" if pos else "not ") + a for a, pos in cube)


SHOW_SIG = re.compile(r"^#show (-?\w+)/0\.$", re.M)
ATOM = re.compile(r"(?<![#\w-])-?[a-z_]\w*\b(?!\s*\()")


def shown_universe(t):
    """(atoms that can be shown, {show term: cubes}) of a gen.py program."""
    if "universe" not in t:
        text = open(t["prog"]).read()
        explicit = re.search(r"^#show\.$", text, re.M)
        atoms = SHOW_SIG.findall(text) if explicit else [a for a in ATOM.findall(text) if a != "not"]
        t["universe"] = (set(atoms), term_conds(t["prog"]))
    return t["universe"]


def ref_solve(t, extra, opts, complete=False):
    """The reference configuration on the program plus extra statements."""
    f = unique_file("check")
    try:
        open(f, "w").write(open(t["prog"]).read() + "\n" + "\n".join(extra) + "\n")
        return solve(options.clingo, [f], REF + opts, ref=True, complete=complete)
    except Timeout as e:
        raise Skip("check timeout") from e
    finally:
        os.unlink(f)


def verify_model(t, model, costs):
    """Is model the shown part of an answer set (with a cost of at most costs)?"""
    key = (model, costs)
    done = t.setdefault("verified", set())
    if key in done:
        return
    atoms, terms = shown_universe(t)
    unknown = model - atoms - set(terms)
    if unknown:
        raise Bug(f"model shows symbols that the program cannot show: {sorted(unknown)[:6]}")
    extra = [f":- {'not ' if a in model else ''}{a}." for a in sorted(atoms)]
    for j, (term, cubes) in enumerate(terms.items()):
        extra += [f"fz_t({j}) :- {cube_str(cube)}." for cube in cubes]
        extra.append(f":- {'not ' if term in model else ''}fz_t({j}).")
    opt = costs is not None and t["task"] == "opt"
    res = ref_solve(t, extra, ["--opt-mode=opt", "-n0"] if opt else ["-n1"], complete=opt)
    if res.status == "UNSATISFIABLE":
        raise Bug(f"not an answer set: {fmt_models([model])}")
    if opt and res.optimum is not None and len(res.optimum) == len(costs) and res.optimum > costs:
        raise Bug(f"model {fmt_models([model])} reported with cost {list(costs)}, its answer sets cost at least {list(res.optimum)}")
    done.add(key)


def ref_consequences(t, kind, pipe):
    """Reference brave/cautious consequences: (consequences or None if unsat, show terms to ignore).
    clingo 6 evaluates show term conditions on the consequences of their atoms (clasp's TermOutput::isTrue),
    or of whole cubes when reified (meta20.lp's conjunction/1)."""
    conds = term_conds(t["prog"]) if options.clingo6 else {}
    key = "cons_" + kind
    if key not in t:
        atoms = sorted({a for cubes in conds.values() for cube in cubes for a, _ in cube})
        extra = [f"#show fz_atom({i}) : {a}." for i, a in enumerate(atoms)]
        for j, cubes in enumerate(conds.values()):
            for i, cube in enumerate(cubes):
                extra += [f"fz_c({j},{i}) :- {cube_str(cube)}.", f"#show fz_cube({j},{i}) : fz_c({j},{i})."]
        res = ref_solve(t, extra, ["-n0", f"--enum-mode={kind}"], complete=True)
        t[key] = (atoms, res.models[-1] if res.models else None)
    atoms, cons = t[key]
    # the grounder turns "not not a" into "not aux" with aux :- not a, which clasp evaluates as "aux is not a
    # consequence", i.e. the result depends on the grounder's encoding
    ignore = frozenset(term for term, cubes in conds.items() if any(pos is None for cube in cubes for _, pos in cube))
    if cons is None:
        return None, ignore
    want = {x for x in cons if not x.startswith("fz_") and x not in conds}
    for j, (term, cubes) in enumerate(conds.items()):
        if term in ignore:
            continue
        for i, cube in enumerate(cubes):
            if pipe == "reify":
                ok = f"fz_cube({j},{i})" in cons
            else:
                ok = all((f"fz_atom({atoms.index(a)})" in cons) == pos for a, pos in cube)
            if ok:
                want.add(term)
                break
    return frozenset(want), ignore


def check_consequences(t, cand, pipe, kind):
    want, ignore = ref_consequences(t, kind, pipe)
    got = cand.models[-1] - ignore if cand.models else None
    if want != got:
        raise Bug(f"{kind} consequences: want {sorted(want or [])} got {sorted(got or [])}")
    atoms = sorted(shown_universe(t)[0])
    if got is None or not atoms:
        return
    # one atom checked independently of the consequence enumerators
    a = random.choice(atoms)
    res = ref_solve(t, [f":- not {a}." if kind == "brave" else f":- {a}."], ["-n1"])
    holds = (res.status != "UNSATISFIABLE") == (kind == "brave")
    if (a in got) != holds:
        raise Bug(f"{kind} consequences: {a} is{'' if a in got else ' not'} one, a solve with it "
                  f"{'false' if kind == 'cautious' else 'true'} is {res.status}")


def check_cand(t, ref, cand, pipe, kind):
    """Compares a bounded (-n k) candidate run with the reference run and verifies its models."""
    if (ref.status == "UNSATISFIABLE") != (cand.status == "UNSATISFIABLE"):
        raise Bug(f"status mismatch: ref {ref.status} vs {cand.status}")
    if kind in ("brave", "cautious"):
        return check_consequences(t, cand, pipe, kind)
    if cand.status == "UNSATISFIABLE":
        return
    task = t["task"]
    if task == "opt":
        if kind in ("text", "aspif"):
            ref, cand = align_levels(ref, cand)
        if ref.optimum != cand.optimum:
            raise Bug(f"optimum mismatch: ref {ref.optimum} vs {cand.optimum}")
        if t["k"] > 1:
            if ref.optimal != cand.optimal:
                raise Bug(f"number of optimal models: ref {ref.optimal} vs {cand.optimal}")
            a, b = optimal_set(ref), optimal_set(cand)
            if ref.more == "no" and cand.more == "no" and a != b:
                raise Bug("optimal models differ: " + diff_msg(a, b, "ref", "cand"))
        costs = [c if len(c) == len(t["levels"]) else None for c in cand.costs]
    else:
        a, b = distinct(ref.models), distinct(cand.models)
        if ref.more == "no" and not b <= a:
            raise Bug("models not found by the complete reference: " + diff_msg(b, a, "cand", "ref"))
        if cand.more == "no" and not a <= b:
            raise Bug("complete candidate misses models: " + diff_msg(a, b, "ref", "cand"))
        if (task == "proj" or kind == "direct") and ref.number != cand.number:
            raise Bug(f"model count mismatch: ref {ref.number} vs {cand.number}")
        if task == "proj" and len(cand.models) != len(b):
            raise Bug(f"projection printed duplicates: {len(cand.models)} models, {len(b)} distinct")
        costs = [None] * len(cand.models)
    for m, c in zip(cand.models, costs):
        verify_model(t, m, c)


def compare(task, ref, cand, kind):
    if (ref.status == "UNSATISFIABLE") != (cand.status == "UNSATISFIABLE"):
        raise Bug(f"status mismatch: ref {ref.status} vs {cand.status}")
    if task == "opt":
        if kind in ("text", "aspif"):
            ref, cand = align_levels(ref, cand)
        if ref.optimum != cand.optimum:
            raise Bug(f"optimum mismatch: ref {ref.optimum} vs {cand.optimum}")
        a, b = optimal_set(ref), optimal_set(cand)
        if a != b:
            raise Bug("optimal models differ: " + diff_msg(a, b, "ref", "cand"))
        return
    a, b = distinct(ref.models), distinct(cand.models)
    if kind == "brave":
        want = frozenset().union(*a) if a else None
        got = cand.models[-1] if cand.models else None
        if want != got:
            raise Bug(f"brave consequences: want {sorted(want or [])} got {sorted(got or [])}")
        return
    if kind == "cautious":
        want = frozenset.intersection(*a) if a else None
        got = cand.models[-1] if cand.models else None
        if want != got:
            raise Bug(f"cautious consequences: want {sorted(want or [])} got {sorted(got or [])}")
        return
    if a != b:
        raise Bug("models differ: " + diff_msg(a, b, "ref", "cand"))
    if task == "proj" and len(cand.models) != len(b):
        raise Bug(f"projection printed duplicates: {len(cand.models)} models, {len(b)} distinct")
    if task == "enum" and kind == "direct" and ref.number != cand.number:
        raise Bug(f"model count mismatch: ref {ref.number} vs {cand.number}")


def ground_to(fmt, prog, gopts):
    binary = options.clingo
    if options.clingo6:
        conv = "--convert=" + fmt + (",sccs" if "--reify-sccs" in gopts else "")
        gopts = [o for o in gopts if o != "--reify-sccs"]
    if fmt == "aspif":
        f = unique_file("aspif", ".aspif")
        run([binary, *([conv] if options.clingo6 else ["--mode=gringo"]), *gopts, prog], f)
    elif fmt == "text":
        f = unique_file("text", ".lp")
        run([binary, *([conv] if options.clingo6 else ["--text"]), *gopts, prog], f)
        if "#delayed" in open(f).read() or "#external" in open(prog).read():
            # externals with rules whose bodies gringo can only simplify on reparsing behave differently
            os.unlink(f)
            raise Skip("text output has #delayed")
    else:
        f = unique_file("reify", ".lp")
        run([binary, *([conv] if options.clingo6 else ["--output=reify"]), *gopts, prog], f)
    return f


def run_cand(t, ref, pipe, kind, copts, binary):
    tmp = None
    pre = []
    t["last_cmd"] = None
    gopts = [o for o in copts if o.startswith(("--keep-facts", "--preserve-facts"))]
    sopts = [o for o in copts if o not in gopts]
    try:
        if pipe == "direct":
            inputs = [t["prog"]]
            sopts = copts
        elif pipe in ("aspif", "text"):
            tmp = ground_to(pipe, t["prog"], gopts)
            inputs = [tmp]
            if pipe == "aspif" and options.clingo6:  # clingo 6 does not read aspif: solve it with clasp
                binary = os.path.join(os.path.dirname(binary), "clasp")
        else:
            tmp = ground_to("reify", t["prog"], gopts + random.choice([[], ["--reify-sccs"]]))
            inputs = [tmp, options.meta]
            sopts = [o for o in sopts if not o.startswith("--heuristic=domain") and not o.startswith("--dom-mod")]
        extra = task_opts(t, cand=True)
        cons = kind in ("brave", "cautious")
        if cons:
            extra = ["-n0", f"--enum-mode={kind}"]
            sopts = [o for o in sopts if not o.startswith("--enum-mode")]
        cand = solve(binary, inputs, sopts + extra, pre, complete=cons or t["task"] == "opt")
        t["last_cmd"] = cand.cmd
        check_cand(t, ref, cand, pipe, kind)
    finally:
        if tmp and not options.keep:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass


def gen_prog(t):
    t["prog"] = unique_file("fuzzTest")
    args = [os.path.join(HERE, "gen.py"), "--seed", str(t["gseed"]), "--size", t["size"]]
    if t["task"] == "opt":
        args.append("--opt")
    if t["task"] == "proj":
        args.append("--proj")
    if t["reifiable"]:
        args.append("--reifiable")
    if t["neg"]:
        args.append("--neg")
    if options.clingo6:
        args.append("--clingo6")
    with open(t["prog"], "w") as f:
        if subprocess.call([sys.executable, *args], stdout=f) != 0:
            print(f"{RED}ERROR: generator failed: {cmd_str(args)}{NC}")
            sys.exit(-1)


def rerun_cmd(seed):
    args, skip = [], False
    for x in sys.argv[1:]:
        if skip:
            skip = False
        elif x == "--seed":
            skip = True
        elif not x.startswith("--seed="):
            args.append(x)
    return cmd_str([sys.argv[0], *args, "--seed", str(seed), "--only", "1"])


def report(t, e, pipe, kind, copts, binary):
    print(f"{RED}BUG FOUND: {e}{NC}")
    print(f"{YELLOW}--> program:{NC} {t['prog']}")
    print(f"{YELLOW}--> reference:{NC} {cmd_str(t['ref_cmd'])}")
    if t.get("last_cmd"):
        print(f"{YELLOW}--> failing:{NC} {cmd_str(t['last_cmd'])}")
    if pipe == "ref":
        pipe = kind = "direct"
    check = [os.path.join(HERE, "fuzz.py"), "--check", t["prog"], "--task", t["task"], "-k", str(t["k"]), "--pipe", pipe,
             "--kind", kind, "--cand=" + " ".join(copts), "--clingo", binary]
    print(f"{YELLOW}--> check/minimize with:{NC} {cmd_str(check)}")
    print(f"{YELLOW}                         {NC} ./minim.py {cmd_str(check[1:])}")
    if "seed" in t:
        print(f"{YELLOW}--> re-run this fuzz test:{NC} {rerun_cmd(t['seed'])}")


def pick_cands(t):
    n = random.randint(3, 8)
    cands = []
    for _ in range(n):
        pipe = random.choices(["direct", "aspif", "text", "reify"],
                              [10, 3, 2, 3 if t["reifiable"] and t["task"] in ("solve", "enum") else 0])[0]
        kind = "direct" if pipe == "direct" else pipe
        if t["task"] in ("solve", "enum") and random.random() < 0.2:
            kind = random.choice(["brave", "cautious"])
        binary = options.asan if (options.asan and random.random() < options.asan_perc / 100) else options.clingo
        cands.append((pipe, kind, rnd_opts(t["task"], threads_ok=pipe != "reify"), binary))
    return cands


FEATURES = {
    "choice": re.compile(r"^\s*-?\d*\s*\{", re.M), "disjunction": re.compile(r"\|"),
    "#count": re.compile("#count"), "#sum": re.compile("#sum"), "#min": re.compile("#min[^i]"),
    "#max": re.compile("#max[^i]"), "#minimize": re.compile("#minimize"), "weak": re.compile(":~"),
    "condition": re.compile(r"\w : "), "not not": re.compile("not not"), "classical neg": re.compile(r"(^|[^\w])-x\d"),
    "show term": TERM_SHOW, "#project": re.compile("#project"), "#external": re.compile("#external"),
    "#heuristic": re.compile("#heuristic"), "#edge": re.compile("#edge"), "#show": re.compile("#show"),
}


def input_stats(t, ref):
    text = open(t["prog"]).read()
    xs = fstats
    xs.count("task", t["task"])
    xs.count("models asked (-n)", t["k"])
    xs.count("size", t["size"])
    xs.size("statements", text.count("\n"))
    xs.count("cnf core", text.split("\n", 1)[0][len("% core: "):] if text.startswith("% core: ") else "none")
    for name, pat in FEATURES.items():
        if pat.search(text):
            xs.count("features", name)
    xs.count("ref result", ref.status)
    xs.size("ref models", len(ref.models))
    lp, pr, core = (ref.stats.get(k, {}) for k in ("LP", "Problem", "Core"))
    if lp:
        xs.size("ground atoms", lp.get("Atoms", 0))
        xs.size("ground rules", lp.get("Rules", {}).get("Original", 0))
        xs.count("tight", lp.get("Tight", "?"))
        xs.count("disjunctive", "yes" if lp.get("Disjunctions", {}).get("Original", 0) else "no")
    if pr:
        xs.size("solver vars", pr.get("Variables", 0))
        xs.size("solver constraints", pr.get("Constraints", {}).get("Sum", 0))
    if core:
        xs.size("ref conflicts", core.get("Conflicts", 0))
    if t["task"] == "opt" and ref.optimum is not None:
        xs.count("opt levels", len(ref.optimum))
        xs.size("optimal models", len(optimal_set(ref)))


def cand_stats(pipe, kind, copts, binary, outcome, secs):
    xs = fstats
    asan = binary == options.asan
    xs.count("candidate", f"{pipe}/{kind}")
    xs.count("binary", ("asan " if asan else "") + ("clasp" if pipe == "aspif" and options.clingo6 else "clingo"))
    xs.count("outcome", outcome)
    xs.timing(f"cand {pipe}" + (" asan" if asan else ""), secs)
    xs.size("options per run", len(copts))
    for o in copts:
        name, _, val = o.partition("=")
        xs.count("option", name)
        if name != "--seed" and val:
            xs.count("option " + name, val)


def write_stats():
    if fstats is not None and options is not None and options.stats_json and not options.check:
        fstats.write(options.stats_json, stats)


def check_hang(cmd, ref_time):
    tout = 12 * options.tout
    try:
        run(cmd, tout=tout)
    except Skip:
        raise Bug(f"hang: no result within {tout:.0f}s, reference took {ref_time:.2f}s\n--> {cmd_str(cmd)}")
    except Bug:
        pass


def one_test(seed):
    random.seed(seed)
    t = {"seed": seed, "task": options.task or random.choices(TASKS, [6, 1, 3, 1])[0],
         "size": options.size or random.choices(["small", "normal", "big"], [3, 6, 1])[0],
         "gseed": random.randint(0, 2**62), "reifiable": random.random() < 0.3, "neg": random.random() < 0.4}
    t["k"] = options.k or {"solve": 1, "opt": random.choice([1, 1, 1, 2, 5, 20])}.get(
        t["task"], random.choice([2, 3, 5, 10, 20]))
    gen_prog(t)
    print(f"{GREEN}=== seed {seed} task {t['task']} size {t['size']} file {t['prog']}{NC}")
    stats["tests"] += 1
    pipe, kind, copts, binary = "ref", "ref", [], options.clingo
    try:
        t["ref_cmd"] = [options.clingo, "--outf=2", *REF, *task_opts(t), t["prog"]]
        start = time.time()
        ref = solve(options.clingo, [t["prog"]], REF + task_opts(t) + ["--stats"], ref=True,
                    complete=t["task"] == "opt")
        t["levels"] = ref.optimum or ()
        ref_time = time.time() - start
        fstats.timing("ref", ref_time)
        input_stats(t, ref)
        stats["unsat" if ref.status == "UNSATISFIABLE" else "sat"] += 1
        for pipe, kind, copts, binary in pick_cands(t):
            start, outcome = time.time(), "bug"
            try:
                run_cand(t, ref, pipe, kind, copts, binary)
                stats["runs"] += 1
                outcome = "ok"
            except Timeout as e:
                stats["skips"] += 1
                outcome = "timeout"
                # reify/text and ASan runs are legitimately much slower than the reference
                # without learning or a heuristic, search on the CNF cores is exponential
                blind = any(o in ("--no-lookback", "--heuristic=none") for o in copts)
                if pipe in ("direct", "aspif") and binary == options.clingo and ref_time < options.tout / 50 and not blind:
                    check_hang(e.cmd, ref_time)
            except Skip as e:
                stats["skips"] += 1
                outcome = "skip: " + str(e).split(":")[0][:40]
                if options.verbose:
                    print(f"{MAGENTA}skip: {e}{NC}")
            finally:
                cand_stats(pipe, kind, copts, binary, outcome, time.time() - start)
    except Skip as e:
        stats["ref_skips"] += 1
        fstats.count("ref result", "skip: " + str(e).split(":")[0][:40])
        if options.verbose:
            print(f"{MAGENTA}skip test: {e}{NC}")
    except Bug as e:
        t.setdefault("ref_cmd", [options.clingo, *REF, *task_opts(t), t["prog"]])
        report(t, e, pipe, kind, copts, binary)
        stats["bugs"] += 1
        if not options.keep_going:
            sys.exit(1)
        return
    if not options.keep:
        os.unlink(t["prog"])


def check_mode():
    t = {"prog": options.check, "task": options.task or "solve", "k": options.k or 1, "reifiable": True}
    copts = shlex.split(options.cand)
    binary = options.clingo
    try:
        t["ref_cmd"] = [options.clingo, "--outf=2", *REF, *task_opts(t), t["prog"]]
        ref = solve(options.clingo, [t["prog"]], REF + task_opts(t), ref=True, complete=t["task"] == "opt")
        t["levels"] = ref.optimum or ()
        random.seed(options.seed or 0)
        run_cand(t, ref, options.pipe, options.kind, copts, binary)
    except Skip as e:
        print(f"SKIP: {e}")
        sys.exit(2)
    except Bug as e:
        report(t, e, options.pipe, options.kind, copts, binary)
        sys.exit(1)
    print("OK")
    sys.exit(0)


def parse():
    p = argparse.ArgumentParser(description="Differential fuzzer for clingo")
    p.add_argument("--seed", type=int)
    p.add_argument("--only", type=int, default=2**40)
    p.add_argument("--tout", "-t", type=float, default=10)
    p.add_argument("--task", choices=TASKS)
    p.add_argument("-k", type=int, help="number of models to ask for (default: by task)")
    p.add_argument("--size", choices=["small", "normal", "big"])
    p.add_argument("--clingo", default=os.path.join(HERE, "..", "build", "rel20", "bin", "clingo"))
    p.add_argument("--asan", default=os.path.join(HERE, "..", "build", "asan20", "bin", "clingo"))
    p.add_argument("--asan-perc", type=int, default=15, help="percent of candidate runs on the ASan binary")
    p.add_argument("--meta-dir", default=os.path.join(HERE, "..", "examples", "reify", "common"),
                   help="meta.lp for clingo 5; clingo 6 uses meta20.lp from here")
    p.add_argument("--outdir", default=os.path.join(HERE, "out"))
    p.add_argument("--keep", action="store_true", help="keep generated files")
    p.add_argument("--keep-going", action="store_true", help="don't stop at the first bug")
    p.add_argument("--no-known", dest="known", action="store_false", help="report known bugs too")
    p.add_argument("--verbose", "-v", action="store_true")
    p.add_argument("--check", metavar="FILE", help="run reference vs one candidate on FILE")
    p.add_argument("--pipe", default="direct", choices=["direct", "aspif", "text", "reify"])
    p.add_argument("--kind", default="direct", choices=["direct", "aspif", "text", "reify", "brave", "cautious"])
    p.add_argument("--cand", default="")
    p.add_argument("--stats-every", type=int, default=100, help="print statistics every N tests")
    p.add_argument("--stats-json", help="write statistics here (default: OUTDIR/stats_PID.json, 'no' to disable)")
    o = p.parse_args()
    if o.stats_json is None:
        o.stats_json = os.path.join(o.outdir, f"stats_{os.getpid()}.json")
    elif o.stats_json == "no":
        o.stats_json = None
    if not os.path.isfile(o.asan):
        o.asan = None
    try:
        o.clingo6 = "version 6" in subprocess.run([o.clingo, "--version"], capture_output=True, text=True, env=ENV).stdout
    except OSError:
        o.clingo6 = False
    o.meta = os.path.join(HERE, "meta20.lp") if o.clingo6 else os.path.join(o.meta_dir, "meta.lp")
    return o


stats = {"sat": 0, "unsat": 0, "tests": 0, "runs": 0, "skips": 0, "ref_skips": 0, "opt_errs": 0, "known": 0, "bugs": 0}
fstats = None
options = None

if __name__ == "__main__":
    options = parse()
    os.makedirs(options.outdir, exist_ok=True)
    if options.check:
        options.keep = True
        check_mode()
    fstats = fuzzstats.Stats()
    try:
        for i in range(options.only):
            seed = options.seed if options.seed is not None else int.from_bytes(os.urandom(7))
            one_test(seed)
            if options.seed is not None:
                break
            if (i + 1) % options.stats_every == 0:
                print(f"{GREEN}--- stats: {stats}{NC}")
                print(fstats.summary(stats))
                write_stats()
    finally:
        write_stats()
    print(f"{GREEN}--- stats: {stats}{NC}")
    print(fstats.summary(stats))
    if options.stats_json:
        print(f"--- statistics written to {options.stats_json}")
