"""
Roblox Manager v2 (Windows, Python 3.8+)

Features
  - Sign in through the real Roblox login page (handles captcha / 2FA)
  - Saved accounts, encrypted with Windows DPAPI
  - One-click launch into any place, multi-instance supported
  - Game finder (search by keyword, sorted by live players)
  - Live CPU / RAM / GPU tracker + per-Roblox-instance usage
  - Boost tab: low-graphics preset, focus priority, background RAM trimming
  - Windows & AFK tab: grid auto-arrange, focus mode, anti-AFK
  - Copyable Place IDs (button, right-click menu, Ctrl+C) and auto-saved settings
  - Instances tab: live list of every running Roblox window, select to focus/minimize/close
  - Multi-select accounts (select some / all) and launch in order with a custom delay
  - RAM limiter: auto-trim each instance above a set MB, trim-now buttons
  - Anti-AFK real-input mode (focuses each window briefly; background posting rarely works)

Install (once):
    pip install pywebview psutil
Run:
    python roblox_manager_v2.py
"""
import csv
import ctypes
import ctypes.wintypes as wt
import json
import math
import os
import random
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.error
import urllib.parse
import urllib.request
import uuid
from tkinter import messagebox, simpledialog, ttk

DATA_DIR = os.path.join(os.environ.get("APPDATA", "."), "RbxAcctMgr")
DATA_FILE = os.path.join(DATA_DIR, "accounts.dat")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
ALL_LABEL = "All accounts"
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW
ROBLOX_PROCS = {"robloxplayerbeta.exe", "windows10universal.exe"}


# ======================================================================
# Sign-in window (runs in its own process:  script.py --login)
# ======================================================================
def login_window():
    try:
        import webview
    except ImportError:
        sys.stderr.write("pywebview is not installed. Run: pip install pywebview")
        return

    window = webview.create_window("Sign in to Roblox", "https://www.roblox.com/login",
                                   width=480, height=720)

    def watch():
        time.sleep(2)
        while True:
            time.sleep(1.5)
            try:
                for jar in window.get_cookies():
                    if ".ROBLOSECURITY" in jar:
                        print(jar[".ROBLOSECURITY"].value, flush=True)
                        window.destroy()
                        return
            except Exception:
                return  # window closed

    # private_mode (default) keeps each sign-in separate from the last one
    webview.start(watch, private_mode=True)


# ======================================================================
# Encrypted storage (Windows DPAPI)
# ======================================================================
class BLOB(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _to_blob(data):
    buf = ctypes.create_string_buffer(data, len(data))
    return BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _dpapi(data, encrypt):
    inp, _keep = _to_blob(data)
    out = BLOB()
    fn = ctypes.windll.crypt32.CryptProtectData if encrypt else ctypes.windll.crypt32.CryptUnprotectData
    if not fn(ctypes.byref(inp), None, None, None, None, 0, ctypes.byref(out)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def load_accounts():
    try:
        with open(DATA_FILE, "rb") as f:
            return json.loads(_dpapi(f.read(), False).decode())
    except Exception:
        return []


def save_accounts(accounts):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(DATA_FILE, "wb") as f:
        f.write(_dpapi(json.dumps(accounts).encode(), True))


def load_settings():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def store_settings(data):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except Exception:
        pass


# ======================================================================
# Multi-instance + Roblox web calls
# ======================================================================
_mutex = None


_k32 = None
_last_launch = [0.0]
LAUNCH_GAP = 8  # seconds between launches; Roblox misbehaves if started too fast


def hold_singleton_mutex():
    """Returns True if we own the lock. False means Roblox was already running (it owns it)."""
    global _mutex, _k32
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateMutexW.restype = wt.HANDLE
    _mutex = _k32.CreateMutexW(None, True, "ROBLOX_singletonMutex")
    return ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS


def _get_json(url, cookie=None, timeout=15):
    h = {"User-Agent": UA}
    if cookie:
        h["Cookie"] = f".ROBLOSECURITY={cookie}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
        return json.loads(r.read())


def whoami(cookie):
    return _get_json("https://users.roblox.com/v1/users/authenticated", cookie)


def get_auth_ticket(cookie):
    url = "https://auth.roblox.com/v1/authentication-ticket"
    base = {"Cookie": f".ROBLOSECURITY={cookie}", "User-Agent": UA,
            "Referer": "https://www.roblox.com/", "Content-Type": "application/json"}
    csrf = None
    for _ in range(2):
        h = dict(base)
        if csrf:
            h["X-CSRF-TOKEN"] = csrf
        try:
            with urllib.request.urlopen(
                    urllib.request.Request(url, data=b"{}", headers=h, method="POST"), timeout=15) as r:
                t = r.headers.get("rbx-authentication-ticket")
                if t:
                    return t
        except urllib.error.HTTPError as e:
            csrf = e.headers.get("x-csrf-token")
            if e.code != 403 or not csrf:
                raise
    raise RuntimeError("No auth ticket (cookie expired? sign in again).")


def launch(cookie, place_id):
    ticket = get_auth_ticket(cookie)
    tracker = random.randint(10_000_000_000, 99_999_999_999)
    launcher = ("https://assetgame.roblox.com/game/PlaceLauncher.ashx?request=RequestGame"
                f"&browserTrackerId={tracker}&placeId={place_id}&isPlayTogetherGame=false")
    uri = (f"roblox-player:1+launchmode:play+gameinfo:{ticket}"
           f"+launchtime:{int(time.time() * 1000)}"
           f"+placelauncherurl:{urllib.parse.quote(launcher, safe='')}"
           f"+browsertrackerid:{tracker}+robloxLocale:en_us+gameLocale:en_us+channel:+LaunchExp:InApp")
    os.startfile(uri)


def search_games(keyword):
    """Returns list of dicts: name, players, like_pct, place_id."""
    results = []
    try:  # current search API
        q = urllib.parse.urlencode({"searchQuery": keyword, "sessionId": str(uuid.uuid4()),
                                    "pageType": "all"})
        data = _get_json("https://apis.roblox.com/search-api/omni-search?" + q)
        for grp in data.get("searchResults", []):
            if grp.get("contentGroupType") != "Game":
                continue
            for g in grp.get("contents", []):
                up, down = g.get("totalUpVotes") or 0, g.get("totalDownVotes") or 0
                results.append({"name": g.get("name", "?"), "players": g.get("playerCount") or 0,
                                "like_pct": round(100 * up / (up + down)) if up + down else None,
                                "place_id": g.get("rootPlaceId")})
    except Exception:
        pass
    if not results:  # legacy fallback
        try:
            q = urllib.parse.urlencode({"model.keyword": keyword})
            data = _get_json("https://games.roblox.com/v1/games/list?" + q)
            for g in data.get("games", []):
                up, down = g.get("totalUpVotes") or 0, g.get("totalDownVotes") or 0
                results.append({"name": g.get("name", "?"), "players": g.get("playerCount") or 0,
                                "like_pct": round(100 * up / (up + down)) if up + down else None,
                                "place_id": g.get("placeId")})
        except Exception:
            pass
    results = [r for r in results if r["place_id"]]
    results.sort(key=lambda r: r["players"], reverse=True)
    return results


# ======================================================================
# System stats (CPU / RAM / GPU / Roblox instances)
# ======================================================================
class MEMSTAT(ctypes.Structure):
    _fields_ = [("dwLength", wt.DWORD), ("dwMemoryLoad", wt.DWORD),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]


class FT(ctypes.Structure):
    _fields_ = [("lo", wt.DWORD), ("hi", wt.DWORD)]


def _ft(f):
    return (f.hi << 32) | f.lo


def cpu_times():
    idle, kern, user = FT(), FT(), FT()
    ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user))
    return _ft(idle), _ft(kern) + _ft(user)  # kernel time already includes idle


def ram_info():
    m = MEMSTAT()
    m.dwLength = ctypes.sizeof(MEMSTAT)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
    total, avail = m.ullTotalPhys, m.ullAvailPhys
    return (total - avail) / 2**30, total / 2**30, m.dwMemoryLoad


