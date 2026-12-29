"""job --mini and --auto: run CMD on the Mac Mini, from a copy of the project. bin/job loads this only for those two, --status and --selftest.

The same source runs on both machines: the laptop pipes it over ssh to the Mini's /usr/bin/python3 (3.9), which calls
agent(). One connection each: sync (copy what changed, make a run folder), run (build the Python environment, then
bin/job with the Mini's own pools), back (what CMD wrote). Everything on the Mini is under ~/mini_jobs:

  bin/HASH/                 this file, job, and a `claude` that only says it can't run there
  pool/                     the core and GB locks, and the Mini's runs.jsonl
  projects/NAME-HASH/base/  the last copy of each file sent; runs/ID/tree/NAME is one run's own clone of it
  envs/ uv/ cache/ tmp/     Python environments, uv's downloads, caches, each run's TMPDIR

On the Mini, job starts a gate that says it has its places and waits for the laptop's go before CMD. --auto takes the laptop at once
when it is free; otherwise it queues on both, and the first to grant gets the job while the other place is given up.
AUTO_SEND is the most --auto copies (about 40 seconds at the 13 MB a second measured on Wi-Fi); over it the job stays here.

While CMD runs the laptop writes a byte every BEAT seconds. When they stop for LOST seconds, or the connection
closes, the Mini stops the job, so nothing is left running whatever happens to the laptop.
Guarded by `job --selftest`, which plays the Mini in a temporary home folder on this machine.
"""
import ctypes, fcntl, filecmp, hashlib, json, os, re, select, shutil, signal, subprocess, sys, threading, time

CORES, POOL_GB, MIN_DISK, MAX_SEND, KEEP_DAYS = 8, 9, 15e9, 5e9, 7
AUTO_SEND = float(os.environ.get("JOB_TEST_AUTO_SEND") or 500e6)
LOST = float(os.environ.get("JOB_TEST_LOST") or 45)
BEAT = min(5, LOST / 4)
REFUSED, UNREACHABLE, CUT, NOT_BACK = 120, 121, 122, 123  # exit codes of our own; anything else is CMD's
JUNK = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".DS_Store", ".venv", "venv"}
ASIDE = ".mini-"  # NAME.mini-RUN is the Mini's version of a file the laptop also changed
GRANTED = b"\x1djob granted\n"  # on the run's stderr, once it holds its cores and memory
GATE = ': > "$0/granted"; until [ -e "$0/go" ]; do sleep 0.1; done; exec nice -n 10 "$@"'
BOOT = "/usr/bin/python3 -Iuc 'import sys; i=sys.stdin.buffer; exec(compile(i.read(int(i.readline())), \"job_mini\", \"exec\")); agent()'"


def say(text):
    print(f"job: {text}", file=sys.stderr, flush=True)


def sig(path):
    """Changes whenever the file's content or mode does."""
    s = os.stat(path)
    return [s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_ino]


def copy_bytes(src, dst, n):
    """Exactly n bytes; False when src ends early."""
    while n:
        chunk = src.read(min(n, 1 << 20))
        if not chunk:
            return False
        dst.write(chunk)
        n -= len(chunk)
    return True


# ---- rules, no I/O to the other machine ----

def secret(rel):
    """Never leaves the laptop: any folder or file on the path with one of these names."""
    for part in rel.lower().split("/"):
        if part == ".git" or part.startswith((".env", "id_", ".oauth2")) or part.endswith((".pem", ".key")) \
                or any(w in part for w in ("credential", "secret", "token", "oauth")):
            return True
    return False


def private(real):
    return any((real + "/").startswith(os.path.realpath(os.path.expanduser(d)) + "/") for d in ("~/.private", "~/.ssh"))


def runs_claude(cmd):
    """CMD is `claude`, also behind env, nice and the like or inside sh -c '...'. A script that calls it meets the stub on PATH."""
    wrappers = ("env", "exec", "nice", "nohup", "time", "caffeinate")
    pattern = r"(?:^|[;&|(]\s*|\b(?:" + "|".join(wrappers) + r")\s+(?:-\S+\s+|\w+(?:=\S*)?\s+)*)(?:\S*/)?claude(?:\s|$)"
    head = []
    for a in cmd:  # up to the program itself: `x.py --model claude` is fine
        head.append(a)
        if os.path.basename(a) not in wrappers and not a.startswith("-") and "=" not in a and not a.isdigit() and not a.isupper():
            break
    scripts = [b for a, b in zip(cmd, cmd[1:]) if re.fullmatch(r"-\w*c", a)]
    return any(re.search(pattern, s) for s in [" ".join(head), *scripts])


def map_cmd(cmd, root, tree, bindir):
    """Laptop paths in CMD to the Mini's: a .venv, pyenv or python path to the environment there, the project to its copy."""
    first, part = r"(?<![^\s'\"=;|&(])", r"[^\s'\"=;|&(]*"
    out = []
    for a in cmd:
        for v in (".venv", "venv"):
            a = a.replace(f"{root}/{v}/bin/", bindir + "/")
        a = re.sub(first + rf"(?:{part}/)?\.?venv/bin/", lambda m: bindir + "/", a)
        a = re.sub(first + rf"/{part}/\.pyenv/(?:versions/[^/\s]+/bin|shims)/", lambda m: bindir + "/", a)
        a = re.sub(first + rf"/{part}/bin/python[\d.]*(?=$|[\s'\";|&)])", lambda m: bindir + "/python", a)
        out.append(re.sub(re.escape(root) + r"(?=$|[/\s'\";:,)])", lambda m: tree, a))
    return out


def outside(cmd, root, cwd):
    """The first path in CMD that is on this laptop, outside the project: it would not exist on the Mini."""
    for a in map_cmd(cmd, root, "/usr/tree", "/usr/env"):
        p = os.path.expanduser(a.split("=", 1)[-1] if a.startswith("-") else a)
        if not p.startswith(("/", "../")) and "/../" not in p:
            continue
        real = os.path.normpath(os.path.join(cwd, p))
        if (real + "/").startswith((root + "/", "/usr/", "/bin/", "/sbin/", "/opt/homebrew/", "/dev/", "/System/", "/Library/")):
            continue
        up = os.path.dirname(real)
        if os.path.exists(real) or up != "/" and os.path.exists(up):
            return a


# ---- on the Mini ----

def agent():
    h = json.loads(sys.stdin.buffer.readline())
    os.umask(0o077)
    globals()["on_mini_" + h["do"]](h, os.path.join(os.path.expanduser("~"), "mini_jobs"))


def reply(obj):
    sys.stdout.buffer.write(json.dumps(obj).encode() + b"\n")
    sys.stdout.buffer.flush()


def lock(path, wait=0, alive=lambda: True):
    """The open, locked file; None when somebody else still has it after `wait` seconds."""
    f, end = open(path, "a"), time.time() + wait
    while alive():
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except BlockingIOError:
            if time.time() >= end:
                break
            time.sleep(0.3)
    f.close()


