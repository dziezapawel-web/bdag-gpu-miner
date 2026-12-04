"""Runs the GPU miner in the background with an icon in the system tray (next to the clock)
and an optional small always-on-top widget showing how much has been mined.

Start with start-miner.cmd (or: .venv\\Scripts\\pythonw.exe widget.pyw).
Tray icon: left click shows/hides the widget, right click opens the menu (pause, quit).
Settings live in config.json next to this file. The interface is English, or Polish on a Polish system
("lang": "en" / "pl" in config.json overrides that).
"""
import json, locale, os, subprocess, sys, threading, time, urllib.request, webbrowser
from datetime import datetime, timezone
import tkinter as tk
from tkinter import simpledialog, messagebox
import pystray
from PIL import Image, ImageDraw
import gpuminer

CONFIG = os.path.join(gpuminer.DATA, "config.json")
POOL_API = "https://stats.bdag-us.org/api/miner/"
BDAGNODE_API = "https://bdagnode.org/pool/api/miner/"  # same answer shape, static files


def pool_api(pool):
    """Address of the miner-balance API for pools we know how to read, else None."""
    if "bdag-us.org" in pool:
        return POOL_API
    if "bdagnode.org" in pool:
        return BDAGNODE_API
    return None

RPC_URL = "https://rpc.bdagnode.org"   # read-only balance lookup in direct mode
DIRECT_PORT = 3335                     # bdagnode.org direct mode: the network pays blocks straight to the address


def is_direct(cfg):
    return "bdagnode.org" in cfg.get("pool", "") and int(cfg.get("port") or 0) == DIRECT_PORT