def gpu_info():
    """(util %, vram_used_gb, vram_total_gb, name). Fields may be None."""
    try:  # NVIDIA
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=utilization.gpu,memory.used,memory.total,name",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=4, creationflags=NO_WINDOW)
        if out.returncode == 0 and out.stdout.strip():
            u, mu, mt, name = [x.strip() for x in out.stdout.strip().splitlines()[0].split(",", 3)]
            return float(u), float(mu) / 1024, float(mt) / 1024, name
    except Exception:
        pass
    try:  # AMD / Intel / any GPU via Windows performance counters
        out = subprocess.run(["typeperf", r"\GPU Engine(*)\Utilization Percentage", "-sc", "1"],
                             capture_output=True, text=True, timeout=8, creationflags=NO_WINDOW)
        rows = list(csv.reader(out.stdout.strip().splitlines()))
        header, values = rows[0], rows[1]
        total = sum(float(v) for h, v in zip(header[1:], values[1:])
                    if "engtype_3D" in h and v.strip())
        return min(total, 100.0), None, None, None
    except Exception:
        return None, None, None, None


class StatsThread(threading.Thread):
    def __init__(self, callback):
        super().__init__(daemon=True)
        self.callback = callback
        self.running = True
        self.procs = {}
        try:
            import psutil
            self.psutil = psutil
        except ImportError:
            self.psutil = None

    def roblox_usage(self):
        if not self.psutil:
            return None
        ps = self.psutil
        alive = {}
        for p in ps.process_iter(["name"]):
            if (p.info["name"] or "").lower() in ROBLOX_PROCS:
                alive[p.pid] = self.procs.get(p.pid) or p
        self.procs = alive
        cpus, ram = 0.0, 0
        for p in alive.values():
            try:
                cpus += p.cpu_percent(None) / (os.cpu_count() or 1)
                ram += p.memory_info().rss
            except Exception:
                pass
        return len(alive), cpus, ram / 2**30

    def run(self):
        prev = cpu_times()
        while self.running:
            time.sleep(1.5)
            now = cpu_times()
            d_idle, d_total = now[0] - prev[0], now[1] - prev[1]
            prev = now
            cpu = max(0.0, min(100.0, 100 * (1 - d_idle / d_total))) if d_total else 0.0
            used, total, pct = ram_info()
            self.callback({"cpu": cpu, "ram_used": used, "ram_total": total, "ram_pct": pct,
                           "gpu": gpu_info(), "roblox": self.roblox_usage(),
                           "has_psutil": self.psutil is not None})


# ======================================================================
# Performance boost (safe: Roblox's own settings + process priority only)
# ======================================================================
GBS = os.path.join(os.environ.get("LOCALAPPDATA", "."), "Roblox", "GlobalBasicSettings_13.xml")


def roblox_running():
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq RobloxPlayerBeta.exe"],
                             capture_output=True, text=True, creationflags=NO_WINDOW).stdout
        return "RobloxPlayerBeta.exe" in out
    except Exception:
        return False


def apply_low_graphics(fps_cap):
    """Edits Roblox's own settings file (same values as the in-game menu). Backs it up first."""
    import re
    import shutil
    if not os.path.exists(GBS):
        raise FileNotFoundError("Roblox settings file not found. Launch Roblox once first.")
    if not os.path.exists(GBS + ".bak"):
        shutil.copy(GBS, GBS + ".bak")
    with open(GBS, encoding="utf-8") as f:
        txt = f.read()
    changed = []
    for name, val in (("GraphicsQualityLevel", 1), ("SavedQualityLevel", 1), ("FramerateCap", fps_cap)):
        pat = re.compile(r'(<(?:int|token)\s+name="%s">)[^<]*(</)' % name)
        txt, n = pat.subn(r"\g<1>%s\g<2>" % val, txt)
        if n:
            changed.append(name)
    with open(GBS, "w", encoding="utf-8") as f:
        f.write(txt)
    return changed


def restore_graphics():
    import shutil
    if not os.path.exists(GBS + ".bak"):
        raise FileNotFoundError("No backup found.")
    shutil.copy(GBS + ".bak", GBS)


def foreground_pid():
    hwnd = ctypes.windll.user32.GetForegroundWindow()
    pid = wt.DWORD()
    ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def trim_working_set(pid):
    """Asks Windows to page out idle memory of a process. Returns False if access is denied."""
    k32, ps = ctypes.windll.kernel32, ctypes.windll.psapi
    k32.OpenProcess.restype = wt.HANDLE
    k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    ps.EmptyWorkingSet.argtypes = [wt.HANDLE]
    k32.CloseHandle.argtypes = [wt.HANDLE]
    h = k32.OpenProcess(0x0100 | 0x0400, False, pid)  # SET_QUOTA | QUERY_INFO
    if not h:
        return False
    ok = bool(ps.EmptyWorkingSet(h))
    k32.CloseHandle(h)
    return ok


class _LUID(ctypes.Structure):
    _fields_ = [("Low", wt.DWORD), ("High", wt.LONG)]


class _LUIDATTR(ctypes.Structure):
    _fields_ = [("Luid", _LUID), ("Attr", wt.DWORD)]


class _TOKPRIV(ctypes.Structure):
    _fields_ = [("Count", wt.DWORD), ("Priv", _LUIDATTR * 1)]


def system_trim_working_sets():
    """Admin only. Same as RAMMap > Empty > Working Sets (Windows does it, trims every app)."""
    try:
        if not ctypes.windll.shell32.IsUserAnAdmin():
            return False, "System-wide trim needs Administrator: restart the manager as admin."
        k32, adv = ctypes.windll.kernel32, ctypes.windll.advapi32
        k32.GetCurrentProcess.restype = wt.HANDLE
        k32.CloseHandle.argtypes = [wt.HANDLE]
        adv.OpenProcessToken.argtypes = [wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE)]
        adv.LookupPrivilegeValueW.argtypes = [wt.LPCWSTR, wt.LPCWSTR, ctypes.POINTER(_LUID)]
        adv.AdjustTokenPrivileges.argtypes = [wt.HANDLE, wt.BOOL, ctypes.POINTER(_TOKPRIV),
                                              wt.DWORD, ctypes.c_void_p, ctypes.c_void_p]
        token = wt.HANDLE()
        if not adv.OpenProcessToken(k32.GetCurrentProcess(), 0x28, ctypes.byref(token)):
            return False, "Could not open the process token."
        tp = _TOKPRIV()
        tp.Count = 1
        tp.Priv[0].Attr = 2  # SE_PRIVILEGE_ENABLED
        adv.LookupPrivilegeValueW(None, "SeProfileSingleProcessPrivilege", ctypes.byref(tp.Priv[0].Luid))
        adv.AdjustTokenPrivileges(token, False, ctypes.byref(tp), 0, None, None)
        k32.CloseHandle(token)
        cmd = ctypes.c_int(2)  # MemoryEmptyWorkingSets
        status = ctypes.windll.ntdll.NtSetSystemInformation(80, ctypes.byref(cmd), ctypes.sizeof(cmd))
        if status == 0:
            return True, "Trimmed working sets system-wide."
        return False, f"Windows refused the trim (status {status & 0xFFFFFFFF:#x})."
    except Exception as e:
        return False, f"System trim failed: {e}"