def read_json(path):
    with open(path) as f:
        return json.load(f)


def write_json(path, obj):
    with open(path + ".new", "w") as f:
        json.dump(obj, f)
    os.replace(path + ".new", path)


def clear_way(path):
    """Make path's folder, removing a stale file where a folder must be, or a stale folder at path."""
    up = os.path.dirname(path)
    if os.path.isdir(path):
        shutil.rmtree(path)
    while not os.path.isdir(up):
        if os.path.lexists(up):
            os.unlink(up)
            break
        up = os.path.dirname(up)
    os.makedirs(os.path.dirname(path), exist_ok=True)


def clean(home):
    """Remove run folders nobody used for KEEP_DAYS, then the project copies and environments that go with them."""
    def old(p):
        return os.path.exists(p) and time.time() - os.path.getmtime(p) > KEEP_DAYS * 86400

    def names(d):
        return sorted(os.listdir(d)) if os.path.isdir(d) else []

    def drop(path, mark, held):
        if old(mark):
            f = lock(held)
            if f:
                shutil.rmtree(path, ignore_errors=True)
                f.close()
    for p in names(f"{home}/projects"):
        d = f"{home}/projects/{p}"
        for r in names(f"{d}/runs"):
            run = f"{d}/runs/{r}"
            drop(run, next((m for m in (f"{run}/result.json", f"{run}/run.json") if os.path.exists(m)), run), f"{run}/lock")
        if not names(f"{d}/runs"):
            drop(d, f"{d}/index.json", f"{d}/lock")
    for e in names(f"{home}/envs"):
        if not e.endswith(".lock"):
            drop(f"{home}/envs/{e}", f"{home}/envs/{e}/ok", f"{home}/envs/{e}.lock")
    for t in names(f"{home}/tmp"):
        if old(f"{home}/tmp/{t}"):
            shutil.rmtree(f"{home}/tmp/{t}", ignore_errors=True)


def on_mini_sync(h, home):
    os.makedirs(home, exist_ok=True)
    tools = f"{home}/bin/{h['version']}"
    if not os.path.isdir(tools):
        new = f"{tools}.{h['run']}"
        os.makedirs(new)
        for name, text in h["tools"].items():
            with open(f"{new}/{name}", "w") as f:
                f.write(text)
            os.chmod(f"{new}/{name}", 0o755)
        try:
            os.rename(new, tools)
        except OSError:  # another session just did it
            shutil.rmtree(new)
    clean(home)
    proj = f"{home}/projects/{h['project']}"
    base, run = f"{proj}/base", f"{proj}/runs/{h['run']}"
    os.makedirs(base, exist_ok=True)
    held = lock(f"{proj}/lock", 600)
    if not held:
        return reply({"refuse": "another session has been copying this project for 10 minutes"})
    index = read_json(f"{proj}/index.json") if os.path.exists(f"{proj}/index.json") else {}
    need = [i for i, (rel, size, mode, tag) in enumerate(h["files"]) if index.get(rel) != [tag, mode] or not os.path.isfile(f"{base}/{rel}")]
    disk, size = shutil.disk_usage(home).free, sum(h["files"][i][1] for i in need)
    if disk - size < h["min_disk"]:
        return reply({"refuse": f"the Mini has {disk / 1e9:.0f} GB of disk free and this sends {size / 1e9:.1f} GB; {h['min_disk'] / 1e9:.0f} GB must stay free"})
    reply({"need": need})
    for i in need:
        rel, left, mode, tag = h["files"][i]
        clear_way(f"{base}/{rel}")
        with open(f"{proj}/part", "wb") as f:
            while left:
                signal.alarm(60)  # a laptop that vanished must not keep the project locked
                step = min(left, 1 << 20)
                if not copy_bytes(sys.stdin.buffer, f, step):
                    return  # it changed its mind or is gone
                left -= step
        os.chmod(f"{proj}/part", mode)
        os.replace(f"{proj}/part", f"{base}/{rel}")
        index[rel] = [tag, mode]
    signal.alarm(0)
    tree, clone, sigs = f"{run}/tree/{h['name']}", ctypes.CDLL(None).clonefile, {}
    os.makedirs(f"{tree}/{h['cwd']}")
    for rel, *_ in h["files"]:
        src, dst = f"{base}/{rel}", f"{tree}/{rel}"
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if clone(os.fsencode(src), os.fsencode(dst), 0):
            shutil.copy2(src, dst)
        sigs[rel] = sig(dst)
    write_json(f"{run}/files.json", sigs)
    write_json(f"{proj}/index.json", index)
    reply({"ok": True})


def python_env(h, home, top, folder, env, watch):
    """(folder of the environment, what it was built from), or (None, why not)."""
    d = folder
    while True:
        have = [f for f in ("uv.lock", "pyproject.toml", "requirements.txt") if os.path.isfile(f"{d}/{f}")]
        if "pyproject.toml" in have:
            with open(f"{d}/pyproject.toml") as f:
                if not re.search(r"^\[project\]", f.read(), re.M):  # only settings for tools
                    have = [f for f in have if f == "requirements.txt"]
        if have or d == top:
            break
        d = os.path.dirname(d)
    if not have:
        return os.path.join(os.path.expanduser("~"), ".pyenv/versions/dev"), "the Mini's `dev` environment"
    digest = hashlib.sha256(f"{h['python']}".encode())
    for f in sorted(os.listdir(d)):
        if f in ("uv.lock", "pyproject.toml", ".python-version") or re.fullmatch(r".*requirements.*\.txt", f):
            with open(f"{d}/{f}", "rb") as g:
                digest.update(f.encode() + b"\0" + g.read())
    made, uv = f"{home}/envs/{digest.hexdigest()[:16]}", shutil.which("uv", path=env["PATH"])
    if not uv:
        return None, "uv is not on the Mini"
    os.makedirs(f"{home}/envs", exist_ok=True)
    held = lock(made + ".lock", 1800, watch.alive)
    if not held:
        return None, "another run has been building this Python environment for 30 minutes"
    source = "uv.lock" if "uv.lock" in have else " and ".join(have)
    if not os.path.exists(f"{made}/ok"):
        say(f"building the Python environment on the Mini from {source} (kept for next time)")
        shutil.rmtree(made, ignore_errors=True)
        python = ["--python", h["python"]] if h["python"] else []
        if source == "uv.lock":
            steps = [[uv, "sync", "-q", "--frozen", "--no-install-project", *python]]
        else:
            steps = [[uv, "venv", "-q", *python, made],
                     [uv, "pip", "install", "-q", "--python", f"{made}/bin/python", *(x for f in have for x in ("-r", f))]]
        for step in steps:
            if watch(step, dict(env, UV_PROJECT_ENVIRONMENT=made), d):
                return None, f"could not build the Python environment from {source} (uv's message is above)"
            if watch.gone:
                return None, "stopped"
    with open(f"{made}/ok", "w"):
        pass
    held.close()
    return made, source


