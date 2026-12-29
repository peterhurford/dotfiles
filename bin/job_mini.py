"""job --mini and --auto: run CMD on the Mac Mini, from a copy of the project. bin/job loads this only for those two, --status and --selftest.

The same source runs on both machines: the laptop pipes it over ssh to the Mini's /usr/bin/python3 (3.9), which calls
agent(). One connection each: sync (copy what changed, make a run folder), run (build the Python environment, then
bin/job with the Mini's own pools), back (what CMD wrote). Everything on the Mini is under ~/mini_jobs:

  bin/HASH/                 this file, job, and a `claude` that only says it can't run there
  pool/                     the core and GB locks, and the Mini's runs.jsonl
  projects/NAME-HASH/base/  the last copy of each file sent; runs/ID/tree/NAME is one run's own clone of it
  projects/NAME-HASH.lock   held while a session copies the project or the 7-day cleaning removes it
  uv/ cache/ tmp/           uv's downloads (which make a new environment take about a second), caches, each run's TMPDIR

Every run gets its own Python environment, runs/ID/env, removed when it ends: a shared one would link to another run's copy of
a local package, or keep what another job installed. runs/ID/lock is held by the agent and by job, so a free lock means both are gone.

On the Mini, job starts a gate that says it has its places and waits for the laptop's go before CMD. --auto takes the laptop at once
when it is free; otherwise it queues on both, and the first to grant gets the job while the other place is given up.
AUTO_SEND is the most --auto copies (about 40 seconds at the 13 MB a second measured on Wi-Fi); over it the job stays here.

While CMD runs the laptop writes a byte every BEAT seconds. When they stop for LOST seconds, or the connection
closes, the Mini stops the job, so nothing is left running whatever happens to the laptop.
Guarded by `job --selftest`, which plays the Mini in a temporary home folder on this machine.
"""
import ctypes, fcntl, filecmp, glob, hashlib, json, os, re, select, shutil, signal, subprocess, sys, threading, time

CORES, POOL_GB, MIN_DISK, MAX_SEND, KEEP_DAYS = 8, 9, 15e9, 5e9, 7
AUTO_SEND = float(os.environ.get("JOB_TEST_AUTO_SEND") or 500e6)
LOST = float(os.environ.get("JOB_TEST_LOST") or 45)
BEAT = min(5, LOST / 4)
REFUSED, UNREACHABLE, CUT, NOT_BACK = 120, 121, 122, 123  # exit codes of our own; anything else is CMD's
JUNK = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".DS_Store", ".venv", "venv"}
ASIDE = ".mini-"  # NAME.mini-RUN is the Mini's version of a file the laptop also changed
GRANTED = b"\x1djob granted\n"  # on the run's stderr, once it holds its cores and memory
GATE = ': > "$0/granted"; until [ -e "$0/go" ]; do kill -0 $PPID 2>/dev/null || exit 1; sleep 0.1; done; exec nice -n 10 "$@"'
BOOT = "/usr/bin/python3 -Iuc 'import sys; i=sys.stdin.buffer; exec(compile(i.read(int(i.readline())), \"job_mini\", \"exec\")); agent()'"


def err(data):
    """Straight to stderr, whole. A missing one (2>&-) or one nobody reads must not change what happens to the job."""
    try:
        while data and sys.stderr:
            data = data[os.write(sys.stderr.fileno(), data):]
    except (OSError, ValueError):
        pass


def say(text):
    err(f"job: {text}\n".encode())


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

SECRET_NAMES = {".git", ".netrc", "_netrc", ".pgpass", ".npmrc", ".yarnrc", ".yarnrc.yml", ".pypirc", ".htpasswd", ".my.cnf", ".boto", ".s3cfg", ".aws", ".azure",
                ".gnupg", ".kube", "kubeconfig", ".ssh", ".docker", ".private", ".password-store", "auth.json", ".mcp.json"}
SECRET_ENDS = (".pem", ".key", ".p12", ".pfx", ".p8", ".ppk", ".jks", ".keystore", ".keychain", ".keychain-db", ".kdbx", ".gpg")
SECRET_WORDS = r"credential|secret|token|oauth|passw|passphrase|(api|access|private|deploy|signing|ssh)[-_ .]?key|service[-_ .]?account|\.env(?![a-z])|vault[-_]?pass|(?<![a-z])pwd(?![a-z])|\.tfvars|\.tfstate|"
SECRET_WORDS += r"(?<![a-z])keys?\.(json|txt|ya?ml)$|(?<![a-z])cookies?\.(txt|json|db|sqlite)"


def secret(rel):
    """Never leaves the laptop: any folder or file on the path with a name like these."""
    return any(p in SECRET_NAMES or p.startswith((".env", "id_", ".oauth2")) or p.endswith(SECRET_ENDS) or re.search(SECRET_WORDS, p)
               for p in rel.lower().split("/"))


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
    os.umask(0o077)  # CMD gets the usual 022; ~/mini_jobs itself is for this user only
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
    """Remove run folders nobody used for KEEP_DAYS, then the project copies left without one."""
    def old(p):
        return time.time() - os.path.getmtime(p) > KEEP_DAYS * 86400
    for d in glob.glob(f"{home}/projects/*/"):
        held = lock(d.rstrip("/") + ".lock")  # outside the folder, so whoever waits for it never holds a deleted file
        if not held:
            continue
        for run in glob.glob(f"{d}runs/*"):
            mark = f"{run}/result.json"
            if old(mark if os.path.exists(mark) else run):
                alive = lock(f"{run}/lock")
                if alive:
                    shutil.rmtree(run, ignore_errors=True)
                    shutil.rmtree(f"{home}/tmp/{os.path.basename(run)}", ignore_errors=True)
                    alive.close()
        if not glob.glob(f"{d}runs/*") and old(f"{d}index.json" if os.path.exists(f"{d}index.json") else d):
            shutil.rmtree(d, ignore_errors=True)
        held.close()


