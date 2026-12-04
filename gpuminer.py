"""BDAG GPU miner: an OpenCL scrypt kernel (bdag_scrypt.cl) plus a stratum client.

    python gpuminer.py 0xYourAddress [--pool england.bdag-us.org] [--power 100] [--game-power 0]
    python gpuminer.py --list-devices
    python gpuminer.py --benchmark

On first start the miner measures a few kernel settings on your card (about 20 seconds) and remembers the
fastest in tune.json. Delete that file, or pass --retune, to measure again.
"""
import argparse, hashlib, json, os, socket, struct, subprocess, sys, threading, time
import numpy as np
import pyopencl as cl

VERSION = "0.4.1"
HERE = os.path.dirname(os.path.abspath(__file__))
FROZEN = getattr(sys, "frozen", False)  # running as the packaged app
RES = getattr(sys, "_MEIPASS", HERE)  # where bundled files (the kernel) are
# Settings, tuning results and the log: next to the scripts, or in the user's profile for the packaged app.
DATA = os.environ.get("BDAG_MINER_DIR") or (
    os.path.join(os.environ.get("LOCALAPPDATA", HERE), "BDAG Miner") if FROZEN else HERE)
os.makedirs(DATA, exist_ok=True)
TUNE_FILE = os.path.join(DATA, "tune.json")
PING_URL = "https://bdag.rodvid.pl/miner-ping"


def usage_ping():
    """Tells the project that the miner was started: one request carrying only the version number.

    No address, no hardware data, no identifier. It lets the authors count launches. Switch it off with
    "usage_ping": false in config.json or in the tray menu.
    """
    def send():
        try:
            import urllib.request
            req = urllib.request.Request(f"{PING_URL}?v={VERSION}", headers={"User-Agent": f"bdag-gpu-miner/{VERSION}"})
            urllib.request.urlopen(req, timeout=10).close()
        except Exception:
            pass  # the server answers 404 on purpose; only its access log matters

    threading.Thread(target=send, daemon=True).start()
M32 = 0xFFFFFFFF
MAX_HITS = 15  # must match the kernel
MAX_SUBMITS_PER_SECOND = 4
JOB_MAX_AGE = 30     # seconds; this chain's pools send a new job about once a second
FAILOVER_AFTER = 20  # seconds without work on the main pool before the backup pool takes over
RETURN_AFTER = 45    # seconds of steady work on the main pool before going back to it
LOG_FILE = None  # set by the tray app, which has no console


def log(msg):
    line = f"{time.strftime('%H:%M:%S')}  {msg}"
    try:
        print(line, flush=True)
    except (OSError, ValueError, AttributeError):
        pass
    if LOG_FILE:
        try:
            if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 2_000_000:
                os.replace(LOG_FILE, LOG_FILE + ".old")
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d')} {line}\n")
        except OSError:
            pass


# ---------------------------------------------------------------- CPU reference hash (self-test of the kernel)
def _rotl(x, n):
    return ((x << n) & M32) | (x >> (32 - n))


def _salsa8(B):
    x = list(B)
    for _ in range(4):
        for a, b, c, d in ((0, 4, 8, 12), (5, 9, 13, 1), (10, 14, 2, 6), (15, 3, 7, 11),
                           (0, 1, 2, 3), (5, 6, 7, 4), (10, 11, 8, 9), (15, 12, 13, 14)):
            x[b] ^= _rotl((x[a] + x[d]) & M32, 7)
            x[c] ^= _rotl((x[b] + x[a]) & M32, 9)
            x[d] ^= _rotl((x[c] + x[b]) & M32, 13)
            x[a] ^= _rotl((x[d] + x[c]) & M32, 18)
    return [(p + q) & M32 for p, q in zip(B, x)]


def _blockmix(X):
    lo = _salsa8([a ^ b for a, b in zip(X[:16], X[16:])])
    hi = _salsa8([a ^ b for a, b in zip(X[16:], lo)])
    return lo + hi