class Watch:
    """Runs one command at a time, and stops it when the laptop goes quiet or this process is told to stop."""

    def __init__(self, run):
        self.beat, self.gone, self.run = time.monotonic(), False, run
        for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            signal.signal(s, self.stop)
        threading.Thread(target=self.listen, daemon=True).start()

    def stop(self, *_):
        self.gone = True

    def listen(self):
        while True:
            got = sys.stdin.buffer.read1(4096)
            if not got:
                self.gone = True
                return
            self.beat = time.monotonic()
            if b"g" in got:
                open(f"{self.run}/go", "w").close()

    def alive(self):
        self.gone = self.gone or time.monotonic() - self.beat > LOST
        return not self.gone

    def __call__(self, cmd, env, cwd):
        """Its exit code; None when it was stopped. SIGTERM lets job clean up its own children first."""
        proc, told = subprocess.Popen(cmd, env=env, cwd=cwd, stdin=subprocess.DEVNULL, start_new_session=True), False
        while self.alive():
            if not told and os.path.exists(f"{self.run}/granted"):
                told = True
                sys.stderr.buffer.write(GRANTED)
                sys.stderr.buffer.flush()
            try:
                return proc.wait(0.1)
            except subprocess.TimeoutExpired:
                pass
        proc.terminate()
        try:
            proc.wait(15)
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        proc.wait()


def pool_env(home):
    return {"JOB_DIR": f"{home}/pool", "JOB_POOL_CORES": str(CORES), "JOB_POOL_GB": str(POOL_GB), "JOB_ON_MINI": "1"}


def on_mini_run(h, home):
    global LOST
    LOST = h["lost"]
    run = f"{home}/projects/{h['project']}/runs/{h['run']}"
    watch = Watch(run)
    held, tmp = lock(f"{run}/lock"), f"{home}/tmp/{h['run']}"  # held until this process ends
    write_json(f"{run}/run.json", {"pid": os.getpid()})
    os.makedirs(tmp, exist_ok=True)  # short: Python's multiprocessing puts sockets here, whose paths may have 104 letters
    top, tools = f"{run}/tree/{h['name']}", f"{home}/bin/{h['version']}"
    folder = os.path.normpath(f"{top}/{h['cwd']}")
    env = {k: os.environ[k] for k in ("HOME", "USER", "LOGNAME", "SHELL") if k in os.environ}
    env.update({
        "LANG": "en_US.UTF-8", "TMPDIR": tmp, "PATH": f"{tools}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        "PYTHONUNBUFFERED": "1", "XDG_CACHE_HOME": f"{home}/cache", "MPLCONFIGDIR": f"{home}/cache/matplotlib",
        "UV_CACHE_DIR": f"{home}/uv/cache", "UV_PYTHON_INSTALL_DIR": f"{home}/uv/python", "UV_PYTHON_INSTALL_BIN": "0",
        "JOB_SESSION": h["session"] or "", "JOB_FOLDER": h["folder"], **pool_env(home)})
    made, source = python_env(h, home, top, folder, env, watch)
    out = {"env": source}
    if made is None:
        out.update({"exit": REFUSED, "refused": source})
    else:
        env.update({"PATH": f"{made}/bin:{env['PATH']}", "VIRTUAL_ENV": made})
        if made.startswith(home):  # ours: `uv run` uses it as it is, and the project itself is importable
            src = next((s for s in (f"{folder}/src", f"{top}/src") if os.path.isdir(s)), top)
            env.update({"UV_PROJECT_ENVIRONMENT": made, "UV_NO_SYNC": "1", "PYTHONPATH": src})
        size = ["--cores", str(h["cores"])] + (["--gb", f"{h['gb']:g}"] if h["gb"] else [])
        cmd = map_cmd(h["cmd"], h["root"], top, f"{made}/bin")
        out["exit"] = watch(["/usr/bin/python3", f"{tools}/job", *size, "--", "/bin/sh", "-c", GATE, run, *cmd], env, folder)
    if watch.gone:
        out = {"env": source, "exit": 143, "stopped": True}
    shutil.rmtree(tmp, ignore_errors=True)
    write_json(f"{run}/result.json", out)
    os._exit(out["exit"])  # not sys.exit: the listening thread may be blocked on stdin


def on_mini_back(h, home):
    """How the run ended and, unless only_stop, every file CMD created or changed. Stops the run if it still goes."""
    run = f"{home}/projects/{h['project']}/runs/{h['run']}"
    top = f"{run}/tree/{h['name']}"
    held = lock(f"{run}/lock")
    if not held:
        os.kill(read_json(f"{run}/run.json")["pid"], signal.SIGTERM)
        held = lock(f"{run}/lock", 25)
        if not held:
            return reply({"still": True})
    out = read_json(f"{run}/result.json") if os.path.exists(f"{run}/result.json") else {"exit": 143, "stopped": True}
    log = f"{home}/pool/runs.jsonl"
    if os.path.exists(log):
        with open(log) as f:
            out["row"] = next((r for r in map(json.loads, reversed(f.readlines())) if f"/{h['run']}/" in r["cwd"]), None)
    if h["only_stop"] or out.get("stopped") or out.get("refused"):
        return reply(out)
    sent, there, files = read_json(f"{run}/files.json"), set(), []
    for d, dirs, names in os.walk(top):
        dirs[:] = [x for x in dirs if x != ".git"]
        for n in names:
            path = f"{d}/{n}"
            rel = os.path.relpath(path, top)
            there.add(rel)
            if n == ".git" or not os.path.isfile(path) or not os.path.realpath(path).startswith(os.path.realpath(top) + "/"):
                continue
            asked = any(b == "." or rel == b or rel.startswith(b + "/") for b in h["back"])
            if asked or sent.get(rel) != sig(path) and not JUNK & set(rel.split("/")):
                s = os.stat(path)
                files.append([rel, s.st_size, s.st_mode & 0o777])
    out.update({"files": files, "deleted": len(set(sent) - there), "missing": [b for b in h["back"] if not os.path.exists(f"{top}/{b}")]})
    reply(out)
    for rel, size, _ in files:
        with open(f"{top}/{rel}", "rb") as f:
            if not copy_bytes(f, sys.stdout.buffer, size):
                sys.exit(f"{rel} shrank while it was being sent back")
    sys.stdout.buffer.flush()


def on_mini_status(h, home):
    jobs = sorted((f"{home}/bin/{v}/job" for v in os.listdir(f"{home}/bin")), key=os.path.getmtime) if os.path.isdir(f"{home}/bin") else []
    facts = {"machine": "mini", "cores": CORES, "cores_held": 0, "gb": POOL_GB, "gb_booked": 0, "free_percent": None, "jobs": []}
    if jobs:
        r = subprocess.run(["/usr/bin/python3", jobs[-1], "--status", "--json"], env=dict(os.environ, **pool_env(home)), stdout=subprocess.PIPE, check=True)
        facts = json.loads(r.stdout)["machines"][0]
    reply(dict(facts, machine="mini", reachable=True, disk_free_gb=round(shutil.disk_usage(os.path.expanduser("~")).free / 1e9)))