def snapshot(top):
    """{path: signature} of everything in a copy; None for a link to a folder or out of the copy, and for what is no file."""
    out, real = {}, os.path.realpath(top) + "/"
    for d, dirs, names in os.walk(top):
        links = [x for x in dirs if os.path.islink(f"{d}/{x}")]
        dirs[:] = [x for x in dirs if x.lower() != ".git" and x not in links]  # .GIT is the same folder on a Mac's disk
        for n in names + links:
            path = f"{d}/{n}"
            if n.lower() != ".git":
                out[os.path.relpath(path, top)] = sig(path) if os.path.isfile(path) and os.path.realpath(path).startswith(real) else None
    return out


def on_mini_sync(h, home):
    os.makedirs(home, exist_ok=True)
    os.chmod(home, 0o700)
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
    os.makedirs(f"{home}/projects", exist_ok=True)
    held = lock(f"{proj}.lock", 600)
    if not held:
        return reply({"refuse": "another session has been copying this project for 10 minutes"})
    os.makedirs(base, exist_ok=True)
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
    tree, clone = f"{run}/tree/{h['name']}", ctypes.CDLL(None).clonefile
    os.makedirs(f"{tree}/{h['cwd']}")
    for rel, *_ in h["files"]:
        src, dst = f"{base}/{rel}", f"{tree}/{rel}"
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if clone(os.fsencode(src), os.fsencode(dst), 0):
            shutil.copy2(src, dst)
    write_json(f"{proj}/index.json", index)
    reply({"ok": True})


def poetry_pins(text):
    """poetry.lock as requirements lines, every group and extra included; ValueError when a package comes from neither PyPI nor another index."""
    out = []
    for block in text.split("[[package]]")[1:]:
        name, version = (re.search(rf'^{k} = "(.+?)"', block, re.M)[1] for k in ("name", "version"))
        if re.search(r'^type = "(git|url|file|directory)"', block, re.M):
            raise ValueError(f"poetry.lock takes {name} from outside a package index; give the project a requirements.txt")
        line = re.search(r"^markers = (.*)", block, re.M)  # one string, or {group = "...", ...}
        marks = [json.loads(m) for m in re.findall(r'"(?:[^"\\]|\\.)*"', line[1])] if line else []
        marks = [re.sub(r'extra == "[^"]*"', 'python_version >= "3"', m) for m in marks]
        out.append(f"{name}=={version}" + (" ; " + " or ".join(f"({m})" for m in marks) if marks else ""))
    return "\n".join(out) + "\n"


def python_env(h, made, top, folder, env, watch):
    """Make the run's environment: (what it was made from, None), or (None, why not)."""
    d = folder
    while True:
        have = [f for f in ("uv.lock", "pyproject.toml", "requirements.txt") if os.path.isfile(f"{d}/{f}")]
        if "pyproject.toml" in have:
            with open(f"{d}/pyproject.toml") as f:
                if not re.search(r"^\[project\]", f.read(), re.M):  # only settings for tools
                    have = [f for f in have if f == "requirements.txt"] or [f for f in ("poetry.lock",) if os.path.isfile(f"{d}/{f}")]
        if have or d == top:
            break
        d = os.path.dirname(d)
    if not have:
        return on_dev(made, env, watch)
    uv = shutil.which("uv", path=env["PATH"])
    if not uv:
        return None, "uv is not on the Mini"
    source = "uv.lock" if "uv.lock" in have else " and ".join(have)
    say(f"making its Python environment on the Mini from {source}")
    python = ["--python", h["python"]] if not os.path.isfile(f"{d}/.python-version") else []
    files = have
    if have == ["poetry.lock"]:
        with open(f"{d}/poetry.lock") as f, open(f"{made}.txt", "w") as g:
            try:
                g.write(poetry_pins(f.read()))
            except ValueError as e:
                return None, str(e)
        files = [f"{made}.txt"]
    if source == "uv.lock":
        steps = [[uv, "sync", "-q", "--frozen", "--no-install-project", *python]]
    else:
        steps = [[uv, "venv", "-q", *python, made],
                 [uv, "pip", "install", "-q", "--python", f"{made}/bin/python", *(x for f in files for x in ("-r", f))]]
    for step in steps:
        if watch(step, dict(env, UV_PROJECT_ENVIRONMENT=made), d):
            return None, f"could not make the Python environment from {source} (uv's message is above)"
        if watch.gone:
            return None, "stopped"
    src = next((s for s in (f"{folder}/src", f"{top}/src") if os.path.isdir(s)), top)
    env.update({"UV_PROJECT_ENVIRONMENT": made, "UV_NO_SYNC": "1", "PYTHONPATH": src})  # `uv run` takes it as it is; the project is importable
    return source, None