class BoostThread(threading.Thread):
    """Gives the focused Roblox window priority; throttles/trims background instances."""

    def __init__(self):
        super().__init__(daemon=True)
        self.running = True
        self.throttle = False
        self.trim = False
        self.limit_on = False
        self.limit_mb = 500
        self.limit_focused = False
        self.notify = None
        self.fail = 0
        self.warned = False

    def run(self):
        try:
            import psutil
        except ImportError:
            return
        while self.running:
            time.sleep(4)
            if not (self.throttle or self.trim or self.limit_on):
                continue
            fg = foreground_pid()
            for p in psutil.process_iter(["name"]):
                if (p.info["name"] or "").lower() not in ROBLOX_PROCS:
                    continue
                try:
                    focused = p.pid == fg
                    if self.throttle:
                        p.nice(psutil.ABOVE_NORMAL_PRIORITY_CLASS if focused
                               else psutil.BELOW_NORMAL_PRIORITY_CLASS)
                    do_trim = self.trim and not focused
                    if self.limit_on and (not focused or self.limit_focused):
                        if p.memory_info().rss / 2**20 > self.limit_mb:
                            do_trim = True
                    if do_trim:
                        if trim_working_set(p.pid):
                            self.fail = 0
                        else:
                            self.fail += 1
                            if self.fail >= 3 and not self.warned and self.notify:
                                self.warned = True
                                self.notify("RAM trim is blocked for Roblox processes. Try "
                                            "'System-wide trim' on the Boost tab (run as Administrator).")
                except Exception:
                    pass


# ======================================================================
# Window management + anti-AFK (plain Windows window messages, no injection)
# ======================================================================
_u = None


def u32():
    global _u
    if _u is None:
        _u = ctypes.windll.user32
        _u.GetForegroundWindow.restype = wt.HWND
        _u.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        _u.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
        _u.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int,
                                    ctypes.c_int, ctypes.c_int, wt.UINT]
        _u.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        _u.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        _u.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        _u.IsWindowVisible.argtypes = [wt.HWND]
        _u.IsIconic.argtypes = [wt.HWND]
        _u.SetForegroundWindow.argtypes = [wt.HWND]
        _u.BringWindowToTop.argtypes = [wt.HWND]
    return _u


WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)


def roblox_windows():
    """Visible Roblox player windows, oldest first (launch order)."""
    u, found = u32(), []

    def cb(hwnd, _):
        buf = ctypes.create_unicode_buffer(64)
        u.GetClassNameW(hwnd, buf, 64)
        if buf.value == "WINDOWSCLIENT" and u.IsWindowVisible(hwnd):
            found.append(hwnd)
        return True

    u.EnumWindows(WNDENUMPROC(cb), 0)

    def age(hwnd):
        pid = wt.DWORD()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        try:
            import psutil
            return psutil.Process(pid.value).create_time()
        except Exception:
            return pid.value

    return sorted(found, key=age)


def tile_windows(hwnds):
    if not hwnds:
        return
    u = u32()
    r = wt.RECT()
    u.SystemParametersInfoW(0x0030, 0, ctypes.byref(r), 0)  # SPI_GETWORKAREA
    x0, y0, w, h = r.left, r.top, r.right - r.left, r.bottom - r.top
    n = len(hwnds)
    cols = math.ceil(math.sqrt(n))
    rows = math.ceil(n / cols)
    cw, ch = w // cols, h // rows
    for i, hw in enumerate(hwnds):  # left-to-right, top-to-bottom, in launch order
        row, col = divmod(i, cols)
        u.ShowWindow(hw, 9)  # SW_RESTORE
        u.SetWindowPos(hw, None, x0 + col * cw, y0 + row * ch, cw, ch, 0x0004 | 0x0040)


def _lp(x, y):
    return (max(0, y) << 16) | (max(0, x) & 0xFFFF)


def afk_ping(hwnd, mode):
    """One small, harmless input delivered straight to that window (works in background)."""
    u = u32()
    r = wt.RECT()
    u.GetClientRect(hwnd, ctypes.byref(r))
    cx, cy = r.right // 2, r.bottom // 2
    if mode == "jump":
        u.PostMessageW(hwnd, 0x0100, 0x20, 1 | (0x39 << 16))                       # Space down
        time.sleep(random.uniform(0.06, 0.14))
        u.PostMessageW(hwnd, 0x0101, 0x20, 1 | (0x39 << 16) | (1 << 30) | (1 << 31))  # Space up
    elif mode == "jiggle":
        for _ in range(3):
            u.PostMessageW(hwnd, 0x0200, 0, _lp(cx + random.randint(-40, 40), cy + random.randint(-40, 40)))
            time.sleep(random.uniform(0.04, 0.1))
    else:  # click
        x, y = cx + random.randint(-30, 30), cy + random.randint(-30, 30)
        u.PostMessageW(hwnd, 0x0200, 0, _lp(x, y))
        time.sleep(0.05)
        u.PostMessageW(hwnd, 0x0201, 1, _lp(x, y))
        time.sleep(random.uniform(0.05, 0.12))
        u.PostMessageW(hwnd, 0x0202, 0, _lp(x, y))


class _KI(ctypes.Structure):
    _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _MI(ctypes.Structure):
    _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD),
                ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _IU(ctypes.Union):
    _fields_ = [("ki", _KI), ("mi", _MI)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("u", _IU)]


class _LASTINPUT(ctypes.Structure):
    _fields_ = [("cbSize", wt.UINT), ("dwTime", wt.DWORD)]


def _send(*inputs):
    arr = (_INPUT * len(inputs))(*inputs)
    u32().SendInput(len(inputs), arr, ctypes.sizeof(_INPUT))


def _key(scan, up=False):
    i = _INPUT(1)
    i.u.ki = _KI(0, scan, 0x0008 | (0x0002 if up else 0), 0, 0)  # SCANCODE (+KEYUP)
    return i


def _mouse(dx, dy, flags):
    i = _INPUT(0)
    i.u.mi = _MI(dx, dy, 0, flags, 0, 0)
    return i


def user_idle_seconds():
    li = _LASTINPUT()
    li.cbSize = ctypes.sizeof(li)
    u32().GetLastInputInfo(ctypes.byref(li))
    return ((ctypes.windll.kernel32.GetTickCount() - li.dwTime) & 0xFFFFFFFF) / 1000.0


def force_foreground(hwnd):
    u, k32 = u32(), ctypes.windll.kernel32
    u.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
    fg = u.GetForegroundWindow()
    cur = k32.GetCurrentThreadId()
    fg_tid = u.GetWindowThreadProcessId(fg, None) if fg else 0
    attached = bool(fg_tid and fg_tid != cur and u.AttachThreadInput(cur, fg_tid, True))
    u.BringWindowToTop(hwnd)
    u.SetForegroundWindow(hwnd)
    if attached:
        u.AttachThreadInput(cur, fg_tid, False)


def afk_ping_real(hwnd, mode):
    """Real keyboard/mouse input: briefly focuses the window, sends it, then restores your window."""
    u = u32()
    u.ClientToScreen.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
    prev = u.GetForegroundWindow()
    was_min = bool(u.IsIconic(hwnd))
    if was_min:
        u.ShowWindow(hwnd, 9)  # restore
        time.sleep(0.4)
    force_foreground(hwnd)
    time.sleep(0.35)
    if mode == "jump":
        _send(_key(0x39))
        time.sleep(random.uniform(0.06, 0.14))
        _send(_key(0x39, True))
    elif mode == "jiggle":
        for _ in range(4):
            _send(_mouse(random.randint(-25, 25), random.randint(-25, 25), 0x0001))
            time.sleep(random.uniform(0.05, 0.12))
    else:  # click in the middle of the window, then put the cursor back
        old, pt, r = wt.POINT(), wt.POINT(), wt.RECT()
        u.GetCursorPos(ctypes.byref(old))
        u.GetClientRect(hwnd, ctypes.byref(r))
        pt.x, pt.y = r.right // 2, r.bottom // 2
        u.ClientToScreen(hwnd, ctypes.byref(pt))
        u.SetCursorPos(pt.x + random.randint(-20, 20), pt.y + random.randint(-20, 20))
        time.sleep(0.08)
        _send(_mouse(0, 0, 0x0002))
        time.sleep(random.uniform(0.05, 0.12))
        _send(_mouse(0, 0, 0x0004))
        u.SetCursorPos(old.x, old.y)
    time.sleep(0.25)
    if was_min:
        u.ShowWindow(hwnd, 6)  # minimize again
    if prev and prev != hwnd:
        time.sleep(0.2)
        force_foreground(prev)


def afk_action(hwnd, mode, real):
    (afk_ping_real if real else afk_ping)(hwnd, mode)