# ---- on the laptop ----

class Stop(Exception):
    """A signal told us to stop."""


class Refuse(Exception):
    """This job can't go to the Mini; the text says why."""

    def __init__(self, text, code=REFUSED):
        super().__init__(text)
        self.code = code


class LaptopFirst(Exception):
    """--auto: the laptop granted its places before the Mini did."""


class Here:
    """--auto's place in the laptop's queues, held by a small child so that waiting there and on the Mini can go on together."""

    def __init__(self, job, k, booked):
        self.got, owner = None, os.getpid()
        self.out, w = os.pipe()
        r, self.ctl = os.pipe()
        self.pid = os.fork()
        if self.pid:
            os.close(w)
            os.close(r)
            return
        try:
            for s in (signal.SIGTERM, signal.SIGHUP):
                signal.signal(s, signal.SIG_DFL)
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            os.close(self.ctl)
            os.close(self.out)
            threading.Thread(target=lambda: (os.read(r, 1), os._exit(0)), daemon=True).start()  # the parent is gone
            held = job.memory().take(booked, owner=owner, quiet=True)
            taken = job.take_cores(k, False, owner=owner, quiet=True)
            os.write(w, b"%d\n" % len(taken))
            while held:
                signal.pause()
        finally:
            os._exit(1)

    def ready(self, wait=0):
        """Cores granted, or None. wait=None blocks."""
        if self.got is None and select.select([self.out], [], [], wait)[0]:
            text = os.read(self.out, 16)
            if not text:
                raise RuntimeError("job: the process queueing on the laptop died")
            self.got = int(text)
        return self.got

    def cancel(self):
        if self.pid:
            os.kill(self.pid, signal.SIGKILL)
            os.waitpid(self.pid, 0)
            self.pid = 0


class Remote:
    """One agent on the Mini. ssh gets its own session, so Ctrl-C reaches only us, and its stdin closes when we die."""

    def __init__(self, header, stdout=subprocess.PIPE, stderr=None, wait=8, compress=False):
        ssh = ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={wait}", "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3",
               "-o", f"Compression={'yes' if compress else 'no'}", os.environ.get("JOB_MINI") or "petermacmini@petermacmini", BOOT]
        fake = os.environ.get("JOB_TEST_MINI")  # the selftest's: a home folder on this machine
        self.p = subprocess.Popen(["sh", "-c", BOOT] if fake else ssh, env=os.environ | {"HOME": fake} if fake else None,
                                  stdin=subprocess.PIPE, stdout=stdout, stderr=stderr, start_new_session=True)
        with open(os.path.realpath(__file__), "rb") as f:
            source = f.read()
        self.send(b"%d\n" % len(source) + source + json.dumps(header).encode() + b"\n")

    def send(self, data):
        try:
            self.p.stdin.write(data)
            self.p.stdin.flush()
            return True
        except (BrokenPipeError, ValueError):  # the exit code will say why
            return False

    def close(self):
        try:
            self.p.stdin.close()
        except BrokenPipeError:
            pass

    def answer(self):
        """The next reply, or None when there is none: the exit code then says whether ssh (255) or the agent failed."""
        line = self.p.stdout.readline()
        if line.endswith(b"\n"):
            return json.loads(line)
        self.close()
        self.p.wait()

    def end(self):
        self.close()
        if self.p.poll() is None:
            self.p.kill()
            self.p.wait()


class Upload:
    """The write side of copy_bytes. A dead connection shows as the answer that never comes."""

    def __init__(self, remote, here):
        self.remote, self.here = remote, here

    def write(self, data):
        if self.here and self.here.ready():
            raise LaptopFirst
        self.remote.send(data)


def collect(root, sends, git):
    """({rel: signature}, [(rel, mode)...], names left out, linked folders skipped) of what goes to the Mini."""
    names = []
    if git:
        r = subprocess.run(["git", "-C", root, "ls-files", "-z", "-co", "--exclude-standard"], capture_output=True)
        if r.returncode:
            raise Refuse(f"git could not list this project's files: {r.stderr.decode().strip()}")
        names = [os.fsdecode(n) for n in r.stdout.split(b"\0") if n]
    for s in sends:
        path = os.path.join(root, s)
        if not os.path.exists(path):
            raise Refuse(f"--send {s}: no such file or folder")
        if os.path.isfile(path):
            names.append(s)
        for d, dirs, files in os.walk(path):
            here = os.path.relpath(d, root)
            for x in [x for x in dirs if secret(x) or x in JUNK or os.path.islink(f"{d}/{x}")]:
                dirs.remove(x)
                files.append(x)  # judged below, by name
            names += [os.path.normpath(f"{here}/{f}") for f in files]
    seen, files, left, links = {}, [], [], []
    for rel in dict.fromkeys(names):
        path, parts = f"{root}/{rel}", rel.split("/")
        if ".git" in parts or JUNK & set(parts) or re.search(re.escape(ASIDE) + r"\d{4}-\d{6}-\w{4}$", rel) or not os.path.lexists(path):
            continue
        real = os.path.realpath(path)
        if secret(rel) or private(real) or os.path.islink(path) and secret(os.path.basename(real)):
            left.append(rel)
        elif os.path.isfile(path):
            seen[rel] = sig(path)
            files.append((rel, os.stat(path).st_mode & 0o777))
        else:
            links.append(rel)
    return seen, files, left, links


def place(root, rel, stage, seen, run):
    """Put one file from the Mini into the project: 'wrote', 'same', or the name it was saved under beside the laptop's."""
    dst = os.path.realpath(os.path.join(root, rel))
    if os.path.isabs(rel) or {"..", ".git"} & set(rel.split("/")) or private(dst):
        raise OSError("not a place results may go")
    now = sig(dst) if os.path.isfile(dst) else None
    if now and filecmp.cmp(stage, dst, shallow=False):
        return "same"
    ours = now == seen[rel] if rel in seen else not os.path.lexists(dst)
    target = dst if ours else dst + ASIDE + run
    os.makedirs(os.path.dirname(target), exist_ok=True)
    part = f"{target}.part-{run}"
    try:
        os.replace(stage, part)
    except OSError:  # another disk
        shutil.copy2(stage, part)
    os.replace(part, target)
    return "wrote" if ours else os.path.relpath(target, os.path.realpath(root))


def some(names):
    return ", ".join(names[:6]) + (f" and {len(names) - 6} more" if len(names) > 6 else "")