def on_dev(made, env, watch):
    """An environment that sees everything in the Mini's `dev` one and has its commands, while pip installs into this one."""
    dev = os.path.join(os.path.expanduser("~"), ".pyenv/versions/dev")
    if not os.path.exists(f"{dev}/bin/python"):
        return None, "the Mini has no `dev` Python environment; give the project a requirements.txt"
    if watch([f"{dev}/bin/python", "-m", "venv", "--without-pip", made], env, made[:-4]):
        return None, "could not make a Python environment on the Mini (the message is above)"
    if watch.gone:
        return None, "stopped"
    with open(glob.glob(f"{made}/lib/python*/site-packages")[0] + "/dev.pth", "w") as f:
        f.write(f"import site; site.addsitedir({glob.glob(f'{dev}/lib/python*/site-packages')[0]!r})\n")
    for name in os.listdir(f"{dev}/bin"):
        src, dst = f"{dev}/bin/{name}", f"{made}/bin/{name}"
        if os.path.lexists(dst) or not os.path.isfile(src):
            continue
        with open(src, "rb") as f:
            first, rest = f.readline(), f.read()
        if first.startswith(b"#!") and b"python" in first:
            with open(dst, "wb") as f:
                f.write(f"#!{made}/bin/python\n".encode() + rest)
            os.chmod(dst, 0o755)
        else:
            os.symlink(src, dst)
    return "the Mini's `dev` environment", None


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
        self.gone = self.gone or time.monotonic() - self.beat > LOST or os.path.exists(f"{self.run}/stop")
        return not self.gone

    def __call__(self, cmd, env, cwd, keep=()):
        """Its exit code; None when it was stopped. SIGTERM lets job clean up its own children first. keep: files it holds open too."""
        proc = subprocess.Popen(cmd, env=env, cwd=cwd, stdin=subprocess.DEVNULL, start_new_session=True, umask=0o022, pass_fds=keep)
        try:
            return self.follow(proc)
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)  # what a killed job left
            except (ProcessLookupError, PermissionError):
                pass

    def follow(self, proc):
        told = False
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
            proc.kill()
            proc.wait()


def pool_env(home):
    return {"JOB_DIR": f"{home}/pool", "JOB_POOL_CORES": str(CORES), "JOB_POOL_GB": str(POOL_GB), "JOB_ON_MINI": str(os.getpid())}


def on_mini_run(h, home):
    global LOST
    LOST = h["lost"]
    run = f"{home}/projects/{h['project']}/runs/{h['run']}"
    watch = Watch(run)
    held, tmp = lock(f"{run}/lock"), f"{home}/tmp/{h['run']}"  # held until this process ends
    os.makedirs(tmp, exist_ok=True)  # short: Python's multiprocessing puts sockets here, whose paths may have 104 letters
    top, tools = f"{run}/tree/{h['name']}", f"{home}/bin/{h['version']}"
    folder = os.path.normpath(f"{top}/{h['cwd']}")
    env = {k: os.environ[k] for k in ("HOME", "USER", "LOGNAME", "SHELL") if k in os.environ}
    env.update({
        "LANG": "en_US.UTF-8", "TMPDIR": tmp, "PATH": f"{tools}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        "PYTHONUNBUFFERED": "1", "XDG_CACHE_HOME": f"{home}/cache", "MPLCONFIGDIR": f"{home}/cache/matplotlib",
        "UV_CACHE_DIR": f"{home}/uv/cache", "UV_PYTHON_INSTALL_DIR": f"{home}/uv/python", "UV_PYTHON_INSTALL_BIN": "0",
        "JOB_SESSION": h["session"] or "", "JOB_FOLDER": h["folder"], **pool_env(home)})
    made = f"{run}/env"
    source, why = python_env(h, made, top, folder, env, watch)
    out = {"env": source}
    if why:
        out.update({"exit": REFUSED, "refused": why})
    else:
        write_json(f"{run}/before.json", snapshot(top))  # what making the environment wrote is not CMD's
        env.update({"PATH": f"{made}/bin:{env['PATH']}", "VIRTUAL_ENV": made})
        size = ["--cores", str(h["cores"])] + (["--gb", f"{h['gb']:g}"] if h["gb"] else [])
        cmd = map_cmd(h["cmd"], h["root"], top, f"{made}/bin")
        out["exit"] = watch(["/usr/bin/python3", f"{tools}/job", *size, "--", "/bin/sh", "-c", GATE, run, *cmd], env, folder, (held.fileno(),))
    if watch.gone:
        out = {"env": source, "exit": 143, "stopped": True}
    for d in (tmp, made):
        shutil.rmtree(d, ignore_errors=True)
    write_json(f"{run}/result.json", out)
    os._exit(out["exit"])  # not sys.exit: the listening thread may be blocked on stdin


def on_mini_back(h, home):
    """How the run ended and, unless only_stop, every file CMD created or changed. Stops the run if it still goes."""
    run = f"{home}/projects/{h['project']}/runs/{h['run']}"
    top = f"{run}/tree/{h['name']}"
    held = lock(f"{run}/lock")
    if not held:
        open(f"{run}/stop", "w").close()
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

    def asked(rel):
        return any(b == "." or rel == b or rel.startswith(b + "/") for b in h["back"])
    before, now = read_json(f"{run}/before.json"), snapshot(top)
    new = [rel for rel, s in now.items() if asked(rel) or before.get(rel, 0) != s and not JUNK & set(rel.split("/"))]
    files = [[rel, now[rel][0], os.stat(f"{top}/{rel}").st_mode & 0o777] for rel in new if now[rel]]
    links = [rel for rel in new if not now[rel]]
    lost = [b for b in h["back"] if b not in now and os.path.realpath(f"{top}/{b}") != os.path.normpath(f"{os.path.realpath(top)}/{b}") or not os.path.lexists(f"{top}/{b}")]
    out.update({"files": files, "deleted": len(set(before) - set(now)), "links": [rel for rel in links if not asked(rel)],
                "missing": lost + [rel for rel in links if asked(rel)]})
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
        self.got, self.lock, owner = None, threading.Lock(), os.getpid()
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
        with self.lock:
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
    """One agent on the Mini. ssh gets its own session, so Ctrl-C reaches only us, and its stdin closes when we die.
    It is killed after `limit` seconds, or once the laptop grants --auto's place (`here`), so nothing below can block past either."""

    def __init__(self, header, stdout=subprocess.PIPE, stderr=None, wait=8, compress=False, limit=None, here=None):
        ssh = ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={wait}", "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3",
               "-o", f"Compression={'yes' if compress else 'no'}", os.environ.get("JOB_MINI") or "petermacmini@petermacmini", BOOT]
        fake = os.environ.get("JOB_TEST_MINI")  # the selftest's: a home folder on this machine
        self.p = subprocess.Popen(["sh", "-c", BOOT] if fake else ssh, env=os.environ | {"HOME": fake} if fake else None,
                                  stdin=subprocess.PIPE, stdout=stdout, stderr=stderr, start_new_session=True)
        self.free, end = threading.Event(), time.time() + (limit or 1e9)

        def guard():
            while not self.free.wait(0.2):
                if time.time() > end or here and here.ready():
                    return self.p.kill()
        self.guard = threading.Thread(target=guard, daemon=True)
        if limit or here:
            self.guard.start()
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

    def unguard(self):
        self.free.set()
        if self.guard.is_alive():
            self.guard.join()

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
        self.unguard()
        self.close()
        if self.p.poll() is None:
            self.p.kill()
            self.p.wait()