def cpu_hash_top(header_words, nonce):
    """Top 64 bits of the proof-of-work hash of this header with this nonce (slow, pure Python)."""
    words = list(header_words[:19]) + [nonce]
    pw = struct.pack(">20I", *words)
    X = list(struct.unpack("<32I", hashlib.pbkdf2_hmac("sha256", pw, pw, 1, 128)))
    V = []
    for _ in range(1024):
        V.append(X)
        X = _blockmix(X)
    for _ in range(1024):
        X = _blockmix([a ^ b for a, b in zip(X, V[X[16] & 1023])])
    b = struct.unpack(">I", struct.pack("<I", X[0]))[0]  # the network's change to scrypt
    b = (b & 0xFFFF8000) | ((b + 0xE0) & 0x7FFF)
    X[0] = struct.unpack("<I", struct.pack(">I", b))[0]
    out = hashlib.pbkdf2_hmac("sha256", pw, struct.pack("<32I", *X), 1, 32)
    return int.from_bytes(out[24:32], "little")


# ---------------------------------------------------------------- GPU
def list_devices():
    devs = []
    for p in cl.get_platforms():
        try:
            devs += p.get_devices(cl.device_type.GPU)
        except cl.Error:
            pass
    # The same card can show up under two drivers; keep one entry per name and size.
    seen, out = set(), []
    for d in devs:
        key = (d.name, d.global_mem_size)
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def pick_device(name_filter=None):
    devs = list_devices()
    if name_filter:
        devs = [d for d in devs if name_filter.lower() in d.name.lower()]
    if not devs:
        raise SystemExit("No OpenCL GPU found. Install the current graphics driver (it includes OpenCL).")
    return max(devs, key=lambda d: d.global_mem_size)  # the discrete card rather than the integrated one


class Gpu:
    """One card running the search kernel with a given lookup gap and batch size."""

    def __init__(self, dev, gap=1, batch=4096):
        self.dev, self.gap, self.batch = dev, gap, batch
        self.rows = 1023 // gap + 1
        self.ctx = cl.Context([dev])
        self.q = cl.CommandQueue(self.ctx)
        src = open(os.path.join(RES, "bdag_scrypt.cl"), encoding="utf-8").read()
        prog = cl.Program(self.ctx, src).build(options=["-cl-std=CL1.2", f"-DLOOKUP_GAP={gap}"])
        self.kernel = cl.Kernel(prog, "bdag_search")
        mf = cl.mem_flags
        self.V = cl.Buffer(self.ctx, mf.READ_WRITE, batch * self.rows * 128)
        self.out = cl.Buffer(self.ctx, mf.READ_WRITE, 4 * (1 + MAX_HITS))
        self.hdr = cl.Buffer(self.ctx, mf.READ_WRITE, 80)
        self.res = np.empty(1 + MAX_HITS, dtype=np.uint32)
        self.zero = np.zeros(1 + MAX_HITS, dtype=np.uint32)

    def release(self):
        for b in (self.V, self.out, self.hdr):
            b.release()

    def set_header(self, words):
        cl.enqueue_copy(self.q, self.hdr, np.array(words, dtype=np.uint32))

    def scan(self, base, batches, target):
        """Tries batches * self.batch nonces from `base`; returns those whose hash top is <= target."""
        cl.enqueue_copy(self.q, self.out, self.zero)
        for i in range(batches):
            self.kernel.set_args(self.hdr, self.out, self.V, np.uint64(target), np.uint32((base + i * self.batch) & M32))
            cl.enqueue_nd_range_kernel(self.q, self.kernel, (self.batch,), None)
        cl.enqueue_copy(self.q, self.res, self.out)  # blocking read: waits for the batches
        return [int(n) for n in self.res[1:1 + min(int(self.res[0]), MAX_HITS)]]

    def rate(self, seconds=1.0):
        """Measured hashes per second."""
        self.scan(0, 1, 0)  # warm-up
        n, t = 0, time.perf_counter()
        while time.perf_counter() - t < seconds:
            self.scan(n * self.batch, 2, 0)
            n += 2
        return n * self.batch / (time.perf_counter() - t)

    def self_test(self):
        """Compares kernel hits with the CPU reference. Raises if the card computes something else."""
        header = [(i * 0x9E3779B1) & M32 for i in range(1, 21)]
        target = (1 << 54) - 1  # about one hash in 1024
        self.set_header(header)
        hits = self.scan(0, 1, target)
        if not hits:
            raise RuntimeError("self-test found no hits; the OpenCL driver miscompiled the kernel")
        for n in hits[:2]:
            if cpu_hash_top(header, n) > target:
                raise RuntimeError("self-test failed: the card's hash differs from the reference")
        miss = next(n for n in range(self.batch) if n not in hits)
        if len(hits) < MAX_HITS and cpu_hash_top(header, miss) <= target:
            raise RuntimeError("self-test failed: the card missed a valid hash")