def parse(opts):
    o, opts = {"--cores": 1, "--gb": None, "--send": [], "--back": [], "--big": False}, list(opts)
    while opts:
        k = opts.pop(0)
        if k in ("--mini", "--auto"):
            continue
        if k == "--big":
            o[k] = True
        elif k in o and opts:
            v = opts.pop(0)
            try:
                o[k] = o[k] + [v] if k in ("--send", "--back") else (int if k == "--cores" else float)(v)
            except ValueError:
                raise Refuse(f"{k} needs a number")
        else:
            raise Refuse(f"{k} does not go with --mini or --auto, or needs a value (job --help)")
    return o


def main(job, opts, cmd):
    def stop(s, _):
        raise Stop(s)
    here = None
    try:
        o = parse(opts)
        if not cmd:
            raise Refuse("no command after --")
        if "--auto" not in opts:
            for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
                signal.signal(s, stop)
            return mini(job, o, cmd, None, "--mini asked for it")
        k, gb, top = o["--cores"], o["--gb"], job.memory().size
        if os.environ.get("JOB_GB") or os.environ.get("JOB_CORES"):  # inside another job: that one's limits, that one's machine
            sys.argv[1:] = ["--cores", str(k), *(["--gb", f"{gb:g}"] if gb else []), "--", *cmd]
            return job.main()
        if gb is not None and not 0 < gb <= top:
            raise Refuse(f"--gb must be above 0 and at most {top}")
        booked, t0, start = job.to_book(k, gb, top), time.time(), time.strftime("%Y-%m-%d %H:%M")
        places = job.memory().take(booked, now=True)
        taken = places and job.take_cores(k, False, now=True)
        granted, why = len(taken or []), "it has room now"
        if not taken:
            for f in places or []:
                f.close()
            here = Here(job, k, booked)
            for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
                signal.signal(s, stop)
            try:
                return mini(job, o, cmd, here, "the laptop is full")
            except LaptopFirst:
                why = "it had room before the Mini did"
            except Refuse as e:
                why = str(e)
                if here.ready() is None:
                    say(f"waiting for room on the laptop, not the Mini: {why}")
            granted = here.ready(None)
        env = os.environ | {"JOB_CORES": str(granted), "JOB_GB": f"{gb or min(job.DEFAULT_GB, top):g}"}
        row = {"start": start, "cwd": os.getcwd(), "cmd": " ".join(cmd)[:300], "cores": granted, "gb": float(env["JOB_GB"]),
               "booked_gb": booked, "waited_s": round(time.time() - t0)}
        return job.run(cmd, env, False, row["gb"], booked, job.STRETCH if gb else 1, row, why=why)
    except Refuse as e:
        say(f"not run: {e}")
        return e.code
    except Stop as e:
        return 128 + e.args[0]
    finally:
        if here:
            here.cancel()