class Upload:
    """The write side of copy_bytes. A dead connection shows as the answer that never comes."""

    def __init__(self, remote):
        self.remote = remote

    def write(self, data):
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
        if not (os.path.realpath(path) + "/").startswith(root + "/"):
            raise Refuse(f"--send {s} is a link to {os.path.realpath(path)}, outside the project")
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
        within = real.startswith(root + "/")
        if secret(rel) or private(real) or secret(os.path.relpath(real, root) if within else real):
            left.append(rel)
        elif within and os.path.isfile(path):
            seen[rel] = sig(path)
            files.append((rel, os.stat(path).st_mode & 0o777))
        else:
            links.append(rel)
    return seen, files, sorted(left, key=lambda f: not f.endswith((".py", ".js", ".ts", ".sh"))), links


def place(root, rel, stage, seen, run):
    """Put one file from the Mini into the project: 'wrote', 'same', or the name it was saved under beside the laptop's."""
    path = os.path.join(root, rel)
    up, dst = os.path.realpath(os.path.dirname(path)), os.path.realpath(path)

    def within(p):
        return (p + "/").startswith(root + "/") and ".git" not in os.path.relpath(p, root).lower().split("/")
    if os.path.isabs(rel) or ".." in rel.split("/") or not within(up) or private(up):
        raise OSError("its folder here is a link out of the project" if not within(up) else "not a place results may go")
    if not within(dst) or os.path.islink(path) and not os.path.isfile(dst):  # a link that leads out of the project, or nowhere
        dst = os.path.join(up, os.path.basename(path))
        now, ours = None, False
    else:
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
    return "wrote" if ours else os.path.relpath(target, root)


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
        say(f"NOT sent, because the name looks like a secret (a program that needs one won't find it there): {some(left)}")
    if links:
        say(f"NOT sent, because it links to a folder or out of the project: {some(links)}")
    folder, tools = os.path.dirname(os.path.realpath(__file__)), {}
    for n in ("job", "job_mini.py"):
        with open(f"{folder}/{n}") as f:
            tools[n] = f.read()
    tools["claude"] = "#!/bin/sh\necho 'job: claude can not run on the Mini this way: its login does not work over ssh' >&2\nexit 120\n"
    python = "%d.%d" % sys.version_info[:2]  # what runs here without a .venv; never the Mini's own old one
    for v in ("venv", ".venv"):
        if os.path.isfile(f"{root}/{v}/pyvenv.cfg"):
            with open(f"{root}/{v}/pyvenv.cfg") as f:
                m = re.search(r"^version(?:_info)?\s*=\s*(\d+\.\d+)", f.read(), re.M)
            python = m[1] if m else python
    run, name = time.strftime("%m%d-%H%M%S-") + os.urandom(2).hex(), os.path.basename(root)
    ids = {"run": run, "name": name, "cwd": os.path.relpath(cwd, root), "version": hashlib.sha256(json.dumps(tools).encode()).hexdigest()[:12],
           "project": re.sub(r"[^\w-]", "_", name)[:30] + "-" + hashlib.sha256(root.encode()).hexdigest()[:8]}

    # 1. Copy what changed.
    r = Remote({"do": "sync", "tools": tools, "min_disk": float(os.environ.get("JOB_TEST_DISK") or MIN_DISK),
                "files": [[rel, seen[rel][0], mode, seen[rel]] for rel, mode in files], **ids}, compress=True, wait=4 if here else 8, here=here)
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
                    if not copy_bytes(f, Upload(r), seen[rel][0]):
                        raise Refuse(f"{rel} got shorter while it was being sent; run it again")
            a = r.answer()
        if here and here.ready():
            raise LaptopFirst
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
                "session": job.session_tag(os.environ), **ids}, stdout=None, stderr=subprocess.PIPE, here=here)
    tail, granted, over = bytearray(), threading.Event(), threading.Event()

    def pump():
        while True:
            chunk = r.p.stderr.read1(65536) if granted.is_set() else r.p.stderr.readline()
            if not chunk:
                return
            if chunk == GRANTED:
                granted.set()
            elif not over.is_set():
                err(chunk)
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
                raise LaptopFirst  # the lost connection takes it out of the Mini's queue
            if not waiting and time.time() - t0 > 4 and b"making its Python" not in tail:
                waiting = True
                say(f"waiting for {k} core{'s' * (k > 1)} and memory on {'either machine' if here else 'the Mini'} (job --status)")
        r.unguard()
        if here and here.ready():
            raise LaptopFirst
        if granted.is_set():
            if here:
                here.cancel()
            say(f"running on the Mini ({k} core{'s' * (k > 1)}, {limit:g} GB): {why}")
            r.send(b"g")
        elif here:
            pumping.join(3)
            raise Refuse("the connection to the Mini dropped" if r.p.returncode == 255 else "the Mini could not prepare it (its message is above)")
        r.p.wait()
    except (LaptopFirst, Refuse):
        over.set()
        r.end()
        raise
    except Stop as e:
        stopped = e
        r.unguard()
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
    if out is None and ssh != 255 and not stopped:
        say(f"the Mini could not hand back the results (its message is above); they are in {where}")
        return NOT_BACK
    lost = "" if stopped else "lost the connection to the Mini, or its side of the run died. "
    if stopped or out is None or out.get("still") or out.get("stopped"):
        say(lost + (f"Nothing is running there now; what it had written is in {where} on the Mini" if out and not out.get("still") else
                    f"Could not confirm that the job stopped; the Mini stops it by itself within {LOST:.0f} seconds. Its files are in {where}"))
        return 128 + stopped.args[0] if stopped else CUT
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
    if out["links"]:
        say(f"not brought back, because it is a link to a folder or out of the project: {some(out['links'])}")
    failed = failed + [f"{b} (--back: not there, or a link)" for b in out["missing"]]
    if failed:
        say(f"did NOT come back: {some(failed)}. The run's files are on the Mini in {where}")
    return out["exit"] or (NOT_BACK if failed else 0)