def wallet_balance(address):
    """Balance of the address on the chain, in BDAG (a read-only question to the public RPC)."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_getBalance", "params": [address, "latest"]}).encode()
    req = urllib.request.Request(RPC_URL, body, {"content-type": "application/json", "User-Agent": "bdag-gpu-miner"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return int(json.load(resp)["result"], 16) / 1e18


POOL_MINER_PAGE = "https://stats.bdag-us.org/#/miner/"  # balance is shown only for the BDAG-US pool
DEFAULTS = {"address": "", "pool": "england.bdag-us.org", "port": 3334, "backup_pool": "", "backup_port": 3334,
            "power": 100, "game_power": 0, "max_temp": 0,
            "games": ["League of Legends.exe"], "lang": "", "usage_ping": True,
            "x": None, "y": None, "show_widget": False}

BG, CARD, TEXT, MUTED, ACCENT, WARN = "#0f1420", "#182033", "#e8ecf5", "#8792a8", "#4ade80", "#fbbf24"

PL = {
    "BDAG Miner": "Koparka BDAG",
    "Your 0x payout address:": "Adres 0x, na który ma kopać karta:",
    "That is not a valid 0x address (42 characters).": "To nie jest poprawny adres 0x (42 znaki).",
    "MINED": "WYKOPANE",
    "WALLET": "PORTFEL",
    "Wallet: {} BDAG": "Portfel: {} BDAG",
    "direct mode · since start {}": "tryb bezpośredni · od startu {}",
    "direct mode · balance not read yet": "tryb bezpośredni · saldo jeszcze nieodczytane",
    "Mined: {} BDAG": "Wykopane: {} BDAG",
    "Mined: —": "Wykopane: —",
    "Starting…": "Uruchamianie…",
    "Connecting to the pool…": "Łączenie z pulą…",
    "Mining · {}%": "Kopie · {}%",
    "Mining · {} MH/s": "Kopie · {} MH/s",
    "Backup pool · {}%": "Pula zapasowa · {}%",
    "Backup pool · {} MH/s": "Pula zapasowa · {} MH/s",
    "Paused · game running": "Pauza · gra w toku",
    "Paused": "Pauza",
    "Stopped": "Zatrzymana",
    "Error": "Błąd",
    "Error: {}": "Błąd: {}",
    "shares {}": "udziały {}",
    " · rej. {}": " · odrz. {}",
    "balance: see the pool's website": "saldo: sprawdź na stronie puli",
    "unpaid {} · paid {}": "do wypłaty {} · wypłacono {}",
    " · (old)": " · (stare)",
    "pool not responding": "pula nie odpowiada",
    "Hide widget": "Ukryj widżet",
    "Show widget": "Pokaż widżet",
    "Resume mining": "Wznów kopanie",
    "Pause": "Pauza",
    "Quit": "Zakończ",
    "Anonymous launch count": "Anonimowy licznik uruchomień",
    "Open settings folder": "Otwórz folder ustawień",
    "last payout {} BDAG · {}": "ostatnia wypłata {} BDAG · {}",
    "no payouts yet": "brak wypłat",
    "payout history ↗": "historia wypłat ↗",
    "Payout history": "Historia wypłat",
}
LANG = "en"


def T(text, *args):
    text = PL.get(text, text) if LANG == "pl" else text
    return text.format(*args) if args else text


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG, encoding="utf-8") as f:
            cfg.update(json.load(f))
    except (OSError, ValueError):
        pass
    return cfg


def save_config(cfg):
    with open(CONFIG, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


def payout_time(ts):
    """Pool timestamp (ISO, or UTC 'YYYY/MM/DD HH:MM:SS') as a local datetime, or None."""
    for parse in (datetime.fromisoformat, lambda s: datetime.strptime(s, "%Y/%m/%d %H:%M:%S")):
        try:
            t = parse(str(ts))
            return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone()
        except ValueError:
            pass
    return None


def fmt(n, digits=2):
    s = f"{n:,.{digits}f}"
    return s.replace(",", " ").replace(".", ",") if LANG == "pl" else s


WATCHDOG_EVERY = 30   # seconds between watchdog checks
WATCHDOG_CHECKS = 3   # checks in a row without a heartbeat before the app restarts itself


def restart_app():
    """Starts a fresh copy of this app and ends this one at once (a hung GPU call cannot be stopped otherwise)."""
    if getattr(sys, "frozen", False):        # the packaged BDAG Miner.exe
        cmd = [sys.executable] + sys.argv[1:]
    else:
        cmd = [sys.executable, os.path.abspath(sys.argv[0])] + sys.argv[1:]
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    subprocess.Popen(cmd, cwd=os.path.dirname(os.path.abspath(sys.argv[0])), creationflags=flags, close_fds=True)
    os._exit(0)


class Widget:
    def __init__(self):
        global LANG
        self.cfg = load_config()
        system = (locale.getlocale()[0] or "").lower()
        LANG = self.cfg["lang"] or ("pl" if system.startswith(("pl", "polish")) else "en")
        self.root = tk.Tk()
        self.root.withdraw()
        self.miner = gpuminer
        gpuminer.LOG_FILE = os.path.join(gpuminer.DATA, "miner.log")
        gpuminer.GAME_PROCESSES = list(self.cfg["games"])

        if not gpuminer.valid_address(self.cfg["address"]):
            addr = simpledialog.askstring(T("BDAG Miner"), T("Your 0x payout address:"), parent=self.root)
            addr = (addr or "").strip()
            if not gpuminer.valid_address(addr):
                messagebox.showerror(T("BDAG Miner"), T("That is not a valid 0x address (42 characters)."))
                raise SystemExit
            self.cfg["address"] = addr
            save_config(self.cfg)

        self.status = {}
        self.stop = threading.Event()
        self.balance = None  # dict from the pool API
        self.payouts = []
        self.balance_error = False
        self.error = None
        self.build()
        self.build_tray()
        if self.cfg["usage_ping"]:
            gpuminer.usage_ping()
        threading.Thread(target=self.run_miner, daemon=True).start()
        threading.Thread(target=self.poll_balance, daemon=True).start()
        threading.Thread(target=self.watchdog, daemon=True).start()
        self.refresh()

    # ---------------------------------------------------------------- widget
    def build(self):
        r = self.root
        r.title(T("BDAG Miner"))
        r.overrideredirect(True)
        try:
            r.attributes("-toolwindow", True)  # Windows: no button on the taskbar; the tray icon is the way in
        except tk.TclError:
            pass
        r.attributes("-topmost", True)
        r.attributes("-alpha", 0.94)
        r.configure(bg=BG)
        w, h = 250, 198
        x = self.cfg["x"] if self.cfg["x"] is not None else r.winfo_screenwidth() - w - 24
        y = self.cfg["y"] if self.cfg["y"] is not None else 24
        r.geometry(f"{w}x{h}+{x}+{y}")

        top = tk.Frame(r, bg=BG)
        top.pack(fill="x", padx=12, pady=(8, 0))
        self.dot = tk.Label(top, text="●", bg=BG, fg=MUTED, font=("Segoe UI", 9))
        self.dot.pack(side="left")
        self.state = tk.Label(top, text=T("Starting…"), bg=BG, fg=TEXT, font=("Segoe UI", 9, "bold"))
        self.state.pack(side="left", padx=(4, 0))
        close = tk.Label(top, text="✕", bg=BG, fg=MUTED, font=("Segoe UI", 10), cursor="hand2")
        close.pack(side="right")
        close.bind("<Button-1>", lambda e: self.set_visible(False))  # hides to the tray; mining goes on
        self.pause_btn = tk.Label(top, text="⏸", bg=BG, fg=MUTED, font=("Segoe UI", 10), cursor="hand2")
        self.pause_btn.pack(side="right", padx=(0, 8))
        self.pause_btn.bind("<Button-1>", lambda e: self.toggle_pause())

        self.mined_label = tk.Label(r, text=T("WALLET") if is_direct(self.cfg) else T("MINED"), bg=BG, fg=MUTED,
                                    font=("Segoe UI", 7, "bold"))
        self.mined_label.pack(anchor="w", padx=12, pady=(8, 0))
        self.earned = tk.Label(r, text="—", bg=BG, fg=TEXT, font=("Segoe UI", 20, "bold"))
        self.earned.pack(anchor="w", padx=12)
        self.sub = tk.Label(r, text="", bg=BG, fg=MUTED, font=("Segoe UI", 8))
        self.sub.pack(anchor="w", padx=12)
        self.payout = tk.Label(r, text="", bg=BG, fg=MUTED, font=("Segoe UI", 8))
        self.payout.pack(anchor="w", padx=12)

        card = tk.Frame(r, bg=CARD)
        card.pack(fill="x", padx=12, pady=(8, 0))
        self.rate = tk.Label(card, text="— MH/s", bg=CARD, fg=TEXT, font=("Segoe UI", 9, "bold"))
        self.rate.pack(side="left", padx=8, pady=5)
        self.shares = tk.Label(card, text="", bg=CARD, fg=MUTED, font=("Segoe UI", 8))
        self.shares.pack(side="right", padx=8)

        a = self.cfg["address"]
        bottom = tk.Frame(r, bg=BG)
        bottom.pack(fill="x", padx=12, pady=(5, 0))
        self.foot = tk.Label(bottom, text=f"{a[:6]}…{a[-4:]}", bg=BG, fg=MUTED, font=("Segoe UI", 7))
        self.foot.pack(side="left")
        self.history = tk.Label(bottom, text=T("payout history ↗"), bg=BG, fg="#38bdf8", font=("Segoe UI", 8), cursor="hand2")
        self.history.bind("<Button-1>", lambda e: self.open_history())

        for wdg in (r, top, self.state, self.earned, self.sub, card, self.rate, self.foot):
            wdg.bind("<ButtonPress-1>", self.drag_start)
            wdg.bind("<B1-Motion>", self.drag_move)
            wdg.bind("<ButtonRelease-1>", self.drag_end)
        if self.cfg["show_widget"]:
            r.deiconify()

    def drag_start(self, e):
        self._drag = (e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y())

    def drag_move(self, e):
        self.root.geometry(f"+{e.x_root - self._drag[0]}+{e.y_root - self._drag[1]}")

    def drag_end(self, e):
        self.cfg["x"], self.cfg["y"] = self.root.winfo_x(), self.root.winfo_y()
        save_config(self.cfg)

    def set_visible(self, visible):
        self.cfg["show_widget"] = visible
        save_config(self.cfg)
        if visible:
            self.root.deiconify()
            self.root.attributes("-topmost", True)
        else:
            self.root.withdraw()

    def open_history(self):
        webbrowser.open(POOL_MINER_PAGE + self.cfg["address"])

    def toggle_ping(self):
        self.cfg["usage_ping"] = not self.cfg["usage_ping"]
        save_config(self.cfg)

    def toggle_pause(self):
        self.status["paused"] = not self.status.get("paused")

    def quit(self):
        self.stop.set()
        self.tray.stop()
        self.root.after(1800, self.root.destroy)  # give the miner a moment to close the pool connection

    # ---------------------------------------------------------------- tray
    @staticmethod
    def tray_image(color):
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.ellipse((4, 4, 60, 60), fill="#182033", outline=color, width=6)
        d.polygon([(32, 16), (46, 32), (32, 48), (18, 32)], fill=color)  # a small diamond
        return img

    def build_tray(self):
        ui = lambda fn: (lambda icon=None, item=None: self.root.after(0, fn))  # tray callbacks run on another thread
        self.tray_color = None
        self.tray = pystray.Icon("bdag-miner", self.tray_image(MUTED), T("BDAG Miner"), menu=pystray.Menu(
            pystray.MenuItem(lambda item: self.summary()[0], None, enabled=False),
            pystray.MenuItem(lambda item: self.summary()[1], None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(lambda item: T("Hide widget") if self.cfg["show_widget"] else T("Show widget"),
                             ui(lambda: self.set_visible(not self.cfg["show_widget"])), default=True),
            pystray.MenuItem(lambda item: T("Resume mining") if self.status.get("paused") else T("Pause"),
                             ui(self.toggle_pause)),
            pystray.MenuItem(T("Payout history"), ui(self.open_history),
                             visible=lambda item: "bdag-us.org" in self.cfg["pool"]),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(T("Anonymous launch count"), ui(self.toggle_ping),
                             checked=lambda item: bool(self.cfg["usage_ping"])),
            pystray.MenuItem(T("Open settings folder"), ui(lambda: os.startfile(gpuminer.DATA))),
            pystray.MenuItem(T("Quit"), ui(self.quit)),
        ))
        self.tray.run_detached()

    def summary(self):
        """(mined line, state line) for the tray menu and tooltip."""
        b, s = self.balance, self.status
        if is_direct(self.cfg):
            w = getattr(self, "wallet", None)
            mined = T("Wallet: {} BDAG", fmt(w)) if w is not None else T("Mined: —")
            b = None
        try:
            if not is_direct(self.cfg):
                mined = T("Mined: {} BDAG", fmt(float(b.get("earned", 0)))) if b else T("Mined: —")
        except (TypeError, ValueError):
            mined = T("Mined: —")
        if self.error:
            return mined, T("Error")
        mining = "Backup pool · {} MH/s" if s.get("on_backup") else "Mining · {} MH/s"
        state = {"mining": T(mining, fmt(s.get("rate", 0) / 1e6)), "game": T("Paused · game running"),
                 "paused": T("Paused"), "connecting": T("Connecting to the pool…"),
                 "stopped": T("Stopped")}.get(s.get("state"), T("Starting…"))
        return mined, state

    # ---------------------------------------------------------------- work
    def run_miner(self):
        c = self.cfg
        try:
            self.miner.mine(c["address"], c["pool"], c["port"], c["power"], c["game_power"],
                            status=self.status, stop=self.stop,
                            backup_host=c.get("backup_pool"), backup_port=c.get("backup_port") or 3334,
                            max_temp=int(c.get("max_temp") or 0))
        except BaseException as e:  # shown in the widget; details go to miner.log
            self.error = str(e)[:60] or type(e).__name__
            self.miner.log(f"miner stopped with an error: {e!r}")

    def watchdog(self):
        """Restarts the app when the mining loop stops (its heartbeat has not moved for WATCHDOG_CHECKS checks).

        After Windows sleep an OpenCL call can block forever: the widget keeps running, the card does nothing.
        The checks count this thread's own wake-ups, so the hours spent asleep do not count on their own.
        """
        last, still = None, 0
        while not self.stop.wait(WATCHDOG_EVERY):
            beat = self.status.get("beat")
            if beat is None or self.status.get("state") == "stopped":
                continue  # not started yet (first-run tuning, self-test) or stopped on purpose
            still = still + 1 if beat == last else 0
            last = beat
            if still >= WATCHDOG_CHECKS:
                self.miner.log(f"mining loop has not moved for {WATCHDOG_EVERY * WATCHDOG_CHECKS}s "
                               "(the graphics driver probably hung after sleep) - restarting the miner")
                restart_app()

    def poll_balance(self):
        while not self.stop.is_set():
            api = pool_api(self.cfg["pool"])
            if is_direct(self.cfg):
                # direct mode has no pool account: show what is really on the address
                try:
                    self.wallet = wallet_balance(self.cfg["address"])
                    if getattr(self, "wallet_start", None) is None:
                        self.wallet_start = self.wallet
                    self.balance_error = False
                except (OSError, ValueError, KeyError, TypeError):
                    self.balance_error = True
            elif api:
                try:
                    req = urllib.request.Request(api + self.cfg["address"].lower(), headers={"User-Agent": "bdag-gpu-miner"})
                    with urllib.request.urlopen(req, timeout=15) as resp:
                        data = json.load(resp)
                    self.balance = data.get("balance")
                    self.payouts = data.get("payouts") or []
                    self.balance_error = False
                except (OSError, ValueError):
                    self.balance_error = True
            self.stop.wait(60)

    def refresh(self):
        s = self.status
        state = "error" if self.error else s.get("state", "starting")
        pct = s.get("game_power") if s.get("game") else s.get("power", 100)
        label, color = {
            "starting": (T("Starting…"), MUTED),
            "connecting": (T("Connecting to the pool…"), WARN),
            # yellow while on the backup pool: it works, but the main pool is not giving work
            "mining": (T("Backup pool · {}%", pct), WARN) if s.get("on_backup") else (T("Mining · {}%", pct), ACCENT),
            "game": (T("Paused · game running"), WARN),
            "paused": (T("Paused"), WARN),
            "stopped": (T("Stopped"), MUTED),
            "error": (T("Error: {}", self.error), "#f87171"),
        }[state]
        self.state.config(text=label)
        self.dot.config(fg=color)
        if color != self.tray_color:
            self.tray_color = color
            self.tray.icon = self.tray_image(color)
        self.tray.title = " · ".join(self.summary())[:120]
        self.tray.update_menu()
        self.pause_btn.config(text="▶" if s.get("paused") else "⏸")
        self.rate.config(text=f"{fmt(s.get('rate', 0) / 1e6)} MH/s" + (f" · {s['temp']}°C" if s.get('temp') else ""))
        rej = s.get("rejected", 0)
        self.shares.config(text=T("shares {}", s.get("accepted", 0)) + (T(" · rej. {}", rej) if rej else ""))

        b = self.balance
        if is_direct(self.cfg):
            b = None
            w = getattr(self, "wallet", None)
            if w is None:
                self.earned.config(text="—")
                self.sub.config(text=T("direct mode · balance not read yet"))
            else:
                self.earned.config(text=f"{fmt(w)} BDAG")
                self.sub.config(text=T("direct mode · since start {}", f"{w - self.wallet_start:+,.2f}".replace(",", " "))
                                     + (T(" · (old)") if self.balance_error else ""))
        elif not pool_api(self.cfg["pool"]):
            self.earned.config(text="—")
            self.sub.config(text=T("balance: see the pool's website"))
        elif b:
            try:
                self.earned.config(text=f"{fmt(float(b.get('earned', 0)))} BDAG")
                self.sub.config(text=T("unpaid {} · paid {}", fmt(float(b.get("unpaid", 0))), fmt(float(b.get("paid", 0))))
                                     + (T(" · (old)") if self.balance_error else ""))
            except (TypeError, ValueError):
                pass
        elif self.balance_error:
            self.sub.config(text=T("pool not responding"))
        if "bdag-us.org" in self.cfg["pool"] and b:
            dated = [(payout_time(p.get("ts")), p) for p in self.payouts]
            dated = [d for d in dated if d[0]]
            if dated:
                when, last = max(dated, key=lambda d: d[0])
                try:
                    self.payout.config(text=T("last payout {} BDAG · {}", fmt(float(last.get("amount", 0))), when.strftime("%d.%m %H:%M")))
                except (TypeError, ValueError):
                    pass
            else:
                self.payout.config(text=T("no payouts yet"))
            self.history.pack(side="right")
        if not self.stop.is_set():
            self.root.after(1000, self.refresh)


if __name__ == "__main__":
    Widget().root.mainloop()