def autotune(dev, force=False):
    """Fastest (gap, batch) for this card, measured once and cached in tune.json."""
    key = f"{dev.name}|{dev.global_mem_size >> 20}"
    try:
        cache = json.load(open(TUNE_FILE, encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    if key in cache and not force:
        return cache[key]["gap"], cache[key]["batch"], cache[key]["rate"]
    log("measuring kernel settings on this card (once, about 20 seconds)...")
    best = (0, 1, 4096)
    limit = min(dev.max_mem_alloc_size, dev.global_mem_size // 2)
    for gap in (1, 2, 3, 4):
        for batch in (2048, 4096, 8192, 16384, 32768):
            if batch * (1023 // gap + 1) * 128 > limit:
                continue
            try:
                g = Gpu(dev, gap, batch)
                r = g.rate(1.0)
                g.release()
            except cl.Error:
                continue
            if r > best[0]:
                best = (r, gap, batch)
    if not best[0]:
        raise SystemExit("The kernel does not run on this card.")
    cache[key] = {"gap": best[1], "batch": best[2], "rate": round(best[0])}
    with open(TUNE_FILE, "w", encoding="utf-8") as f:
        json.dump(cache, f, indent=2)
    log(f"fastest: lookup gap {best[1]}, batch {best[2]} -> {best[0] / 1e6:.3f} MH/s")
    return best[1], best[2], best[0]


# ---------------------------------------------------------------- stratum
def build_header(job, extranonce1):
    en = bytes.fromhex(extranonce1)[:4].ljust(4, b"\0") + b"\0\0\0\0"  # extranonce2 stays 00000000
    merkle = hashlib.sha256(hashlib.sha256(en).digest()).digest()
    raw = (bytes.fromhex(job["version"])[:4] + bytes.fromhex(job["prevhash"])[:32] + merkle
           + bytes.fromhex(job["ntime"])[:4] + bytes.fromhex(job["bits"])[:4] + b"\0\0\0\0")
    return list(struct.unpack("<20I", raw))


class Pool:
    def __init__(self, host, port, user, label=""):
        self.host, self.port, self.user = host, port, user
        self.label = label  # prefix for this pool's log lines; empty for the main pool
        self.lock = threading.Lock()
        self.sock = None
        self.extranonce1 = ""
        self.diff = 1.0
        self.job = None
        self.job_seq = 0
        self.job_time = 0.0  # time.monotonic() of the last job received
        self.accepted = self.rejected = 0
        self.next_id = 100
        self.closed = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()

    def has_work(self):
        """True while the pool keeps sending jobs.

        A pool can stay connected and still have nothing to mine (its node is resyncing, say): the last job
        it sent is then stale, and hashing it would be wasted.
        """
        return self.job is not None and bool(self.extranonce1) and time.monotonic() - self.job_time <= JOB_MAX_AGE

    def close(self):
        """Ends the connection for good (the backup pool, once the main pool is back)."""
        self.closed.set()
        try:
            self.sock.close()
        except (OSError, AttributeError):
            pass

    def _send(self, obj):
        try:
            self.sock.sendall((json.dumps(obj) + "\n").encode())
        except (OSError, AttributeError):
            pass

    def _run(self):
        delay = 2
        while not self.closed.is_set():
            try:
                self.sock = socket.create_connection((self.host, self.port), timeout=15)
                self.sock.settimeout(300)
                log(f"{self.label}connected to {self.host}:{self.port}")
                self._send({"id": 1, "method": "mining.subscribe", "params": [f"bdag-gpu-miner/{VERSION}"]})
                buf = b""
                while True:
                    data = self.sock.recv(8192)
                    if not data:
                        raise OSError("closed by pool")
                    delay = 2
                    buf += data
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        if line.strip():
                            self._on(json.loads(line))
            except (OSError, ValueError) as e:
                with self.lock:
                    self.job = None
                if self.closed.is_set():
                    break
                log(f"{self.label}pool connection lost ({e}); retrying in {delay}s")
                self.closed.wait(delay)
                delay = min(delay * 2, 60)

    def _on(self, m):
        method, mid = m.get("method"), m.get("id")
        if mid == 1 and "result" in m:
            self.extranonce1 = m["result"][1]
            self._send({"id": 2, "method": "mining.authorize", "params": [self.user, "x"]})
        elif mid == 2:
            log(f"{self.label}authorized" if m.get("result") else f"{self.label}authorization failed: {m.get('error')}")
        elif method == "mining.set_difficulty":
            diff = float(m["params"][0])
            if diff != self.diff:
                log(f"{self.label}pool difficulty {diff:g}")
            self.diff = diff
        elif method == "mining.notify":
            p = m["params"]
            with self.lock:
                self.job = {"id": p[0], "prevhash": p[1], "version": p[2], "bits": p[3], "ntime": p[4]}
                self.job_seq += 1
                self.job_time = time.monotonic()
        elif mid is not None and mid >= 100:
            if m.get("result") is True:
                self.accepted += 1
            else:
                self.rejected += 1
                log(f"{self.label}share rejected: {json.dumps(m.get('error'))}")

    def submit(self, job, nonce):
        self.next_id += 1
        self._send({"id": self.next_id, "method": "mining.submit",
                    "params": [self.user, job["id"], "00000000", job["ntime"], struct.pack("<I", nonce).hex()]})


# ---------------------------------------------------------------- game detection (Windows)
GAME_PROCESSES = ["League of Legends.exe"]  # the match itself; the lobby (LeagueClient.exe) does not count


def game_running():
    """True while one of GAME_PROCESSES is running. Always False outside Windows."""
    if os.name != "nt" or not GAME_PROCESSES:
        return False
    try:
        out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, timeout=10,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.lower()
    except (OSError, subprocess.SubprocessError):
        return False
    return any(f'"{name.lower()}"' in out for name in GAME_PROCESSES)


# ---------------------------------------------------------------- temperature
class CardTemp:
    """Reads the card's temperatures: AMD through the driver's own library, Nvidia through nvidia-smi.

    read() gives {"edge": °C, "memory": °C, "hotspot": °C} with the sensors the card has, or {} when nothing
    can be read (then the temperature limit is not applied and the log says so).
    """
    AMD_SENSORS = {8: "edge", 9: "memory", 27: "hotspot"}  # indexes in the driver's sensor table

    def __init__(self):
        self.adl = self.ctx = self.buf = None
        self.adapters = 0
        if os.name != "nt":
            return
        try:
            import ctypes
            self.ct = ctypes
            adl = ctypes.WinDLL("atiadlxx.dll")
            self._malloc = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_int)(lambda n: ctypes.cdll.msvcrt.malloc(n))
            ctypes.cdll.msvcrt.malloc.restype = ctypes.c_void_p
            ctx = ctypes.c_void_p()
            if adl.ADL2_Main_Control_Create(self._malloc, 1, ctypes.byref(ctx)) != 0:
                return
            n = ctypes.c_int()
            adl.ADL2_Adapter_NumberOfAdapters_Get(ctx, ctypes.byref(n))
            self.adl, self.ctx, self.adapters = adl, ctx, n.value
            self.buf = (ctypes.c_int * 513)()  # size, then 256 x (supported, value)
        except (OSError, AttributeError):
            self.adl = None

    def read(self):
        out = {}
        if self.adl:
            for a in range(self.adapters):
                self.ct.memset(self.buf, 0, self.ct.sizeof(self.buf))
                if self.adl.ADL2_New_QueryPMLogData_Get(self.ctx, a, self.buf) != 0:
                    continue
                for idx, name in self.AMD_SENSORS.items():
                    if self.buf[1 + idx * 2] and 0 < self.buf[2 + idx * 2] < 150:
                        out[name] = max(out.get(name, 0), self.buf[2 + idx * 2])
            if out:
                return out
        try:
            txt = subprocess.run(["nvidia-smi", "--query-gpu=temperature.gpu", "--format=csv,noheader,nounits"],
                                 capture_output=True, text=True, timeout=5,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
            vals = [int(v) for v in txt.split() if v.strip().isdigit()]
            if vals:
                out["edge"] = max(vals)
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
        return out


def thermal_guard(status, stop, max_temp):
    """Keeps the hottest of the card's core and memory at or under max_temp by lowering the duty cycle.

    Writes status["temp"] (hottest of core and memory), status["temps"] (all sensors) and status["thermal"]
    (0.0-1.0, the share of the chosen power the card may use right now). The hotspot sensor is shown but not
    steered on: by design it runs well above the core.
    """
    sensors = CardTemp()
    if not sensors.read():
        log(f"temperature limit {max_temp} C is set, but this card's temperature cannot be read - limit not applied")
        return
    log(f"temperature limit: {max_temp} C (hottest of core and memory); power is lowered to hold it")
    share, last_log = 1.0, 0.0
    while not stop.is_set():
        t = sensors.read()
        hot = max([v for k, v in t.items() if k != "hotspot"] or [0])
        if hot:
            if status.get("state") == "mining":
                if hot >= max_temp + 8:
                    share = 0.0                      # far over: stop until it has cooled
                elif share == 0.0:
                    share = 0.3 if hot <= max_temp - 2 else 0.0
                else:
                    # small steps: memory temperature follows a change of power only after tens of seconds
                    share = min(1.0, max(0.1, share + 0.01 * (max_temp - 1 - hot)))
            elif hot <= max_temp - 2:
                share = max(share, 0.3)              # paused or waiting: come back gently
            status["temp"], status["temps"], status["thermal"] = hot, t, share
            if time.time() - last_log >= 300:
                last_log = time.time()
                log("temperature " + ", ".join(f"{k} {v} C" for k, v in sorted(t.items()))
                    + f" | limit {max_temp} C | allowed power {share * 100:.0f}%")
        stop.wait(3)


# ---------------------------------------------------------------- mining loop
def difficulty_scale(pool_host, scale=0):
    """Hashes that difficulty 1 stands for, in units of 2^16.

    Pools disagree: BDAG-US counts difficulty 1 as 2^32 hashes, pool.bdagexplorer.com as 2^16
    (both checked by having shares accepted). Use --diff-scale for a pool that is not listed here.
    """
    if scale and scale > 0:
        return scale
    # bdagnode.org runs the same pool software as BDAG-US (shares accepted with this scale, 29 Nov 2026)
    return 65536.0 if pool_host.endswith(("bdag-us.org", "bdagnode.org")) else 1.0


def mine(address, pool_host="england.bdag-us.org", port=3334, power=100, game_power=0, scale=0, seconds=0,
         device=None, status=None, stop=None, retune=False, backup_host=None, backup_port=3334, max_temp=0):
    """Mines until `stop` is set (or `seconds` pass). `status` (a dict) is kept up to date for a UI.

    power / game_power: GPU duty cycle in percent normally / while a game runs (0 = pause).
    status["paused"] set by the UI pauses mining; status["power"] may be changed while running.
    backup_host: a second pool to mine on while the main pool gives no work (its node is down or resyncing).
    The miner goes back to the main pool by itself; status["on_backup"] tells a UI which pool is in use.
    """
    status = status if status is not None else {}
    stop = stop or threading.Event()
    scale = difficulty_scale(pool_host, scale)
    backup_host = (backup_host or "").strip() or None
    if backup_host == pool_host and backup_port == port:
        backup_host = None
    backup_scale = difficulty_scale(backup_host) if backup_host else 0
    status.update(state="starting", rate=0.0, accepted=0, rejected=0, game=False, power=power, game_power=game_power,
                  pool=pool_host, on_backup=False)

    def watch_game():
        while not stop.is_set():
            status["game"] = game_running()
            stop.wait(5)

    threading.Thread(target=watch_game, daemon=True).start()
    if max_temp and max_temp > 0:
        threading.Thread(target=thermal_guard, args=(status, stop, max_temp), daemon=True).start()

    dev = pick_device(device)
    status["gpu"] = dev.name
    log(f"GPU: {dev.name} ({dev.global_mem_size >> 20} MB), power {power}%, in game {game_power}%")
    gap, batch, tuned_rate = autotune(dev, retune)
    gpu = Gpu(dev, gap, batch)
    gpu.self_test()
    # About 15 ms of work per call. A new job is noticed, and a found share is sent, only between calls,
    # and on this chain the job changes about 1.2 times a second, so long calls turn into stale shares.
    # Measured on an RX 9060 XT (29 Nov 2026): 31 ms calls 1.043 MH/s, 16 ms 1.031, 8 ms 1.011, 4 ms 0.978;
    # counting the work lost to staleness, 16 ms comes out best (about +0.8% over 31 ms).
    chain = max(1, min(16, round(0.015 * tuned_rate / batch)))
    log(f"kernel: lookup gap {gap}, batch {batch} x{chain}, self-test passed")
    main = Pool(pool_host, port, address)
    backup = None  # connected only while the main pool has no work
    pool = main    # the pool being mined on
    main_bad_since = main_good_since = None
    old_accepted = old_rejected = 0  # shares counted on backup connections that are closed again

    nonce = int.from_bytes(os.urandom(4), "little")
    seq, job = None, None
    hashes = submitted = 0
    recent = []
    t_start = t_report = time.time()
    h_report = 0
    last_state = None
    try:
        while not stop.is_set() and (not seconds or time.time() - t_start < seconds):
            # Heartbeat for the widget's watchdog: after Windows sleep the GPU call can hang for good
            # (seen 4 Dec 2026: no hashing for 3 hours after waking up), and then only a restart helps.
            status["beat"] = time.monotonic()
            # Which pool to mine on. The main pool is left only after FAILOVER_AFTER seconds without work,
            # and taken back after RETURN_AFTER seconds of steady work, so a short hiccup changes nothing.
            mono = time.monotonic()
            if main.has_work():
                main_bad_since, main_good_since = None, main_good_since or mono
            else:
                main_good_since, main_bad_since = None, main_bad_since or mono
            if backup_host:
                if pool is main and main_bad_since and mono - main_bad_since >= FAILOVER_AFTER:
                    if backup is None:
                        log(f"main pool has given no work for {FAILOVER_AFTER}s - connecting to the backup pool")
                        backup = Pool(backup_host, backup_port, address, "backup: ")
                    elif backup.has_work():
                        pool = backup
                        log(f"mining on the backup pool {backup_host} until the main pool is back")
                elif backup is not None and main_good_since and mono - main_good_since >= RETURN_AFTER:
                    if pool is backup:
                        pool = main
                        log(f"main pool {pool_host} is back - returning to it")
                    old_accepted, old_rejected = old_accepted + backup.accepted, old_rejected + backup.rejected
                    backup.close()
                    backup = None
            status["accepted"] = old_accepted + main.accepted + (backup.accepted if backup else 0)
            status["rejected"] = old_rejected + main.rejected + (backup.rejected if backup else 0)
            status["pool"], status["on_backup"] = pool.host, pool is not main
            pct = status["game_power"] if status["game"] else status["power"]
            if status.get("paused"):
                pct = 0
            cooling = False
            if pct > 0 and status.get("thermal", 1.0) < 1.0:   # the temperature limit lowers the power
                pct = pct * status["thermal"]
                cooling = pct <= 0
            with pool.lock:
                cur, cur_seq = pool.job, pool.job_seq
            if cur is None or not pool.has_work():
                state = "connecting"
            elif cooling:
                state = "mining"   # the temperature guard steers only while the state is "mining"
            elif pct <= 0:
                state = "game" if status["game"] and not status.get("paused") else "paused"
            else:
                state = "mining"
            if state != last_state:
                log({"connecting": "waiting for the pool", "game": "game detected - mining paused",
                     "paused": "paused", "mining": f"mining at {status['power']}%"}[state])
                last_state = state
            status["state"] = state
            if state != "mining" or cooling:
                status["rate"] = 0.0
                t_report, h_report = time.time(), hashes
                stop.wait(0.3)
                continue
            if (pool, cur_seq) != seq:
                seq, job = (pool, cur_seq), cur
                gpu.set_header(build_header(job, pool.extranonce1))
            cur_scale = scale if pool is main else backup_scale
            target = min(int(0x0000FFFF00000000 / (max(pool.diff, 1e-9) * cur_scale)), (1 << 64) - 1)
            # At reduced power: single short batches with pauses, so other programs get the card often.
            n_batches = chain if pct >= 100 else 1
            t0 = time.perf_counter()
            for n in gpu.scan(nonce, n_batches, target):
                # Until the pool has raised the difficulty for this card, hits come faster than it wants them.
                now = time.time()
                recent = [t for t in recent if now - t < 1]
                if len(recent) >= MAX_SUBMITS_PER_SECOND:
                    break
                recent.append(now)
                pool.submit(job, n)
                submitted += 1
            nonce = (nonce + n_batches * batch) & M32
            hashes += n_batches * batch
            if pct < 100:
                time.sleep((time.perf_counter() - t0) * (100 - pct) / pct)
            now = time.time()
            if now - t_report >= 5:
                status["rate"] = (hashes - h_report) / (now - t_report)
                t_report, h_report = now, hashes
                status["ticks"] = status.get("ticks", 0) + 1
                if status["ticks"] % 6 == 0:
                    log(f"{status['rate'] / 1e6:.3f} MH/s | shares sent {submitted}, accepted {status['accepted']}, "
                        f"rejected {status['rejected']} | difficulty {pool.diff:g}"
                        + (" | on the backup pool" if pool is not main else ""))
    except KeyboardInterrupt:
        pass
    time.sleep(1.5)  # let the last answers arrive
    accepted = old_accepted + main.accepted + (backup.accepted if backup else 0)
    rejected = old_rejected + main.rejected + (backup.rejected if backup else 0)
    status.update(state="stopped", rate=0.0, accepted=accepted, rejected=rejected)
    sec = time.time() - t_start
    log(f"stopped after {sec:.0f}s: {hashes} hashes ({hashes / max(sec, 1) / 1e6:.3f} MH/s average), "
        f"sent {submitted}, accepted {accepted}, rejected {rejected}")


def valid_address(a):
    return len(a) == 42 and a.startswith("0x") and all(c in "0123456789abcdefABCDEF" for c in a[2:])


def main():
    ap = argparse.ArgumentParser(description="BDAG GPU miner")
    ap.add_argument("address", nargs="?", help="payout address (0x...)")
    ap.add_argument("--pool", default="england.bdag-us.org")
    ap.add_argument("--port", type=int, default=3334)
    ap.add_argument("--backup-pool", default="", help="second pool, used while the main pool gives no work")
    ap.add_argument("--backup-port", type=int, default=3334)
    ap.add_argument("--power", type=int, default=100, help="GPU duty cycle in percent (1-100)")
    ap.add_argument("--game-power", type=int, default=0, help="duty cycle while a game runs (0 = pause)")
    ap.add_argument("--max-temp", type=int, default=0,
                    help="keep the card's core and memory at or under this many degrees C by lowering power (0 = off)")
    ap.add_argument("--diff-scale", type=float, default=0, help="pool difficulty scale; default: chosen for the pool")
    ap.add_argument("--seconds", type=int, default=0, help="stop after this many seconds (0 = run until Ctrl+C)")
    ap.add_argument("--device", default=None, help="part of the OpenCL device name")
    ap.add_argument("--list-devices", action="store_true")
    ap.add_argument("--benchmark", action="store_true", help="measure this card and exit (no pool connection)")
    ap.add_argument("--retune", action="store_true", help="measure kernel settings again")
    ap.add_argument("--no-ping", action="store_true", help="do not send the anonymous 'miner started' ping")
    a = ap.parse_args()
    if a.list_devices:
        for d in list_devices():
            print(f"{d.name} | {d.global_mem_size >> 20} MB | {d.platform.name}")
        return
    if a.benchmark:
        dev = pick_device(a.device)
        gap, batch, _ = autotune(dev, True)
        g = Gpu(dev, gap, batch)
        g.self_test()
        print(f"{dev.name}: {g.rate(5) / 1e6:.3f} MH/s (lookup gap {gap}, batch {batch}), self-test passed")
        return
    if not a.address or not valid_address(a.address):
        raise SystemExit("Give your payout address: python gpuminer.py 0x... (42 characters)")
    if not a.no_ping:
        usage_ping()
    mine(a.address, a.pool, a.port, min(100, max(1, a.power)), min(100, max(0, a.game_power)), a.diff_scale,
         a.seconds, a.device, retune=a.retune, backup_host=a.backup_pool, backup_port=a.backup_port,
         max_temp=a.max_temp)


if __name__ == "__main__":
    main()