def status():
    """The Mini's facts for job --status, in at most 6 seconds."""
    r = Remote({"do": "status"}, stderr=subprocess.DEVNULL, wait=3, limit=6)
    try:
        return r.answer() or {"machine": "mini", "reachable": False}
    finally:
        r.end()


def selftest(path):
    """The rules, then whole runs against a pretend Mini in a temporary folder. Small: no load on the laptop."""
    import tempfile
    for p in (".git/x", ".env", ".env.local", "a/b.pem", "x.KEY", "id_rsa", "my_credentials.json", "secrets/a", "Token.txt", "oauth.json", ".oauth2.x",
              ".aws/config", ".kube/x", "a.p8", "x.keystore", "private-key.txt", ".pypirc", "prod.env.bak",
              ".vault_pass", "deploy_key", "prod.tfvars", "x.tfstate.backup", "db_pwd.txt", "keys.json", "cookies.txt", ".mcp.json"):
        assert secret(p), p
    for p in ("src/main.py", "environment.yml", "keys.py", "monkeys.json", "first_pass.py", "x.environment", "data/idle.csv", ".gitignore"):
        assert not secret(p), p
    lock_text = '[[package]]\nname = "a"\nversion = "1.0"\n[[package]]\nname = "b"\nversion = "2"\nmarkers = {main = "extra == \\"x\\"", dev = "sys_platform == \\"win32\\""}\n'
    assert poetry_pins(lock_text) == 'a==1.0\nb==2 ; (python_version >= "3") or (sys_platform == "win32")\n', poetry_pins(lock_text)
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
    for case in (whole_runs, *CASES):
        with tempfile.TemporaryDirectory() as d:
            case(World(path, os.path.realpath(d)))