def mini(job, o, cmd, here, why):
    """Run it on the Mini and return the exit code. With `here` (--auto), raise LaptopFirst if the laptop grants first."""
    k, gb = o["--cores"], o["--gb"]
    if not 1 <= k <= CORES:
        raise Refuse(f"--cores {k}: the Mini's jobs share {CORES} cores")
    if gb is not None and not 0 < gb <= POOL_GB:
        raise Refuse(f"--gb {gb:g}: the Mini's jobs share {POOL_GB} GB (more pushes it into swap and slows its scheduled jobs)")
    if runs_claude(cmd):
        raise Refuse("claude can't run on the Mini this way: its login does not work over ssh")
    cwd, home = os.path.realpath(os.getcwd()), os.path.realpath(os.path.expanduser("~"))
    r = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    root = os.path.realpath(r.stdout.strip()) if r.returncode == 0 else cwd
    git = r.returncode == 0 and not (home + "/").startswith(root + "/")
    root = root if git else cwd
    if (home + "/").startswith(root + "/"):
        raise Refuse("run it from a project folder, not your home folder")

    def inside(flag, p):
        for path in (os.path.normpath(os.path.join(cwd, os.path.expanduser(p))), os.path.realpath(os.path.expanduser(p))):
            if (path + "/").startswith(root + "/"):
                return os.path.relpath(path, root)
        raise Refuse(f"{flag} {p} is outside the project {root}")
    sends, back = [inside("--send", p) for p in o["--send"]], [inside("--back", p) for p in o["--back"]]
    shown = [a.replace(os.getcwd(), cwd) for a in cmd]
    bad = outside(shown, root, cwd)
    if bad:
        raise Refuse(f"{bad} is a laptop path outside the project, so it is not on the Mini. Put it in {root} (and --send it if git ignores it)")
    seen, files, left, links = collect(root, sends, git)
    total = sum(s[0] for s in seen.values())
    if total > MAX_SEND and not o["--big"]:
        raise Refuse(f"the project is {total / 1e9:.1f} GB to send, over {MAX_SEND / 1e9:.0f} GB (--big allows it)")
    if left:
        say(f"left out, never sent (the name looks like a secret): {some(left)}")
    if links:
        say(f"left out, linked folders or not files: {some(links)}")
    folder, tools = os.path.dirname(os.path.realpath(__file__)), {}
    for n in ("job", "job_mini.py"):
        with open(f"{folder}/{n}") as f:
            tools[n] = f.read()
    tools["claude"] = "#!/bin/sh\necho 'job: claude can not run on the Mini this way: its login does not work over ssh' >&2\nexit 120\n"
    python = None
    for v in ("venv", ".venv"):
        if os.path.isfile(f"{root}/{v}/pyvenv.cfg"):
            with open(f"{root}/{v}/pyvenv.cfg") as f:
                m = re.search(r"^version(?:_info)?\s*=\s*(\d+\.\d+)", f.read(), re.M)
            python = m[1] if m else python
    run, name = time.strftime("%m%d-%H%M%S-") + os.urandom(2).hex(), os.path.basename(root)
    ids = {"run": run, "name": name, "cwd": os.path.relpath(cwd, root), "version": hashlib.sha256(json.dumps(tools).encode()).hexdigest()[:12],
           "project": re.sub(r"[^\w.-]", "_", name)[:30] + "-" + hashlib.sha256(root.encode()).hexdigest()[:8]}

    # 1. Copy what changed.
    r = Remote({"do": "sync", "tools": tools, "min_disk": float(os.environ.get("JOB_TEST_DISK") or MIN_DISK),
                "files": [[rel, seen[rel][0], mode, seen[rel]] for rel, mode in files], **ids}, compress=True, wait=4 if here else 8)
    try:
        a = r.answer()
        if a and "need" in a:
            need = [files[i][0] for i in a["need"]]
            size = sum(seen[n][0] for n in need)
            if here and size > AUTO_SEND:
                raise Refuse(f"{size / 1e6:.0f} MB would have to be sent to the Mini first, over --auto's {AUTO_SEND / 1e6:.0f}")
            say(f"sending {len(need)} of {len(files)} files, {size / 1e6:.1f} of {total / 1e6:.1f} MB, to the Mini" + (" (it has the rest)" if len(need) < len(files) else ""))
            for rel in need:
                with open(f"{root}/{rel}", "rb") as f:
                    if not copy_bytes(f, Upload(r, here), seen[rel][0]):
                        raise Refuse(f"{rel} got shorter while it was being sent; run it again")
            a = r.answer()
        if a is None:
            if r.p.returncode == 255:
                raise Refuse("the Mini is unreachable" + ("" if here else ". Nothing ran, here or there"), UNREACHABLE)
            raise Refuse("the copy to the Mini failed (its message is above)")
        if "refuse" in a:
            raise Refuse(a["refuse"])
    finally:
        r.end()

    # 2. Queue there, and run it once granted.
    start, limit = time.strftime("%Y-%m-%d %H:%M"), gb or min(job.DEFAULT_GB, POOL_GB)
    r = Remote({"do": "run", "cmd": shown, "root": root, "cores": k, "gb": gb, "python": python, "lost": LOST, "folder": os.getcwd(),
                "session": job.session_tag(os.environ), **ids}, stdout=None, stderr=subprocess.PIPE)
    tail, granted, over = bytearray(), threading.Event(), threading.Event()

    def pump():
        while True:
            chunk = r.p.stderr.read1(65536) if granted.is_set() else r.p.stderr.readline()
            if not chunk:
                return
            if chunk == GRANTED:
                granted.set()
            elif not over.is_set():
                sys.stderr.buffer.write(chunk)
                sys.stderr.flush()
                tail.extend(chunk)
                del tail[:-65536]

    def beat():
        while not over.wait(BEAT) and r.send(b"."):
            pass
    pumping = threading.Thread(target=pump, daemon=True)
    pumping.start()
    threading.Thread(target=beat, daemon=True).start()
    stopped, t0, waiting = None, time.time(), False
    try:
        while not granted.wait(0.1) and r.p.poll() is None:
            if here and here.ready():
                over.set()
                r.close()  # which takes it out of the Mini's queue
                raise LaptopFirst
            if not waiting and time.time() - t0 > 4 and b"building the Python" not in tail:
                waiting = True
                say(f"waiting for {k} core{'s' * (k > 1)} and memory on {'either machine' if here else 'the Mini'} (job --status)")
        if granted.is_set():
            if here:
                here.cancel()
            say(f"running on the Mini ({k} core{'s' * (k > 1)}, {limit:g} GB): {why}")
            r.send(b"g")
        elif here:
            pumping.join(3)
            raise Refuse("the connection to the Mini dropped" if r.p.returncode == 255 else "the Mini could not prepare it (its message is above)")
        r.p.wait()
    except Stop as e:
        stopped = e
        for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            signal.signal(s, signal.SIG_IGN)
        say("stopping it on the Mini")
        r.close()
        try:
            r.p.wait(25)
        except subprocess.TimeoutExpired:
            pass
    over.set()
    pumping.join(3)
    r.end()

    # 3. Ask how it ended and fetch what it wrote. After a dropped connection this also stops it.
    where = f"~/mini_jobs/projects/{ids['project']}/runs/{run}/tree"
    row = {"start": start, "cwd": os.getcwd(), "cmd": " ".join(cmd)[:300], "cores": k, "gb": limit,
           "booked_gb": None, "waited_s": None, "ran_s": None, "peak_gb": None, "exit": CUT, "killed": None, "machine": "mini"}
    out, got, failed, wrote, same, beside = None, None, [], 0, 0, []
    stage = os.path.join(job.DIR, "mini", run)
    os.makedirs(stage, exist_ok=True)
    try:
        for _ in range(1 if stopped else 2):
            r = Remote({"do": "back", "back": back, "only_stop": bool(stopped), **ids}, compress=True)
            try:
                out = r.answer() or out
                if r.p.returncode is not None:
                    continue
                got = []
                for i, (rel, size, mode) in enumerate(out.get("files", [])):
                    with open(f"{stage}/{i}", "wb") as f:
                        if not copy_bytes(r.p.stdout, f, size):
                            got = None
                            break
                    os.chmod(f"{stage}/{i}", mode)
                    got.append(rel)
            finally:
                r.end()
            if got is not None:
                break
        for i, rel in enumerate(got or []):
            try:
                how = place(root, rel, f"{stage}/{i}", seen, run)
                wrote += how == "wrote"
                same += how == "same"
                beside += [how] if how not in ("wrote", "same") else []
            except OSError as e:
                failed.append(f"{rel} ({e.strerror or e})")
    except Stop as e:
        stopped = e
        say("interrupted while fetching results")
    finally:
        shutil.rmtree(stage, ignore_errors=True)
        if out:
            row |= {k: v for k, v in (out.get("row") or {}).items() if k in ("booked_gb", "waited_s", "ran_s", "peak_gb", "killed")}
            row["exit"] = CUT if out.get("stopped") else out.get("exit", CUT)
        if stopped:
            row["exit"] = 128 + stopped.args[0]
        job.record(row)
    code = finish(out, got, stopped, r.p.returncode, where, tail, left, wrote, same, beside, failed)
    job.ended("the Mini", row)
    return code


def finish(out, got, stopped, ssh, where, tail, left, wrote, same, beside, failed):
    """Say how a run on the Mini ended, in the order that matters; the exit code."""
    if stopped:
        say(f"nothing is running there now; what it had written is in {where} on the Mini" if out and not out.get("still") else
            f"could not confirm it stopped; the Mini stops it by itself within {LOST:.0f} seconds")
        return 128 + stopped.args[0]
    if out is None and ssh != 255:
        say(f"the Mini could not hand back the results (its message is above); they are in {where}")
        return NOT_BACK
    if out is None or out.get("still"):
        say(f"lost the connection to the Mini. If the job was still running, it stops by itself within {LOST:.0f} seconds; its files are in {where}")
        return CUT
    if out.get("stopped"):
        say(f"lost the connection to the Mini, and the job was stopped there. What it had written is in {where}")
        return CUT
    if out.get("refused"):
        say(f"not run: {out['refused']}")
        return REFUSED
    if got is None:
        say(f"the job ended (exit {out['exit']}) but the connection dropped twice while its results came back; they are in {where}")
        return NOT_BACK
    m = out["exit"] and re.findall(r"No module named '?([\w.]+)|Cannot find (?:module|package) '([^']+)'", tail.decode(errors="replace"))
    if m:
        mod = m[-1][0] or m[-1][1]
        hidden = [f for f in left if mod.split(".")[-1] in (os.path.splitext(p)[0] for p in f.split("/"))]
        say(f"missing module on the Mini: {mod}. " + (f"{hidden[0]} was left out because of its name" if hidden else
            f"It ran with {out['env']}; " + ("give the project a requirements.txt that names it" if "`dev`" in out["env"] else "add it there") +
            ", or --send it if it is a file git ignores"))
    say(f"{wrote} file{'s' * (wrote != 1)} brought back" + (f", {same} already the same here" if same else "") + (f"; {out['deleted']} it deleted there are kept here" if out["deleted"] else ""))
    if beside:
        say(f"these also exist here and were changed since, or not sent, so yours are untouched and the Mini's are beside them: {some(beside)}")
    failed = failed + [f"{b} (--back: not there)" for b in out["missing"]]
    if failed:
        say(f"did NOT come back: {some(failed)}. The run's files are on the Mini in {where}")
    return out["exit"] or (NOT_BACK if failed else 0)