def window_pid(hwnd):
    pid = wt.DWORD()
    u32().GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


class WindowThread(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.running = True
        self.auto_arrange = False
        self.focus_mode = False
        self.antiafk = False
        self.mode = "jump"
        self.real = True
        self.lo, self.hi = 8.0, 14.0   # minutes; Roblox kicks idle players at 20
        self.last_set = set()
        self.last_fg = None
        self.next = {}

    def run(self):
        while self.running:
            time.sleep(0.6)
            try:
                wins = roblox_windows()
                u = u32()
                now = time.time()
                if self.auto_arrange and set(wins) != self.last_set:
                    time.sleep(2)  # let new windows finish opening
                    wins = roblox_windows()
                    tile_windows(wins)
                self.last_set = set(wins)

                if self.focus_mode:
                    fg = u.GetForegroundWindow()
                    if fg in wins and fg != self.last_fg:
                        self.last_fg = fg
                        for w in wins:
                            if w != fg:
                                u.ShowWindow(w, 7)  # SW_SHOWMINNOACTIVE

                self.next = {w: t for w, t in self.next.items() if w in wins}
                if self.antiafk:
                    due = [w for w in wins
                           if now >= self.next.setdefault(w, now + random.uniform(self.lo, self.hi) * 60)]
                    # real input steals focus for a moment, so wait until you've stopped typing/clicking
                    if due and (not self.real or user_idle_seconds() >= 4):
                        for w in due:
                            afk_action(w, self.mode, self.real)
                            self.next[w] = time.time() + random.uniform(self.lo, self.hi) * 60
            except Exception:
                pass


# ======================================================================
# UI
# ======================================================================
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Roblox Manager")
        self.geometry("700x660")
        self.accounts = load_accounts()
        self.games = []
        self.hwnd_account = {}   # window handle -> account name (for windows launched here)
        self.proc_cache = {}
        self.launching = set()   # accounts whose window hasn't appeared yet
        self.batch_stop = threading.Event()
        self.batch_running = False
        self.v_skip = tk.BooleanVar(value=True)

        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=8, pady=8)
        self.tab_acc, self.tab_find, self.tab_perf = ttk.Frame(nb), ttk.Frame(nb), ttk.Frame(nb)
        self.tab_boost = ttk.Frame(nb)
        self.tab_win = ttk.Frame(nb)
        self.tab_inst = ttk.Frame(nb)
        nb.add(self.tab_acc, text="Accounts")
        nb.add(self.tab_inst, text="Instances")
        nb.add(self.tab_find, text="Game finder")
        nb.add(self.tab_perf, text="Performance")
        nb.add(self.tab_boost, text="Boost")
        nb.add(self.tab_win, text="Windows & AFK")
        self.build_accounts()
        self.build_finder()
        self.build_perf()
        self.build_boost()
        self.build_windows()
        self.build_instances()
        self.boost = BoostThread()
        self.boost.notify = self.set_status
        self.boost.start()
        self.win = WindowThread()
        self.win.start()

        self.status = tk.Label(self, text="Multi-instance lock active.", anchor="w", fg="gray")
        self.status.pack(fill="x", padx=10, pady=(0, 6))
        self.refresh_accounts()

        self.stats = StatsThread(lambda s: self.after(0, self.update_perf, s))
        self.stats.start()
        self.apply_settings()
        self.refresh_instances()
        self.protocol("WM_DELETE_WINDOW", self.on_close)

    def on_close(self):
        self.save_settings()
        self.stats.running = False
        self.boost.running = False
        self.win.running = False
        self.destroy()

    def set_status(self, text):
        self.after(0, lambda: self.status.config(text=text))

    # ---------------- Accounts tab ----------------
    def build_accounts(self):
        f = self.tab_acc
        self.tree = ttk.Treeview(f, columns=("name", "id", "note", "status"), show="headings", height=10)
        for col, w in (("name", 150), ("id", 110), ("note", 170), ("status", 80)):
            self.tree.heading(col, text=col.capitalize())
            self.tree.column(col, width=w)
        self.tree.pack(fill="both", expand=True, padx=8, pady=(8, 4))
        self.tree.bind("<Double-1>", lambda e: self.on_launch())

        row = tk.Frame(f)
        row.pack(fill="x", padx=8, pady=4)
        tk.Label(row, text="Place ID:").pack(side="left")
        self.place = tk.Entry(row, width=18)
        self.place.pack(side="left", padx=5)
        self.place.bind("<FocusOut>", lambda e: self.save_settings())
        self.place.bind("<Return>", lambda e: self.save_settings())
        tk.Button(row, text="Copy", command=lambda: self.copy_text(self.place.get().strip(), "Copied Place ID")
                  ).pack(side="left")
        tk.Button(row, text="Launch selected", command=self.on_launch).pack(side="left", padx=5)

        row2 = tk.Frame(f)
        row2.pack(fill="x", padx=8, pady=(0, 8))
        tk.Button(row2, text="Sign in (browser)", command=self.on_signin).pack(side="left")
        tk.Button(row2, text="Add by cookie", command=self.on_add_cookie).pack(side="left", padx=5)
        tk.Button(row2, text="Set note", command=self.on_note).pack(side="left")
        tk.Button(row2, text="Remove", command=self.on_remove).pack(side="left", padx=5)
        row3 = tk.Frame(f)
        row3.pack(fill="x", padx=8, pady=(0, 4))
        tk.Button(row3, text="Select all", command=self.select_all).pack(side="left")
        tk.Button(row3, text="Select not running", command=self.select_idle).pack(side="left", padx=5)
        tk.Button(row3, text="Clear", command=lambda: self.tree.selection_remove(
            self.tree.get_children())).pack(side="left")
        tk.Label(row3, text="   Delay between launches:").pack(side="left")
        self.delay_entry = tk.Entry(row3, width=5)
        self.delay_entry.insert(0, "10")
        self.delay_entry.pack(side="left", padx=3)
        self.delay_entry.bind("<FocusOut>", lambda e: (self.read_delay(), self.save_settings()))
        self.delay_entry.bind("<Return>", lambda e: (self.read_delay(), self.save_settings()))
        tk.Label(row3, text="sec").pack(side="left")
        tk.Button(row3, text="Stop batch", command=self.batch_stop.set).pack(side="left", padx=8)
        self.tree.bind("<Control-a>", lambda e: (self.select_all(), "break")[1])
        tk.Checkbutton(f, text="Don't relaunch an account that is already open (focus it instead)",
                       variable=self.v_skip, anchor="w", command=self.save_settings
                       ).pack(fill="x", padx=8, pady=(0, 6))

    def refresh_accounts(self):
        self.tree.delete(*self.tree.get_children())
        for i, a in enumerate(self.accounts):
            self.tree.insert("", "end", iid=str(i), values=(a["name"], a["id"], a.get("note", ""), ""))
        if hasattr(self, "acct_box"):
            self.acct_box["values"] = [ALL_LABEL] + [a["name"] for a in self.accounts]
            if self.accounts and not self.acct_box.get():
                self.acct_box.current(1)

    def selected_account(self):
        sel = self.tree.selection()
        return self.accounts[int(sel[0])] if sel else None

    def on_signin(self):
        self.set_status("Sign-in window opened. Log in there; it closes automatically.")

        def work():
            try:
                p = subprocess.run([sys.executable, os.path.abspath(__file__), "--login"],
                                   capture_output=True, text=True, timeout=900)
                lines = p.stdout.strip().splitlines()
                if lines:
                    self.add_cookie(lines[-1].strip())
                else:
                    self.set_status((p.stderr.strip()[-200:]) or "Sign-in cancelled.")
            except Exception as e:
                self.set_status(f"Sign-in failed: {e}")

        threading.Thread(target=work, daemon=True).start()

    def on_add_cookie(self):
        c = simpledialog.askstring("Add by cookie", "Paste the .ROBLOSECURITY cookie:",
                                   show="*", parent=self)
        if c:
            threading.Thread(target=self.add_cookie, args=(c.strip().strip('"'),), daemon=True).start()

    def add_cookie(self, cookie):
        try:
            info = whoami(cookie)
        except Exception as e:
            self.set_status(f"Could not verify account: {e}")
            return
        self.accounts = [a for a in self.accounts if a["id"] != info["id"]]
        self.accounts.append({"name": info["name"], "id": info["id"], "cookie": cookie, "note": ""})
        save_accounts(self.accounts)
        self.after(0, self.refresh_accounts)
        self.set_status(f"Signed in as {info['name']}.")

    def on_note(self):
        a = self.selected_account()
        if a:
            n = simpledialog.askstring("Note", "Note:", initialvalue=a.get("note", ""), parent=self)
            if n is not None:
                a["note"] = n
                save_accounts(self.accounts)
                self.refresh_accounts()

    def on_remove(self):
        a = self.selected_account()
        if a and messagebox.askyesno("Remove", f"Remove {a['name']}?"):
            self.accounts.remove(a)
            save_accounts(self.accounts)
            self.refresh_accounts()

    def do_launch(self, account, place):
        name = account["name"]
        if self.v_skip.get():
            if name in self.launching:
                return self.set_status(f"{name} is already launching, not opening another.")
            live = set(roblox_windows())
            for hw, acct in self.hwnd_account.items():
                if acct == name and hw in live:
                    self.focus_window(hw)
                    return self.set_status(f"{name} is already open, brought it to the front instead.")
            self.launching.add(name)
        self.set_status(f"Launching {name}...")

        def work():
            try:
                wait = LAUNCH_GAP - (time.time() - _last_launch[0])
                if wait > 0:
                    self.set_status(f"Waiting {wait:.0f}s before launching {account['name']}...")
                    time.sleep(wait)
                before = set(roblox_windows())
                launch(account["cookie"], place)
                _last_launch[0] = time.time()
                threading.Thread(target=self.track_new_window, args=(account["name"], before),
                                 daemon=True).start()
                self.set_status(f"Launched {account['name']} into {place}.")
            except Exception as e:
                self.launching.discard(account["name"])
                self.set_status(f"Launch failed: {e}")

        threading.Thread(target=work, daemon=True).start()

    def select_all(self):
        self.tree.selection_set(self.tree.get_children())
        self.set_status(f"Selected {len(self.accounts)} account(s).")

    def select_idle(self):
        idle = [i for i in self.tree.get_children() if not self.tree.set(i, "status")]
        self.tree.selection_set(idle)
        self.set_status(f"Selected {len(idle)} account(s) that are not running.")

    def read_delay(self):
        global LAUNCH_GAP
        try:
            d = float(self.delay_entry.get())
        except ValueError:
            d = LAUNCH_GAP
        d = max(1.0, min(600.0, d))
        LAUNCH_GAP = d
        self.delay_entry.delete(0, "end")
        self.delay_entry.insert(0, f"{d:g}")
        return d

    def on_launch(self):
        accounts = [self.accounts[int(i)] for i in self.tree.selection()]
        place = self.place.get().strip()
        if not accounts:
            return messagebox.showinfo("Launch", "Select one or more accounts first.")
        if not place.isdigit():
            return messagebox.showinfo("Launch", "Enter a numeric Place ID.")
        self.read_delay()
        self.save_settings()
        if len(accounts) == 1:
            self.do_launch(accounts[0], place)
        else:
            self.launch_batch(accounts, place)

    def wait_countdown(self, seconds, text):
        end = time.time() + seconds
        while time.time() < end:
            if self.batch_stop.is_set():
                return False
            self.set_status(f"{text} ({int(end - time.time()) + 1}s)")
            time.sleep(0.4)
        return True

    def launch_batch(self, accounts, place):
        """Opens accounts one after another, waiting the chosen delay between each launch."""
        if self.batch_running:
            return self.set_status("A batch is already running. Press Stop batch first.")
        self.read_delay()
        self.batch_stop.clear()
        self.batch_running = True
        total = len(accounts)

        def work():
            launched = 0
            try:
                for i, a in enumerate(accounts, 1):
                    if self.batch_stop.is_set():
                        break
                    name = a["name"]
                    if self.v_skip.get():
                        live = set(roblox_windows())
                        is_open = any(acct == name and hw in live for hw, acct in self.hwnd_account.items())
                        if is_open or name in self.launching:
                            self.set_status(f"[{i}/{total}] {name} is already open, skipping.")
                            continue
                        self.launching.add(name)
                    remaining = LAUNCH_GAP - (time.time() - _last_launch[0])
                    if remaining > 0 and not self.wait_countdown(remaining, f"[{i}/{total}] Next: {name} in"):
                        self.launching.discard(name)
                        break
                    try:
                        before = set(roblox_windows())
                        launch(a["cookie"], place)
                        _last_launch[0] = time.time()
                        launched += 1
                        threading.Thread(target=self.track_new_window, args=(name, before),
                                         daemon=True).start()
                        self.set_status(f"[{i}/{total}] Launched {name}.")
                    except Exception as e:
                        self.launching.discard(name)
                        self.set_status(f"[{i}/{total}] {name} failed: {e}")
                        time.sleep(1.5)
                stopped = self.batch_stop.is_set()
                self.set_status(f"Batch {'stopped' if stopped else 'done'}: {launched} of {total} launched.")
            finally:
                self.batch_running = False

        threading.Thread(target=work, daemon=True).start()

    # ---------------- Game finder tab ----------------
    def build_finder(self):
        f = self.tab_find
        top = tk.Frame(f)
        top.pack(fill="x", padx=8, pady=8)
        self.query = tk.Entry(top, width=32)
        self.query.pack(side="left")
        self.query.bind("<Return>", lambda e: self.on_search())
        tk.Button(top, text="Search", command=self.on_search).pack(side="left", padx=5)

        self.gtree = ttk.Treeview(f, columns=("name", "players", "likes", "place"),
                                  show="headings", height=11)
        for col, label, w in (("name", "Game", 280), ("players", "Playing", 80),
                              ("likes", "Likes", 60), ("place", "Place ID", 130)):
            self.gtree.heading(col, text=label)
            self.gtree.column(col, width=w)
        self.gtree.pack(fill="both", expand=True, padx=8)
        self.gtree.bind("<Double-1>", lambda e: self.on_find_launch())
        self.gtree.bind("<Control-c>", lambda e: self.copy_place_id())
        self.gmenu = tk.Menu(self, tearoff=0)
        self.gmenu.add_command(label="Copy Place ID", command=self.copy_place_id)
        self.gmenu.add_command(label="Copy game link", command=self.copy_game_link)
        self.gmenu.add_command(label="Copy game name", command=self.copy_game_name)
        self.gmenu.add_separator()
        self.gmenu.add_command(label="Use in launcher", command=self.on_use_place)

        def ctx(e):
            row = self.gtree.identify_row(e.y)
            if row:
                self.gtree.selection_set(row)
                self.gmenu.tk_popup(e.x_root, e.y_root)

        self.gtree.bind("<Button-3>", ctx)

        bot = tk.Frame(f)
        bot.pack(fill="x", padx=8, pady=8)
        tk.Label(bot, text="Account:").pack(side="left")
        self.acct_box = ttk.Combobox(bot, state="readonly", width=18)
        self.acct_box.pack(side="left", padx=5)
        self.acct_box.bind("<<ComboboxSelected>>", lambda e: self.save_settings())
        tk.Button(bot, text="Launch game", command=self.on_find_launch).pack(side="left")
        tk.Button(bot, text="Use in launcher", command=self.on_use_place).pack(side="left", padx=5)
        tk.Button(bot, text="Copy Place ID", command=self.copy_place_id).pack(side="left")

    def on_search(self):
        kw = self.query.get().strip()
        if not kw:
            return
        self.save_settings()
        self.set_status(f"Searching '{kw}'...")

        def work():
            res = search_games(kw)
            self.after(0, self.show_games, res)
            self.set_status(f"{len(res)} games found." if res else "No results (or search blocked).")

        threading.Thread(target=work, daemon=True).start()

    def show_games(self, res):
        self.games = res
        self.gtree.delete(*self.gtree.get_children())
        for i, g in enumerate(res):
            likes = f"{g['like_pct']}%" if g["like_pct"] is not None else "-"
            self.gtree.insert("", "end", iid=str(i),
                              values=(g["name"], f"{g['players']:,}", likes, g["place_id"]))

    def selected_game(self):
        sel = self.gtree.selection()
        return self.games[int(sel[0])] if sel else None

    def on_use_place(self):
        g = self.selected_game()
        if g:
            self.place.delete(0, "end")
            self.place.insert(0, str(g["place_id"]))
            self.save_settings()
            self.set_status(f"Place ID set: {g['name']}.")

    def on_find_launch(self):
        g = self.selected_game()
        name = self.acct_box.get()
        acct = next((a for a in self.accounts if a["name"] == name), None)
        if not g:
            return messagebox.showinfo("Launch", "Select a game first.")
        if name == ALL_LABEL and self.accounts:
            self.read_delay()
            return self.launch_batch(list(self.accounts), str(g["place_id"]))
        if not acct:
            return messagebox.showinfo("Launch", "Add/select an account first.")
        self.do_launch(acct, str(g["place_id"]))

    # ---------------- Instances tab ----------------
    def track_new_window(self, name, before):
        """After a launch, the first new Roblox window that appears belongs to that account."""
        try:
            for _ in range(90):
                time.sleep(1)
                new = [w for w in roblox_windows() if w not in before and w not in self.hwnd_account]
                if new:
                    self.hwnd_account[new[0]] = name
                    return
        except Exception:
            pass
        finally:
            self.launching.discard(name)

    def build_instances(self):
        f = self.tab_inst
        self.inst_title = tk.Label(f, text="Active instances: 0", anchor="w", font=("Segoe UI", 10, "bold"))
        self.inst_title.pack(fill="x", padx=10, pady=(10, 2))
        cols = ("n", "account", "pid", "cpu", "ram", "uptime", "state")
        self.itree = ttk.Treeview(f, columns=cols, show="headings", height=10)
        for col, label, w in (("n", "#", 30), ("account", "Account", 150), ("pid", "PID", 60),
                              ("cpu", "CPU", 55), ("ram", "RAM", 75), ("uptime", "Uptime", 75),
                              ("state", "State", 85)):
            self.itree.heading(col, text=label)
            self.itree.column(col, width=w, anchor="w")
        self.itree.pack(fill="both", expand=True, padx=10, pady=4)
        self.itree.bind("<Double-1>", lambda e: self.on_inst_focus())

        r1 = tk.Frame(f)
        r1.pack(fill="x", padx=10, pady=2)
        tk.Button(r1, text="Focus selected", command=self.on_inst_focus).pack(side="left")
        tk.Button(r1, text="Focus only (others to background)",
                  command=self.on_inst_focus_only).pack(side="left", padx=5)
        tk.Button(r1, text="Minimize", command=self.on_inst_minimize).pack(side="left")
        tk.Button(r1, text="Tile all", command=self.on_arrange).pack(side="left", padx=5)
        r2 = tk.Frame(f)
        r2.pack(fill="x", padx=10, pady=(2, 8))
        tk.Button(r2, text="Rename label", command=self.on_inst_rename).pack(side="left")
        tk.Button(r2, text="Close selected", command=self.on_inst_close).pack(side="left", padx=5)
        tk.Button(r2, text="Trim RAM (all)", command=self.on_trim_now).pack(side="left")
        tk.Label(r2, text="Windows opened outside this app show as (unknown).",
                 fg="gray").pack(side="left", padx=8)

    def sel_hwnd(self):
        sel = self.itree.selection()
        if not sel:
            self.set_status("Select an instance first.")
            return None
        return int(sel[0])

    def focus_window(self, hw):
        u = u32()
        if u.IsIconic(hw):
            u.ShowWindow(hw, 9)  # SW_RESTORE
        u.BringWindowToTop(hw)
        u.SetForegroundWindow(hw)

    def on_inst_focus(self):
        hw = self.sel_hwnd()
        if hw:
            self.focus_window(hw)
            self.set_status("Brought instance to front.")

    def on_inst_focus_only(self):
        hw = self.sel_hwnd()
        if not hw:
            return
        wins, u = roblox_windows(), u32()
        self.focus_window(hw)
        try:
            import psutil
        except ImportError:
            psutil = None
        for w in wins:
            if w != hw:
                u.ShowWindow(w, 7)  # minimize without activating
            if psutil:
                try:
                    psutil.Process(window_pid(w)).nice(
                        psutil.ABOVE_NORMAL_PRIORITY_CLASS if w == hw else psutil.BELOW_NORMAL_PRIORITY_CLASS)
                except Exception:
                    pass
        self.set_status("Focused the selected instance; the rest are in the background.")

    def on_inst_minimize(self):
        hw = self.sel_hwnd()
        if hw:
            u32().ShowWindow(hw, 6)  # SW_MINIMIZE

    def on_inst_rename(self):
        hw = self.sel_hwnd()
        if hw:
            name = simpledialog.askstring("Label", "Label for this instance:",
                                          initialvalue=self.hwnd_account.get(hw, ""), parent=self)
            if name:
                self.hwnd_account[hw] = name
                self.refresh_instances(schedule=False)

    def on_inst_close(self):
        hw = self.sel_hwnd()
        if hw and messagebox.askyesno("Close", "Close the selected Roblox instance?"):
            u32().PostMessageW(hw, 0x0010, 0, 0)  # WM_CLOSE

    def refresh_instances(self, schedule=True):
        try:
            u = u32()
            wins = roblox_windows()
            fg = u.GetForegroundWindow()
            try:
                import psutil
            except ImportError:
                psutil = None
            self.hwnd_account = {h: a for h, a in self.hwnd_account.items() if h in set(wins)}
            seen, pids, running = set(), set(), set()
            for i, hw in enumerate(wins):
                pid = window_pid(hw)
                pids.add(pid)
                cpu = ram = up = "-"
                if psutil:
                    try:
                        pr = self.proc_cache.get(pid)
                        if pr is None:
                            pr = self.proc_cache[pid] = psutil.Process(pid)
                            pr.cpu_percent(None)
                        cpu = f"{pr.cpu_percent(None) / (os.cpu_count() or 1):.0f}%"
                        ram = f"{pr.memory_info().rss / 2**20:.0f} MB"
                        age = int(time.time() - pr.create_time())
                        up = f"{age // 3600}:{age % 3600 // 60:02d}:{age % 60:02d}"
                    except Exception:
                        pass
                label = self.hwnd_account.get(hw, "(unknown)")
                if label != "(unknown)":
                    running.add(label)
                state = "Active" if hw == fg else ("Minimized" if u.IsIconic(hw) else "Background")
                vals = (i + 1, label, pid, cpu, ram, up, state)
                iid = str(hw)
                if self.itree.exists(iid):
                    self.itree.item(iid, values=vals)
                else:
                    self.itree.insert("", "end", iid=iid, values=vals)
                self.itree.move(iid, "", i)
                seen.add(iid)
            for iid in self.itree.get_children():
                if iid not in seen:
                    self.itree.delete(iid)
            self.proc_cache = {k: v for k, v in self.proc_cache.items() if k in pids}
            note = "" if psutil else "   (pip install psutil for CPU / RAM / uptime)"
            self.inst_title.config(text=f"Active instances: {len(wins)}{note}")
            for iid in self.tree.get_children():  # mark running accounts on the Accounts tab
                self.tree.set(iid, "status", "Running" if self.accounts[int(iid)]["name"] in running else "")
        except Exception:
            pass
        if schedule:
            self.after(2000, self.refresh_instances)

    # ---------------- Copy helpers ----------------
    def copy_text(self, text, what="Copied"):
        if not text:
            return self.set_status("Nothing to copy.")
        self.clipboard_clear()
        self.clipboard_append(text)
        self.update_idletasks()
        self.set_status(f"{what}: {text}")

    def copy_place_id(self):
        g = self.selected_game()
        if g:
            self.copy_text(str(g["place_id"]), "Copied Place ID")
        else:
            self.set_status("Select a game first.")

    def copy_game_link(self):
        g = self.selected_game()
        if g:
            self.copy_text(f"https://www.roblox.com/games/{g['place_id']}", "Copied link")

    def copy_game_name(self):
        g = self.selected_game()
        if g:
            self.copy_text(g["name"], "Copied name")

    # ---------------- Saved settings ----------------
    def collect_settings(self):
        return {
            "place": self.place.get().strip(), "fps": self.fps.get().strip(),
            "query": self.query.get().strip(), "last_account": self.acct_box.get(),
            "throttle": self.v_throttle.get(), "trim": self.v_trim.get(),
            "auto_arrange": self.v_auto.get(), "focus_mode": self.v_focus.get(),
            "antiafk": self.v_afk.get(), "afk_mode": self.afk_mode.get(),
            "afk_lo": self.afk_lo.get(), "afk_hi": self.afk_hi.get(),
            "skip_open": self.v_skip.get(), "delay": self.delay_entry.get().strip(),
            "limit_on": self.v_limit.get(), "limit_mb": self.limit_entry.get().strip(),
            "limit_fg": self.v_limit_fg.get(), "afk_real": self.v_real.get(),
        }

    def save_settings(self):
        store_settings(self.collect_settings())

    def apply_settings(self):
        s = load_settings()

        def put(entry, key):
            if key in s:
                entry.delete(0, "end")
                entry.insert(0, str(s[key]))

        for entry, key in ((self.place, "place"), (self.fps, "fps"), (self.query, "query"),
                           (self.afk_lo, "afk_lo"), (self.afk_hi, "afk_hi")):
            put(entry, key)
        for var, key in ((self.v_throttle, "throttle"), (self.v_trim, "trim"),
                         (self.v_auto, "auto_arrange"), (self.v_focus, "focus_mode"),
                         (self.v_afk, "antiafk")):
            var.set(bool(s.get(key, False)))
        if s.get("afk_mode") in list(self.afk_mode["values"]):
            self.afk_mode.set(s["afk_mode"])
        if s.get("last_account") in list(self.acct_box["values"]):
            self.acct_box.set(s["last_account"])
        self.v_limit.set(bool(s.get("limit_on", False)))
        self.v_limit_fg.set(bool(s.get("limit_fg", False)))
        put(self.limit_entry, "limit_mb")
        self.push_boost()
        self.v_skip.set(bool(s.get("skip_open", True)))
        self.v_real.set(bool(s.get("afk_real", True)))
        put(self.delay_entry, "delay")
        self.read_delay()
        self.sync_win()
        if s:
            self.set_status("Settings loaded.")

    def push_boost(self):
        b = self.boost
        b.throttle, b.trim = self.v_throttle.get(), self.v_trim.get()
        b.limit_on, b.limit_focused = self.v_limit.get(), self.v_limit_fg.get()
        try:
            b.limit_mb = max(150, int(float(self.limit_entry.get())))
        except ValueError:
            pass
        self.limit_entry.delete(0, "end")
        self.limit_entry.insert(0, str(b.limit_mb))
        b.warned, b.fail = False, 0

    def on_boost_toggle(self):
        self.push_boost()
        self.save_settings()

    def on_trim_now(self):
        def work():
            try:
                import psutil
            except ImportError:
                return self.set_status("Install psutil (pip install psutil) to trim RAM.")
            procs = [p for p in psutil.process_iter(["name"])
                     if (p.info["name"] or "").lower() in ROBLOX_PROCS]
            if not procs:
                return self.set_status("No Roblox instances running.")
            before = after = ok = 0
            for p in procs:
                try:
                    before += p.memory_info().rss
                except Exception:
                    pass
                ok += trim_working_set(p.pid)
            time.sleep(0.8)
            for p in procs:
                try:
                    after += p.memory_info().rss
                except Exception:
                    pass
            if ok == 0:
                self.set_status("Trim blocked for Roblox. Try 'System-wide trim' (run as Administrator).")
            else:
                self.set_status(f"Trimmed {ok} instance(s): {before / 2**20:.0f} MB -> "
                                f"{after / 2**20:.0f} MB (it creeps back up as they run).")

        threading.Thread(target=work, daemon=True).start()

    def on_system_trim(self):
        threading.Thread(target=lambda: self.set_status(system_trim_working_sets()[1]),
                         daemon=True).start()

    # ---------------- Windows & AFK tab ----------------
    def build_windows(self):
        f = self.tab_win
        bold = ("Segoe UI", 10, "bold")
        tk.Label(f, text="Window layout", anchor="w", font=bold).pack(fill="x", padx=14, pady=(14, 2))
        row = tk.Frame(f)
        row.pack(fill="x", padx=14)
        tk.Button(row, text="Arrange now (grid, launch order)", command=self.on_arrange).pack(side="left")
        self.v_auto, self.v_focus, self.v_afk = tk.BooleanVar(), tk.BooleanVar(), tk.BooleanVar()
        self.v_real = tk.BooleanVar(value=True)
        tk.Checkbutton(f, text="Auto-arrange whenever an instance opens or closes", variable=self.v_auto,
                       anchor="w", command=self.sync_win).pack(fill="x", padx=14)
        tk.Checkbutton(f, text="Focus mode: when you select one instance, minimize the others",
                       variable=self.v_focus, anchor="w", command=self.sync_win).pack(fill="x", padx=14)
        tk.Label(f, text="Use windowed mode (not F11 fullscreen). Pick the other instances from the "
                         "taskbar to switch.", anchor="w", fg="gray").pack(fill="x", padx=14)

        tk.Label(f, text="Anti-AFK (Roblox kicks idle players after 20 minutes)", anchor="w",
                 font=bold).pack(fill="x", padx=14, pady=(16, 2))
        tk.Checkbutton(f, text="Enable anti-AFK for every Roblox window", variable=self.v_afk,
                       anchor="w", command=self.sync_win).pack(fill="x", padx=14)
        r2 = tk.Frame(f)
        r2.pack(fill="x", padx=14, pady=2)
        tk.Label(r2, text="Action:").pack(side="left")
        self.afk_mode = ttk.Combobox(r2, state="readonly", width=16,
                                     values=["Jump (Space key)", "Mouse jiggle", "Click"])
        self.afk_mode.current(0)
        self.afk_mode.pack(side="left", padx=5)
        tk.Label(r2, text="Every").pack(side="left")
        self.afk_lo, self.afk_hi = tk.Entry(r2, width=4), tk.Entry(r2, width=4)
        self.afk_lo.insert(0, "8")
        self.afk_hi.insert(0, "14")
        self.afk_lo.pack(side="left", padx=3)
        tk.Label(r2, text="to").pack(side="left")
        self.afk_hi.pack(side="left", padx=3)
        tk.Label(r2, text="min").pack(side="left")
        tk.Button(r2, text="Apply", command=self.sync_win).pack(side="left", padx=8)
        tk.Button(r2, text="Test now", command=self.on_afk_test).pack(side="left")
        tk.Checkbutton(f, text="Real input mode (recommended): briefly focuses each window, then returns "
                               "you to what you were using", variable=self.v_real, anchor="w",
                       command=self.sync_win).pack(fill="x", padx=14)
        tk.Label(f, text="Roblox mostly ignores input sent to background windows, so real mode is the one "
                         "that works.\nIt waits until you've been idle 4+ seconds. Leave one idle past 20 min "
                         "to confirm. Use on alts, not your main.", anchor="w", justify="left",
                 fg="gray").pack(fill="x", padx=14, pady=(4, 0))

    def sync_win(self):
        w = self.win
        w.auto_arrange, w.focus_mode, w.antiafk = self.v_auto.get(), self.v_focus.get(), self.v_afk.get()
        w.real = self.v_real.get()
        w.mode = {"Jump (Space key)": "jump", "Mouse jiggle": "jiggle", "Click": "click"}[self.afk_mode.get()]
        try:
            lo, hi = float(self.afk_lo.get()), float(self.afk_hi.get())
            w.lo, w.hi = max(1.0, min(lo, hi)), min(18.0, max(lo, hi))
        except ValueError:
            pass
        w.next.clear()
        self.save_settings()
        self.set_status("Window/AFK settings applied.")

    def on_arrange(self):
        wins = roblox_windows()
        tile_windows(wins)
        self.set_status(f"Arranged {len(wins)} window(s)." if wins else "No Roblox windows found.")

    def on_afk_test(self):
        self.sync_win()
        wins = roblox_windows()
        if not wins:
            return self.set_status("No Roblox windows found.")
        threading.Thread(target=lambda: [afk_action(w, self.win.mode, self.win.real) for w in wins],
                         daemon=True).start()
        self.set_status(f"Sent a test input to {len(wins)} window(s).")

    # ---------------- Boost tab ----------------
    def build_boost(self):
        f = self.tab_boost
        tk.Label(f, text="1. Low-graphics preset (Roblox's own settings, same as the in-game menu)",
                 anchor="w", font=("Segoe UI", 10, "bold")).pack(fill="x", padx=14, pady=(14, 2))
        row = tk.Frame(f)
        row.pack(fill="x", padx=14)
        tk.Label(row, text="FPS cap:").pack(side="left")
        self.fps = tk.Entry(row, width=6)
        self.fps.insert(0, "60")
        self.fps.pack(side="left", padx=5)
        self.fps.bind("<FocusOut>", lambda e: self.save_settings())
        tk.Button(row, text="Apply low graphics", command=self.on_low_gfx).pack(side="left", padx=5)
        tk.Button(row, text="Restore original", command=self.on_restore_gfx).pack(side="left")
        tk.Label(f, text="Close all Roblox windows first. A backup is saved automatically.",
                 anchor="w", fg="gray").pack(fill="x", padx=14)

        tk.Label(f, text="2. Multi-instance helpers (need psutil)", anchor="w",
                 font=("Segoe UI", 10, "bold")).pack(fill="x", padx=14, pady=(16, 2))
        self.v_throttle, self.v_trim = tk.BooleanVar(), tk.BooleanVar()
        tk.Checkbutton(f, text="Prioritize the focused Roblox window, throttle background ones",
                       variable=self.v_throttle, anchor="w",
                       command=self.on_boost_toggle
                       ).pack(fill="x", padx=14)
        tk.Checkbutton(f, text="Trim RAM of background instances every few seconds",
                       variable=self.v_trim, anchor="w",
                       command=self.on_boost_toggle
                       ).pack(fill="x", padx=14)
        self.v_limit, self.v_limit_fg = tk.BooleanVar(), tk.BooleanVar()
        rl = tk.Frame(f)
        rl.pack(fill="x", padx=14)
        tk.Checkbutton(rl, text="Keep each instance under", variable=self.v_limit,
                       command=self.on_boost_toggle).pack(side="left")
        self.limit_entry = tk.Entry(rl, width=6)
        self.limit_entry.insert(0, "500")
        self.limit_entry.pack(side="left")
        self.limit_entry.bind("<FocusOut>", lambda e: self.on_boost_toggle())
        self.limit_entry.bind("<Return>", lambda e: self.on_boost_toggle())
        tk.Label(rl, text="MB (auto-trim)").pack(side="left", padx=3)
        tk.Checkbutton(rl, text="include focused one", variable=self.v_limit_fg,
                       command=self.on_boost_toggle).pack(side="left", padx=8)
        rb = tk.Frame(f)
        rb.pack(fill="x", padx=14, pady=(4, 0))
        tk.Button(rb, text="Trim all instances now", command=self.on_trim_now).pack(side="left")
        tk.Button(rb, text="System-wide trim (Administrator)",
                  command=self.on_system_trim).pack(side="left", padx=6)

        tk.Label(f, text="3. Other things that help a lot", anchor="w",
                 font=("Segoe UI", 10, "bold")).pack(fill="x", padx=14, pady=(16, 2))
        tips = ("- In-game: Settings > Graphics > turn off Automatic, set quality to 1-3\n"
                "- Close Chrome/Discord overlays and other apps eating RAM\n"
                "- Windows: Settings > Graphics > add Roblox > High performance (laptops)\n"
                "- Update GPU drivers; use Windows 'Best performance' power plan\n"
                "- Pick lighter games: heavy maps cost more than any setting")
        tk.Label(f, text=tips, anchor="w", justify="left", fg="gray").pack(fill="x", padx=14)

    def on_low_gfx(self):
        if roblox_running():
            return messagebox.showinfo("Boost", "Close all Roblox windows first.")
        try:
            cap = int(self.fps.get())
            changed = apply_low_graphics(cap)
        except Exception as e:
            return messagebox.showerror("Boost", str(e))
        self.set_status("Applied: " + ", ".join(changed) if changed
                        else "Settings file had none of the expected fields; set quality in-game.")

    def on_restore_gfx(self):
        if roblox_running():
            return messagebox.showinfo("Boost", "Close all Roblox windows first.")
        try:
            restore_graphics()
            self.set_status("Original graphics settings restored.")
        except Exception as e:
            messagebox.showerror("Boost", str(e))

    # ---------------- Performance tab ----------------
    def build_perf(self):
        f = self.tab_perf
        self.bars = {}
        for key, label in (("cpu", "CPU"), ("ram", "RAM"), ("gpu", "GPU")):
            box = tk.Frame(f)
            box.pack(fill="x", padx=14, pady=(14, 0))
            lbl = tk.Label(box, text=f"{label}: ...", anchor="w", font=("Segoe UI", 10, "bold"))
            lbl.pack(fill="x")
            bar = ttk.Progressbar(box, maximum=100)
            bar.pack(fill="x", pady=3)
            sub = tk.Label(box, text="", anchor="w", fg="gray")
            sub.pack(fill="x")
            self.bars[key] = (lbl, bar, sub, label)
        self.rbx = tk.Label(f, text="Roblox: ...", anchor="w", justify="left",
                            font=("Segoe UI", 10, "bold"))
        self.rbx.pack(fill="x", padx=14, pady=(18, 0))

    def update_perf(self, s):
        def put(key, pct, text, sub=""):
            lbl, bar, subl, label = self.bars[key]
            lbl.config(text=f"{label}: {text}")
            bar["value"] = pct or 0
            subl.config(text=sub)

        put("cpu", s["cpu"], f"{s['cpu']:.0f}%")
        put("ram", s["ram_pct"], f"{s['ram_pct']}%", f"{s['ram_used']:.1f} / {s['ram_total']:.1f} GB used")
        util, vu, vt, name = s["gpu"]
        if util is None:
            put("gpu", 0, "unavailable", "No GPU counters found on this system.")
        else:
            sub = (f"{name}  |  VRAM {vu:.1f} / {vt:.1f} GB") if name else "Total 3D engine usage"
            put("gpu", util, f"{util:.0f}%", sub)

        r = s["roblox"]
        if r is None:
            self.rbx.config(text="Roblox instances: install psutil for per-instance stats\n(pip install psutil)")
        else:
            n, cpu, ram = r
            per = f"  (~{ram / n:.2f} GB each)" if n else ""
            self.rbx.config(text=f"Roblox instances running: {n}\n"
                                 f"Combined CPU: {cpu:.1f}%   Combined RAM: {ram:.2f} GB{per}")


if __name__ == "__main__":
    if os.name != "nt":
        raise SystemExit("This tool is Windows-only.")
    if "--login" in sys.argv:
        login_window()
    else:
        got_lock = hold_singleton_mutex()
        app = App()
        if not got_lock:
            app.set_status("WARNING: Roblox was already open, so multi-instance is OFF. "
                           "Close ALL Roblox windows, then restart this manager.")
            messagebox.showwarning("Multi-instance", "Roblox was already running when the manager "
                                   "started, so it owns the lock.\n\nClose every Roblox window, "
                                   "restart this manager, then launch your accounts from it.")
        app.mainloop()