class World:
    """For the selftest: a project, a pretend Mini (a home folder with a small `dev` environment) and a laptop pool of 4 cores."""

    def __init__(self, path, d):
        self.path, self.d, self.home, self.proj, self.mark = path, d, f"{d}/mini", f"{d}/proj", f"minitest{os.getpid()}"
        dev = f"{self.home}/.pyenv/versions/dev"
        subprocess.run(["/usr/bin/python3", "-m", "venv", "--without-pip", dev], check=True)
        self.dev = glob.glob(f"{dev}/lib/python*/site-packages")[0]
        self.put(f"{self.dev}/devonly.py", "V = 5\n")
        self.put(f"{dev}/bin/pip", f"#!{dev}/bin/python\nimport sys\nopen(sys.prefix + '/installed', 'w').close()\nprint(sys.prefix)\n")
        os.chmod(f"{dev}/bin/pip", 0o755)
        os.makedirs(f"{self.proj}/sub")
        subprocess.run(["git", "init", "-q", self.proj], check=True)
        self.env = {k: v for k, v in os.environ.items() if k not in ("JOB_CORES", "JOB_GB", "JOB_MINI")} | {
            "JOB_DIR": f"{d}/laptop", "JOB_TEST_MINI": self.home, "JOB_TEST_LOST": "3", "JOB_TEST_DISK": "0",
            "JOB_POOL_CORES": "4", "JOB_POOL_GB": "8", "CLAUDE_CODE_SESSION_ID": "ab12cd34-x"}

    def put(self, rel, text):
        path = os.path.join(self.proj, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def get(self, rel):
        with open(os.path.join(self.proj, rel)) as f:
            return f.read()

    def start(self, *args, to="--mini", cwd=None, **more):
        return subprocess.Popen([self.path, *([to] if to else []), *args], cwd=cwd or self.proj, env=self.env | more,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def go(self, *args, **kw):
        p = self.start(*args, **kw)
        out, err = p.communicate(timeout=60)
        return p.returncode, out, err

    def running(self, mark):  # the python CMD itself, not job, sh or nice around it
        return len(subprocess.run(["pgrep", "-f", f"^[^ ]*ython[^ ]* -c import time.*{mark}"], capture_output=True).stdout.split())

    def alive(self, mark):
        return len(subprocess.run(["pgrep", "-f", mark], capture_output=True).stdout.split())

    def until(self, test, limit=20):
        end = time.time() + limit
        while not test():
            assert time.time() < end, "waited too long"
            time.sleep(0.1)

    def facts(self):
        r = subprocess.run([self.path, "--status", "--json"], env=self.env, capture_output=True, text=True, check=True)
        return json.loads(r.stdout)["machines"]

    def fill(self, to, cores):
        p = self.start("--cores", cores, "--", "python3", "-c", NAP, self.mark + "fill", to=to)
        self.until(lambda: self.facts()[to == "--mini"]["cores_held"] == int(cores))
        return p

    def beside(self):
        return sorted(f for _, _, fs in os.walk(self.proj) for f in fs if ASIDE in f)

    def with_uv(self):
        """The pretend Mini's PATH has no uv unless the laptop's happens to be in Homebrew."""
        for tools in glob.glob(f"{self.home}/mini_jobs/bin/*"):
            if not os.path.exists(f"{tools}/uv"):
                os.symlink(os.path.realpath(shutil.which("uv")), f"{tools}/uv")


NAP = "import time; time.sleep(60)"


def links_here(w):
    """Results never follow a link out of the project."""
    w.put("../outside/target.txt", "theirs\n")
    w.put("../outside/dir/x", "x")
    for name, to in (("link.txt", "../outside/target.txt"), ("out", "../outside/dir"), ("dangling", "../outside/new"), ("in.txt", "real.txt")):
        os.symlink(to, f"{w.proj}/{name}")
    w.put("real.txt", "1\n")
    code, _, err = w.go("--", "sh", "-c", "rm -f link.txt dangling; mkdir -p out; for f in link.txt out/new.txt dangling in.txt; do echo mini > $f; done")
    assert w.get("../outside/target.txt") == "theirs\n" and os.listdir(f"{w.d}/outside/dir") == ["x"] and not os.path.exists(f"{w.d}/outside/new"), err
    assert [f.split(ASIDE)[0] for f in w.beside()] == ["dangling", "link.txt"] and w.get("real.txt") == "mini\n", (w.beside(), err)
    assert code == NOT_BACK and "out/new.txt" in err and all(f in err for f in w.beside()), (code, err)


def links_there(w):
    """Links CMD makes are named, and an error when asked for."""
    script = "mkdir runs; echo 1 > runs/a; ln -s runs latest; ln -s /etc/hosts hosts; ln -s runs/a a"
    code, _, err = w.go("--", "sh", "-c", script)
    assert code == 0 and "latest" in err and "hosts" in err and w.get("a") == "1\n" and not os.path.lexists(f"{w.proj}/hosts"), (code, err)
    for back in ("latest", "latest/a", "hosts"):
        code, _, err = w.go("--back", back, "--", "sh", "-c", "rm -rf runs a; " + script)
        assert code == NOT_BACK and f"{back} (--back" in err, (back, code, err)


def modes(w):
    """New files have the usual mode; ~/mini_jobs is private."""
    assert w.go("--", "sh", "-c", "echo 1 > a")[0] == 0
    assert os.stat(f"{w.proj}/a").st_mode & 0o777 == 0o644 and os.stat(f"{w.home}/mini_jobs").st_mode & 0o777 == 0o700


def local_packages(w):
    """A package from the project's own files is this run's copy, for an editable install and a plain one, and in a second project."""
    backend = "\n".join((
        "import base64, os, zipfile",
        "def make(d, files):",
        "    os.makedirs('lib.egg-info', exist_ok=True); open('lib.egg-info/PKG-INFO', 'w').close()",
        "    name = 'locallib-1.0-py3-none-any.whl'; info = 'locallib-1.0.dist-info/'",
        "    files = {**files, info + 'METADATA': 'Metadata-Version: 2.1\\nName: locallib\\nVersion: 1.0\\n',",
        "             info + 'WHEEL': 'Wheel-Version: 1.0\\nGenerator: x\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n'}",
        "    with zipfile.ZipFile(os.path.join(d, name), 'w') as z:",
        "        for k, v in files.items(): z.writestr(k, v)",
        "        z.writestr(info + 'RECORD', ''.join(k + ',,\\n' for k in [*files, info + 'RECORD']))",
        "    return name",
        "def build_wheel(d, *a, **k): return make(d, {'locallib.py': open('locallib.py').read()})",
        "def build_editable(d, *a, **k): return make(d, {'locallib.pth': os.getcwd() + '\\n'})", ""))
    w.go("--", "true")
    w.with_uv()
    for spec in ("-e ./lib", "./lib"):
        for proj in (w.proj, f"{w.d}/second"):
            put = lambda rel, text: w.put(f"{proj}/{rel}", text)
            put("lib/backend.py", backend)
            put("lib/pyproject.toml", '[build-system]\nrequires = []\nbuild-backend = "backend"\nbackend-path = ["."]\n[project]\nname = "locallib"\nversion = "1.0"\n')
            put("requirements.txt", spec + "\n")
            subprocess.run(["git", "init", "-q", proj], check=True)
            for v in ("one", "two"):
                put("lib/locallib.py", f"V = '{proj} {v}'\n")
                code, out, err = w.go("--", "python", "-c", "import locallib; print(locallib.V)", cwd=proj)
                assert (code, out) == (0, f"{proj} {v}\n"), (spec, code, out, err)
            assert not os.path.exists(f"{proj}/lib/lib.egg-info") and "0 files brought back" in err, err


def installs(w):
    """Without a requirements file CMD sees what `dev` has, and pip installs into the run's own environment."""
    code, out, err = w.go("--", "sh", "-c", "pip; python -c 'import devonly; print(devonly.V)'")
    lines = out.split()
    assert code == 0 and lines[1] == "5" and lines[0].startswith(f"{w.home}/mini_jobs/projects/"), (out, err)
    assert not os.path.exists(f"{w.home}/.pyenv/versions/dev/installed") and not os.path.exists(lines[0])


def secrets(w):
    """Nothing with a secret's name leaves, by its own path or a link's; each is named, and so is a link out of the project."""
    names = ["passwords.txt", "api_key.txt", ".netrc", ".pgpass", ".npmrc", "cert.p12", "service-account.json", "prod.env", "tokenizer.py"]
    for n in names:
        w.put(n, "s")
    w.put("ok.py", "")
    w.put("../outside/secrets/plain.txt", "s")
    w.put("../outside/other/plain.txt", "s")
    w.put(".aws/config.txt", "s")
    for name, to in (("innocent.txt", "../outside/secrets/plain.txt"), ("other.txt", "../outside/other/plain.txt"), ("cfg.txt", ".aws/config.txt"), ("data", "../outside/other")):
        os.symlink(to, f"{w.proj}/{name}")
    code, out, err = w.go("--", "sh", "-c", "find . -type f")
    assert code == 0 and out == "./ok.py\n", (out, err)
    for some_names in (names[:3], names[3:6], names[6:]):  # the message names six and counts the rest
        for n in names:
            (w.put(n, "s") if n in some_names else os.path.exists(f"{w.proj}/{n}") and os.unlink(f"{w.proj}/{n}"))
        err = w.go("--", "true")[2]
        assert all(n in err for n in (*some_names, "innocent.txt", "other.txt", "data")) and "NOT sent" in err.split("\n")[0], err
    code, _, err = w.go("--send", "data", "--", "true")
    assert code == REFUSED and "outside the project" in err, (code, err)


def no_reader(w):
    """What reads job's messages, or doesn't, never changes a plain job."""
    def run(cmd, close):
        r, wr = os.pipe()
        if close == "before":
            os.close(r)
        p = subprocess.Popen([w.path, "--", "sh", "-c", cmd], env=w.env, stdout=subprocess.PIPE, stderr=wr, text=True)
        os.close(wr)
        if close == "during":
            time.sleep(1)
            os.close(r)
        return p.communicate(timeout=20)[0], p.returncode
    assert run("echo ran; exit 3", "before") == ("ran\n", 3)
    assert run("sleep 2; echo ran; exit 3", "during") == ("ran\n", 3)
    p = subprocess.run(["sh", "-c", '"$0" -- sh -c "echo ran; exit 3" 2>&-', w.path], env=w.env, capture_output=True, text=True)
    assert (p.stdout, p.returncode) == ("ran\n", 3), p


def laptop_frees(w):
    """--auto takes the laptop as soon as it is free, also while it is still connecting or waiting to copy."""
    w.go("--", "true")
    w.put("../bin/ssh", "#!/bin/sh\nexec sleep 60\n")
    os.chmod(f"{w.d}/bin/ssh", 0o755)
    away = {"JOB_TEST_MINI": "", "PATH": f"{w.d}/bin:{os.environ['PATH']}"}
    copying = open(project_lock(w), "a")
    fcntl.flock(copying, fcntl.LOCK_EX)
    for kw in (away, {}):
        full = w.fill(None, "4")
        p = w.start("--", "sh", "-c", "echo $JOB_POOL_CORES", to="--auto", **kw)
        time.sleep(2)
        full.terminate()
        full.wait()
        t = time.time()
        out, err = p.communicate(timeout=30)
        assert out == "4\n" and time.time() - t < 4, (out, err, time.time() - t)
    copying.close()


def status_limit(w):
    """--status gives up on a Mini that never answers after 6 seconds."""
    w.put("../bin/ssh", "#!/bin/sh\nexec sleep 25\n")
    os.chmod(f"{w.d}/bin/ssh", 0o755)
    w.env.update({"JOB_TEST_MINI": "", "PATH": f"{w.d}/bin:{os.environ['PATH']}"})
    t = time.time()
    assert [m["reachable"] for m in w.facts()] == [True, False] and time.time() - t < 9, time.time() - t


def project_lock(w):
    p = glob.glob(f"{w.home}/mini_jobs/projects/proj-*/")[0]
    return p.rstrip("/") + ".lock" if os.path.exists(p.rstrip("/") + ".lock") else p + "lock"


def hint(w):
    """A plain job that waits names --auto when the Mini has room, and only then."""
    def waits(*args, **kw):
        p = w.start("--cores", "3", *args, to=None, **kw)
        time.sleep(6)
        p.terminate()
        return p.communicate(timeout=20)[1]
    code, _, err = w.go("--", "true", to=None)
    assert code == 0 and "--auto" not in err, err
    w.fill(None, "4")
    assert "start it with job --auto" in waits("--", "true")
    for args, kw in ((("--", "claude", "-p"), {}), (("--", "true"), {"JOB_TEST_MINI": "", "JOB_MINI": "nobody@localhost.invalid"})):
        assert "--auto" not in waits(*args, **kw), args
    w.fill("--mini", "8")
    assert "--auto" not in waits("--", "true")


def half_missing(w):
    """The laptop's half of --status needs nothing from this file."""
    shutil.copy(w.path, f"{w.d}/job")
    text, as_json = (subprocess.run([f"{w.d}/job", "--status", *a], env=w.env, capture_output=True, text=True).stdout for a in ((), ("--json",)))
    assert "of 4 held" in text and "Mini: " in text and [m["reachable"] for m in json.loads(as_json)["machines"]] == [True, False], (text, as_json)


def agent_dies(w):
    """The Mini's side killed outright: the job there stops, and the laptop says so only once it has."""
    p = w.start("--", "python3", "-c", NAP, w.mark + "agent")
    w.until(lambda: w.running(w.mark + "agent"))
    pid = subprocess.run(["pgrep", "-f", f"{w.home}/mini_jobs/bin/.*/job .*{w.mark}agent"], capture_output=True, text=True).stdout.split()[0]
    agent_pid = subprocess.run(["ps", "-o", "ppid=", "-p", pid], capture_output=True, text=True).stdout.strip()
    os.kill(int(agent_pid), signal.SIGKILL)
    w.until(lambda: not w.running(w.mark + "agent"), 8)
    err = p.communicate(timeout=40)[1]
    assert p.returncode == CUT and "Nothing is running there now" in err, (p.returncode, err)


def cleaning(w):
    """The 7-day cleaning leaves a live run's scratch folder alone, and removes an old project."""
    p = w.start("--", "python3", "-c", NAP, w.mark + "clean")
    w.until(lambda: w.running(w.mark + "clean"))
    tmp, project = glob.glob(f"{w.home}/mini_jobs/tmp/*")[0], glob.glob(f"{w.home}/mini_jobs/projects/proj-*/")[0]
    age(tmp)
    w.put(f"{w.d}/second/a.txt", "a")
    second = lambda: w.go("--send", "a.txt", "--", "cat", "a.txt", cwd=f"{w.d}/second")
    code = second()[0]
    kept = os.path.isdir(tmp)
    p.terminate()
    p.wait(30)
    assert code == 0 and kept
    age(*glob.glob(f"{project}runs/*/result.json"), f"{project}index.json")
    assert second()[0] == 0 and not os.path.exists(project)


def age(*paths):
    for p in paths:
        os.utime(p, (time.time() - 8 * 86400,) * 2)


def cleaning_race(w):
    """While the cleaning removes a project's old folder no session copies into it; those that waited start afresh."""
    w.go("--", "true")
    w.put("b.txt", "b\n")
    cleaner = open(project_lock(w), "a")  # as the cleaning holds it
    fcntl.flock(cleaner, fcntl.LOCK_EX)
    first = w.start("--", "cat", "b.txt")
    time.sleep(1.5)
    shutil.rmtree(glob.glob(f"{w.home}/mini_jobs/projects/proj-*/")[0])
    both = [first, w.start("--", "cat", "b.txt")]
    time.sleep(3)
    early = [p.poll() for p in both]
    cleaner.close()
    ends = [(p.communicate(timeout=60)[0], p.returncode) for p in both]
    assert early == [None, None] and ends == [("b\n", 0)] * 2, (early, ends)


CASES = (links_here, links_there, modes, local_packages, installs, secrets, no_reader, laptop_frees, status_limit, hint, half_missing, agent_dies, cleaning, cleaning_race)


def whole_runs(w):
    """Refusals, what is sent and brought back, stopping, where --auto goes."""
    path, d, home, proj, env, mark, other = w.path, w.d, w.home, w.proj, w.env, w.mark, f"{w.d}/other.txt"
    put, get, start, go, running, alive, until, facts, fill = w.put, w.get, w.start, w.go, w.running, w.alive, w.until, w.facts, w.fill
    put("a.txt", "one\n"); put("b.txt", "b\n"); put(".gitignore", "big/\nout/\n"); put(".env", "X=1"); put("api_token.txt", "s")
    put("big/data.csv", "1,2\n"); put("big/my.key", "s"); put("out/old.csv", "mine\n")
    with open(other, "w") as f:
        f.write("x")
    # Refusals, each before anything is sent.
    for args, why in ((("--cores", "9", "--", "true"), "share 8 cores"), (("--gb", "10", "--", "true"), "share 9 GB"), (("--", "claude", "-p"), "login"),
                      (("--", "cat", other), "outside the project"), (("--send", other, "--", "true"), "outside the project"),
                      (("--send", "nope", "--", "true"), "no such file"), (("--bg", "--", "true"), "does not go with")):
        code, _, err = go(*args)
        assert code == REFUSED and why in err, (args, code, err)
    assert os.listdir(home) == [".pyenv"]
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
    for i, (sign, code) in enumerate(((signal.SIGINT, 130), (signal.SIGTERM, 143), (signal.SIGKILL, -9), (signal.SIGSTOP, CUT))):
        p = start("--", "python3", "-c", NAP, f"{mark}x{i}")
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
        assert i > 1 or "Nothing is running there now" in err, err
    with open(f"{d}/laptop/runs.jsonl") as f:
        rows = [json.loads(line) for line in f]
    assert all(r["machine"] == "mini" for r in rows) and [r["exit"] for r in rows][-3:] == [130, 143, CUT], rows

    # Where --auto goes. The laptop has 4 cores here and the Mini 8.
    def auto(*args, **kw):
        code, out, err = go("--cores", "3", *args, "--", "sh", "-c", "echo $JOB_POOL_CORES", to="--auto", **kw)
        assert code == 0, err
        return out.strip(), err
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
        p = start("--cores", "3", "--", "python3", "-c", NAP, mark + "both", to="--auto")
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
    runs = glob.glob(f"{projects}/*/runs")[0]
    done = sorted(r for r in os.listdir(runs) if os.path.exists(f"{runs}/{r}/result.json"))
    week = time.time() - 8 * 86400
    os.utime(f"{runs}/{done[0]}/result.json", (week, week))
    assert go("--", "true")[0] == 0 and done[0] not in os.listdir(runs) and done[-1] in os.listdir(runs)