def status():
    """The Mini's facts for job --status, in at most 6 seconds."""
    r = Remote({"do": "status"}, stderr=subprocess.DEVNULL, wait=3)
    timer = threading.Timer(6, r.p.kill)
    timer.start()
    try:
        return r.answer() or {"machine": "mini", "reachable": False}
    finally:
        timer.cancel()
        r.end()


def selftest(path):
    """The rules, then whole runs against a pretend Mini in a temporary folder. Small: no load on the laptop."""
    import tempfile
    for p in (".git/x", ".env", ".env.local", "a/b.pem", "x.KEY", "id_rsa", "my_credentials.json", "secrets/a", "Token.txt", "oauth.json", ".oauth2.x"):
        assert secret(p), p
    for p in ("src/main.py", "environment.yml", "keys.py", "data/idle.csv", ".gitignore"):
        assert not secret(p), p
    for c in (["claude", "-p"], ["env", "-u", "ANTHROPIC_API_KEY", "claude", "-p", "x"], ["/x/bin/claude"], ["sh", "-c", "cd a && claude -p x"], ["nice", "-n", "5", "claude"]):
        assert runs_claude(c), c
    for c in (["python", "x.py", "--model", "claude"], ["python", "claude.py"], ["sh", "-c", "python claude/run.py"], ["echo", "claude"]):
        assert not runs_claude(c), c
    for a, b in ((".venv/bin/python", "/E/python"), ("/p q/.venv/bin/pytest", "/E/pytest"), ("./venv/bin/python3.12", "/E/python3.12"),
                 ("/p q/.venv/bin/python3.12", "/E/python"), ("/Users/x/.pyenv/versions/dev/bin/python3", "/E/python"), ("/Users/x/.pyenv/shims/ruff", "/E/ruff"),
                 ("/opt/homebrew/bin/python3.13", "/E/python"), ("python3", "python3"), ("/p q/a.csv", "/T/a.csv"), ("--out=/p q/r", "--out=/T/r"),
                 ("/p qr/a", "/p qr/a"), ("/bin/ls", "/bin/ls"), ("cd /p q && .venv/bin/python a.py", "cd /T && /E/python a.py")):
        got = map_cmd([a], "/p q", "/T", "/Users/m/E/bin")[0].replace("/Users/m/E/bin", "/E")
        assert got == b.replace("python3.12", "python"), (a, got)
    with tempfile.TemporaryDirectory() as d:
        d = os.path.realpath(d)
        home, proj, other = f"{d}/mini", f"{d}/proj", f"{d}/other.txt"
        os.makedirs(home)
        os.makedirs(f"{proj}/sub")
        env = {k: v for k, v in os.environ.items() if k not in ("JOB_CORES", "JOB_GB", "JOB_MINI")} | {
            "JOB_DIR": f"{d}/laptop", "JOB_TEST_MINI": home, "JOB_TEST_LOST": "3", "JOB_TEST_DISK": "0",
            "JOB_POOL_CORES": "4", "JOB_POOL_GB": "8", "CLAUDE_CODE_SESSION_ID": "ab12cd34-x"}

        def put(rel, text):
            os.makedirs(os.path.dirname(f"{proj}/{rel}"), exist_ok=True)
            with open(f"{proj}/{rel}", "w") as f:
                f.write(text)

        def get(rel):
            with open(f"{proj}/{rel}") as f:
                return f.read()

        def start(*args, to="--mini", cwd=proj, **more):
            return subprocess.Popen([path, *([to] if to else []), *args], cwd=cwd, env=env | more, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

        def go(*args, **kw):
            p = start(*args, **kw)
            out, err = p.communicate(timeout=60)
            return p.returncode, out, err

        def running(mark):  # the python CMD itself, not job, sh or nice around it
            return len(subprocess.run(["pgrep", "-f", f"^[^ ]*ython[^ ]* -c import time.*{mark}"], capture_output=True).stdout.split())

        def alive(mark):
            return len(subprocess.run(["pgrep", "-f", mark], capture_output=True).stdout.split())

        def until(test, limit=20):
            end = time.time() + limit
            while not test():
                assert time.time() < end, "waited too long"
                time.sleep(0.1)

        def facts():
            r = subprocess.run([path, "--status", "--json"], env=env, capture_output=True, text=True, check=True)
            return json.loads(r.stdout)["machines"]
        put("a.txt", "one\n"); put("b.txt", "b\n"); put(".gitignore", "big/\nout/\n"); put(".env", "X=1"); put("api_token.txt", "s")
        put("big/data.csv", "1,2\n"); put("big/my.key", "s"); put("out/old.csv", "mine\n")
        with open(other, "w") as f:
            f.write("x")
        subprocess.run(["git", "init", "-q", proj], check=True)
        # Refusals, each before anything is sent.
        for args, why in ((("--cores", "9", "--", "true"), "share 8 cores"), (("--gb", "10", "--", "true"), "share 9 GB"), (("--", "claude", "-p"), "login"),
                          (("--", "cat", other), "outside the project"), (("--send", other, "--", "true"), "outside the project"),
                          (("--send", "nope", "--", "true"), "no such file"), (("--bg", "--", "true"), "does not go with")):
            code, _, err = go(*args)
            assert code == REFUSED and why in err, (args, code, err)
        assert not os.listdir(home)
        code, _, err = go("--", "true", JOB_TEST_DISK="9e18")
        assert code == REFUSED and "of disk free" in err, err
        # What arrives: git's files and --send, never the secrets. Exit code, output, the folder it runs in, the first and last lines.
        code, out, err = go("--send", "../big", "--", "sh", "-c", f"cd ..; find . -type f | sort; pwd; cat {proj}/a.txt; exit 7", cwd=f"{proj}/sub")
        assert code == 7 and out.split("\n")[:4] == ["./.gitignore", "./a.txt", "./b.txt", "./big/data.csv"], (code, out, err)
        assert out.endswith("/tree/proj\none\n") and all(x in err for x in ("api_token.txt", ".env", "big/my.key", "sending 4 of 4")), (out, err)
        assert "running on the Mini (1 core, 4 GB): --mini asked" in err and "job: ran on the Mini: " in err.split("\n")[-2], err
        # Only what changed is sent. New and changed files come back; a file the laptop changed or never sent is kept, deletions too.
        put("a.txt", "two\n")
        script = "touch started; n=0; while [ $n -lt 15 ]; do n=$((n+1)); sleep 0.1; done; cat a.txt; echo new > sub/new.txt; echo mini > a.txt; echo mini > b.txt; mkdir -p out sub; " \
                 "echo mini > out/old.csv; mkdir __pycache__; echo x > __pycache__/x; rm .gitignore started"
        p = start("--", "sh", "-c", "mkdir -p sub; " + script)
        until(lambda: any("started" in f for _, _, f in os.walk(home)))
        put("a.txt", "mine now\n")
        out, err = p.communicate(timeout=60)
        assert p.returncode == 0 and out == "two\n" and "sending 1 of 3" in err, (p.returncode, out, err)
        assert (get("a.txt"), get("b.txt"), get("sub/new.txt"), get("out/old.csv")) == ("mine now\n", "mini\n", "new\n", "mine\n"), err
        extra = sorted(f for _, _, fs in os.walk(proj) for f in fs if ASIDE in f)
        assert len(extra) == 2 and extra[0].startswith("a.txt") and extra[1].startswith("old.csv") and all(x in err for x in extra), (extra, err)
        assert os.path.exists(f"{proj}/.gitignore") and "1 it deleted" in err and not os.path.exists(f"{proj}/__pycache__"), err
        # --back fetches what would be skipped, and a missing one is an error. The .mini- files are not sent.
        code, _, err = go("--back", "__pycache__", "--back", "nope", "--", "sh", "-c", "mkdir __pycache__; echo x > __pycache__/x")
        assert code == NOT_BACK and get("__pycache__/x") == "x\n" and "nope (--back" in err and "of 4 files" in err, (code, err)
        # A missing module and a claude inside a script each end in plain words.
        code, _, err = go("--", "python3", "-c", "import zzz_nothing")
        assert code == 1 and "missing module on the Mini: zzz_nothing" in err, err
        code, _, err = go("--", "sh", "-c", "c=claude; $c -p")
        assert code == 120 and "login" in err, (code, err)
        # Over its memory: killed there, with the reason here. Two at once each get their own folder.
        code, _, err = go("--gb", "0.2", "--", "python3", "-c", "import time; x=b'1'*500_000_000; time.sleep(20)")
        assert code == 137 and "over its 0.3 GB limit" in err, (code, err)
        two = [start("--", "sh", "-c", f"echo {i} > mine{i}; sleep 1; ls | grep mine") for i in "12"]
        assert [p.communicate(timeout=60)[0] for p in two] == ["mine1\n", "mine2\n"] and get("mine1") + get("mine2") == "1\n2\n"
        # Told to stop, killed outright, or gone quiet: nothing is left running on the Mini.
        mark = f"minitest{os.getpid()}"
        nap = "import time; time.sleep(60)"
        for i, (sign, code) in enumerate(((signal.SIGINT, 130), (signal.SIGTERM, 143), (signal.SIGKILL, -9), (signal.SIGSTOP, CUT))):
            p = start("--", "python3", "-c", nap, f"{mark}x{i}")
            until(lambda: running(f"{mark}x{i}"))
            if i == 0:
                mine = facts()[1]["jobs"]
                assert [(j["session"], j["folder"], j["cores"]) for j in mine] == [("#ab12", proj, 1)], mine
            p.send_signal(sign)
            until(lambda: alive(f"{mark}x{i}") == (sign == signal.SIGSTOP))
            if sign == signal.SIGSTOP:
                p.send_signal(signal.SIGCONT)
            err = p.communicate(timeout=30)[1]
            assert p.returncode == code, (sign, p.returncode, err)
            assert i > 1 or "nothing is running there now" in err, err
        with open(f"{d}/laptop/runs.jsonl") as f:
            rows = [json.loads(line) for line in f]
        assert all(r["machine"] == "mini" for r in rows) and [r["exit"] for r in rows][-3:] == [130, 143, CUT], rows

        # Where --auto goes. The laptop has 4 cores here and the Mini 8.
        def auto(*args, **kw):
            code, out, err = go("--cores", "3", *args, "--", "sh", "-c", "echo $JOB_POOL_CORES", to="--auto", **kw)
            assert code == 0, err
            return out.strip(), err

        def fill(to, cores):
            p = start("--cores", cores, "--", "python3", "-c", nap, mark + "fill", to=to)
            until(lambda: facts()[to == "--mini"]["cores_held"] == int(cores))
            return p
        where, err = auto()
        assert where == "4" and "running on the laptop (3 cores, 4 GB): it has room now" in err and "ran on the laptop" in err, err
        full = fill(None, "4")
        where, err = auto()
        assert where == "8" and "running on the Mini (3 cores, 4 GB): the laptop is full" in err, err
        for kw, why in (({"JOB_TEST_AUTO_SEND": "1"}, "would have to be sent"), ({"JOB_TEST_MINI": "", "JOB_MINI": "nobody@localhost.invalid"}, "the Mini is unreachable")):
            put("c.txt", why)
            p = start("--", "sh", "-c", "echo $JOB_POOL_CORES", to="--auto", **kw)
            time.sleep(2)
            assert p.poll() is None
            full.terminate()
            out, err = p.communicate(timeout=30)
            assert p.returncode == 0 and out == "4\n" and re.search("running on the laptop.*" + why, err), err
            full.wait()
            full = fill(None, "4")
        for first in (0, 1):  # both full: whichever frees first, and the other queue is left
            there = fill("--mini", "8")
            p = start("--cores", "3", "--", "python3", "-c", nap, mark + "both", to="--auto")
            time.sleep(3)
            assert p.poll() is None and not running(mark + "both")
            holders = [full, there]
            holders[first].terminate()
            holders[first].wait()
            until(lambda: running(mark + "both") == 1 and [m["cores_held"] for m in facts()] == [[3, 8], [4, 3]][first])
            holders[1 - first].terminate()
            holders[1 - first].wait()
            until(lambda: [m["cores_held"] for m in facts()] == [[3, 0], [0, 3]][first])
            p.terminate()
            assert p.wait(30) == 143
            until(lambda: not alive(mark + "both"))
            full = first or fill(None, "4")
        # --status names both; an old run folder is removed, a new one kept; the strict flag fails when the Mini is away.
        text = subprocess.run([path, "--status"], env=env, capture_output=True, text=True).stdout
        assert "On the Mini" in text and "of 8 held" in text, text
        off = {"JOB_TEST_MINI": "", "JOB_MINI": "nobody@localhost.invalid"}
        assert "Mini: unreachable" in subprocess.run([path, "--status"], env=env | off, capture_output=True, text=True).stdout
        code, _, err = go("--", "true", **off)
        assert code == UNREACHABLE and "unreachable" in err, (code, err)
        projects = f"{home}/mini_jobs/projects"
        runs = f"{projects}/{os.listdir(projects)[0]}/runs"
        done = sorted(r for r in os.listdir(runs) if os.path.exists(f"{runs}/{r}/result.json"))
        week = time.time() - 8 * 86400
        os.utime(f"{runs}/{done[0]}/result.json", (week, week))
        assert go("--", "true")[0] == 0 and done[0] not in os.listdir(runs) and done[-1] in os.listdir(runs)
