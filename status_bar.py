"""把温湿度显示到 Windows 10 任务栏区域。

用法:
    py -3 status_bar.py                     # 默认：置顶透明窗，覆盖在任务栏上（真透明，只显示文字）
    py -3 status_bar.py --interval 180      # 自动刷新间隔改为 3 分钟（默认 300 秒）
    py -3 status_bar.py --pill              # 同上，但给文字加一个深色小胶囊底，更醒目
    py -3 status_bar.py --float             # 浮窗：贴任务栏上方居中
    py -3 status_bar.py --child             # 实验：SetParent 挂进任务栏（本机实测不显示，见下方）
    py -3 status_bar.py --selftest          # 自检：取到数后截图并退出

操作:
    左键单击 = 立刻刷新一次（不用等自动刷新）
    右键     = 菜单（立即刷新 / 上次更新时间 / 自动间隔 / 退出）
    左键拖动 = 仅 --float 模式可移动

采集方式（2026-12-02 改为轮询，原来是长连接）:
    长连接要设备一直保持连上，它就没法休眠，CR2032 只能撑几周。
    现在改成「定时连一次 → 读 5 字节 → 立刻断开」，设备其余时间正常休眠。
    代价是数值不是实时的（默认最多差 5 分钟），需要最新值就单击一下。
    BLE 连接本身要 20~25 秒（设备约 10 秒才广播一次），所以点击后请等半分钟。

为什么默认不用 SetParent 内嵌（实测记录）:
    把窗口 SetParent 成 Shell_TrayWnd 的子窗口，几何位置、可见性、
    EnumChildWindows 全部正常，ImageGrab 抓屏也能看到内容 —— 但**屏幕上就是不显示**。
    用户的实机截图证实那块区域是空的，而抓屏里字在那儿。
    机制：跨进程子窗口画进的是 explorer 的离屏表面，BitBlt 读得到、DWM 不合成。
    所以改用置顶分层窗口覆盖在任务栏上：走正常合成路径，且是**真透明**，
    不需要再拿底色去伪装（那套闭环取色的代码保留在 _child_* 里备查）。

依赖: bleak + Pillow + tkinter（Python 自带）
说明: 定时轮询，每次连上读 5 字节就断开。两次读取之间设备正常休眠，
      手机米家 App 也能连上（长连接时代是连不上的）。
"""

import argparse
import asyncio
import ctypes
import faulthandler
import os
import queue
import sys
import threading
import time
import tkinter as tk
import traceback
from ctypes import wintypes
from datetime import datetime

from read_sensor import DEFAULT_MAC, read_once

FG_LIGHT = "#F2F4F8"
FG_DIM_LIGHT = "#C3CAD8"
FG_DARK = "#12151B"
FG_DIM_DARK = "#3E4552"
OK = "#3FC463"
WARN = "#E5A33B"
BAD = "#E5544B"
PILL_BG = "#1B1F27"
TRANSPARENT_KEY = "#010203"

RESAMPLE_EVERY = 3          # 每 3 次看门狗（1.5s×3 = 4.5s）重采一次底色亮度

user32 = ctypes.windll.user32
user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_uint32]
user32.SetWindowLongW.restype = ctypes.c_uint32
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = ctypes.c_uint32
# 下面这几个必须显式声明类型：HWND_TOPMOST = -1，不声明会被当成 4294967295
# 传成非法句柄 → SetWindowPos 静默失败（实测：返回 0，窗口纹丝不动）
user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int,
                               ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
user32.SetWindowPos.restype = wintypes.BOOL
user32.GetTopWindow.restype = wintypes.HWND
user32.GetWindow.restype = wintypes.HWND
user32.GetParent.restype = wintypes.HWND
user32.GetParent.argtypes = [wintypes.HWND]
user32.IsZoomed.argtypes = [wintypes.HWND]
user32.IsZoomed.restype = wintypes.BOOL

HWND_TOPMOST = wintypes.HWND(-1)
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
GW_HWNDNEXT = 2

GWL_STYLE = -16
WS_CHILD = 0x40000000
WS_POPUP = 0x80000000


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long), ("top", ctypes.c_long),
        ("right", ctypes.c_long), ("bottom", ctypes.c_long),
    ]


def rect_of(hwnd: int) -> RECT:
    r = RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    return r


def enable_dpi() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass


def window_class(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


_MUTEX = None
LOGFILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "status_bar.log")
# 用户从右键菜单退出时留个标记，守护进程看到就不再把它拉起来
QUIT_FLAG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "status_bar.quit")


def ensure_single_instance() -> bool:
    """开机自启 + 手动启动可能撞车，用命名互斥体挡住第二个实例。"""
    global _MUTEX
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    _MUTEX = kernel32.CreateMutexW(None, False, "Global\\LYWSD03MMC_StatusBar_Singleton")
    return not (_MUTEX and kernel32.GetLastError() == 183)   # ERROR_ALREADY_EXISTS


def log_line(msg: str) -> None:
    """pythonw 启动没有控制台，错误落到文件里，便于事后查。"""
    try:
        if os.path.exists(LOGFILE) and os.path.getsize(LOGFILE) > 200_000:
            os.replace(LOGFILE, LOGFILE + ".old")
        with open(LOGFILE, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}\n")
    except Exception:
        pass


def redirect_stdio() -> None:
    """pythonw 下 sys.stdout / sys.stderr 都是 None。

    tkinter 默认的 report_callback_exception 会往 sys.stderr 写，
    None 的时候这一步会二次抛错，直接从 C 层把 mainloop 带崩——
    外面看不到任何窗口、日志里也没有痕迹，就是"用一会儿自己没了"。
    所以先把两个流指向日志文件。
    """
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        f = open(LOGFILE, "a", encoding="utf-8", buffering=1)
    except Exception:
        return
    if sys.stdout is None:
        sys.stdout = f
    if sys.stderr is None:
        sys.stderr = f


def enable_crash_dump() -> None:
    """原生层崩溃（WinRT / COM）不会走 Python 异常，靠 faulthandler 留栈。"""
    try:
        fh = open(LOGFILE, "a", encoding="utf-8", buffering=1)
        faulthandler.enable(file=fh, all_threads=True)
    except Exception:
        pass


class PollSampler(threading.Thread):
    """后台线程：定时连一次、读 5 字节、立刻断开。

    为什么不再长连接：长连接要求设备一直保持连接，它就没法进入休眠，
    CR2032（约 220mAh）只能撑几周。轮询时设备绝大部分时间在睡，
    每次只醒 20 多秒。
    """

    def __init__(self, mac: str, out: queue.Queue, interval: float = 300.0,
                 tries: int = 2, timeout: float = 30.0):
        super().__init__(daemon=True)
        self.mac = mac
        self.out = out
        self.interval = max(20.0, float(interval))
        self.tries = max(1, int(tries))
        self.timeout = max(10.0, float(timeout))
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._busy = False

    def run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._main())
        finally:
            loop.close()

    async def _main(self) -> None:
        wait = self.interval
        while not self._stop.is_set():
            self._busy = True
            self.out.put(("state", "reading"))
            started = time.monotonic()
            try:
                data = await read_once(self.mac, tries=self.tries, timeout=self.timeout)
                if self._stop.is_set():
                    break
                self.out.put(("data", data))
                self.out.put(("state", "live"))
                wait = self.interval
            except Exception as exc:
                if self._stop.is_set():
                    break
                elapsed = time.monotonic() - started
                self.out.put(("error", f"{type(exc).__name__}: {exc}；本轮耗时 {elapsed:.1f}s"))
                self.out.put(("state", "stale"))
                # 读失败别等满一个间隔，20 秒后再试一次，别让状态条红五分钟
                wait = min(20.0, self.interval)
            finally:
                self._busy = False
            self._wake.clear()
            self._wait_next(wait)
        self.out.put(("state", "stop"))

    def _wait_next(self, seconds: float) -> None:
        """等到下一次自动刷新；期间被手动刷新唤醒就提前结束。"""
        deadline = time.monotonic() + seconds
        while not self._stop.is_set() and not self._wake.is_set():
            left = deadline - time.monotonic()
            if left <= 0:
                return
            self._wake.wait(timeout=min(left, 1.0))

    def refresh(self) -> bool:
        """请求立刻刷新；正在读取时忽略（避免排队读两遍）。"""
        if self._busy:
            return False
        self._wake.set()
        return True

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()


class StatusBar:
    def __init__(self, mac: str, mode: str = "overlay", pill: bool = False,
                 selftest: bool = False, interval: float = 300.0, tries: int = 2,
                 timeout: float = 30.0, fullscreen_hide: bool = True):
        self.selftest = selftest
        self.mode = mode                  # overlay / float / child
        self.pill = pill
        self.fullscreen_hide = fullscreen_hide
        self._fs_now = False
        self.interval = max(20.0, float(interval))
        self.tries = tries
        self.timeout = max(10.0, float(timeout))
        self.queue: queue.Queue = queue.Queue()
        self.state = "reading"
        self._last: dict | None = None
        self._last_ok: datetime | None = None
        self._tray_hwnd = 0
        self._win = 0
        self._target_x = 0
        self._tick_no = 0
        self._z_fix = 0
        self._user_quit = False
        self._hidden = False
        self._rgb = (27, 31, 39)
        self._fg = FG_LIGHT
        self._fg_dim = FG_DIM_LIGHT

        self.root = tk.Tk()

        def on_callback_error(exc, val, tb):
            log_line("Tk 回调异常:\n" + "".join(traceback.format_exception(exc, val, tb)))

        self.root.report_callback_exception = on_callback_error
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)

        s = self.root.winfo_fpixels("1i") / 96.0
        self.scale = s
        self.w = int(214 * s)
        self.pad = int(8 * s)
        self.font_main = ("Microsoft YaHei UI", -int(13 * s), "bold")
        self.font_sub = ("Microsoft YaHei UI", -int(11 * s))

        tbr = self._taskbar_rect()
        if mode in ("overlay", "child") and tbr:
            self.h = tbr.bottom - tbr.top
        else:
            mode = "float"
            self.h = int(30 * s)
        self.mode = mode

        self._apply_layered()

        self.canvas = tk.Canvas(
            self.root, width=self.w, height=self.h,
            bg=TRANSPARENT_KEY, highlightthickness=0, bd=0,
        )
        self.canvas.pack()
        self._build()

        if self.mode == "child":
            self.root.update()
            self._child_attach()
        elif self.mode == "overlay":
            self.root.update()
            self._overlay_place()
            self._sample_fg()
        else:
            self.root.geometry(f"{self.w}x{self.h}+{self._float_pos()[0]}+{self._float_pos()[1]}")

        self.sampler = PollSampler(mac, self.queue, interval=self.interval,
                                   tries=self.tries, timeout=self.timeout)
        self.sampler.start()

        self.root.after(300, self._tick)
        self.root.after(250, self._z_watchdog)
        self.root.after(900, self._watchdog)
        self.root.after(5000, self._age_check)
        if selftest:
            self.root.after(90000, self._bail)

    # ---------- 外观 ----------
    def _apply_layered(self) -> None:
        self.root.configure(bg=TRANSPARENT_KEY)
        self.root.attributes("-transparentcolor", TRANSPARENT_KEY)

    def _rounded(self, x1, y1, x2, y2, r, **kw):
        pts = [
            x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
            x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
            x1, y2, x1, y2 - r, x1, y1 + r, x1, y1,
        ]
        return self.canvas.create_polygon(pts, smooth=True, **kw)

    def _build(self) -> None:
        s, h = self.scale, self.h
        cy = h // 2
        self._r0 = max(2, int(3 * s))
        self._pad_l = int(9 * s)
        self._pad_r = int(6 * s)
        self._g1 = int(6 * s)      # 圆点 → 温度
        self._g2 = int(7 * s)      # 温度 → 湿度
        self._g3 = int(9 * s)      # 湿度 → 电压
        if self.pill:
            self._pill = None
            self._draw_pill()

        self.dot = self.canvas.create_oval(
            0, cy - self._r0, self._r0 * 2, cy + self._r0, fill=WARN, outline="",
        )
        self.t_temp = self.canvas.create_text(
            0, cy, text="连接中…", anchor="w", fill=self._fg_dim, font=self.font_main,
        )
        self.t_hum = self.canvas.create_text(
            0, cy, text="", anchor="w", fill=self._fg, font=self.font_main,
        )
        self.t_volt = self.canvas.create_text(
            0, cy, text="", anchor="w", fill=self._fg_dim, font=self.font_sub,
        )
        self.t_time = self.canvas.create_text(
            0, cy, text="", anchor="w", fill=self._fg_dim, font=self.font_sub,
        )
        self._relayout()

        for widget in (self.root, self.canvas):
            widget.bind("<Button-3>", self._menu)
            widget.bind("<Double-Button-1>", lambda _e: self.refresh())
        if self.mode == "float":
            for widget in (self.root, self.canvas):
                widget.bind("<Button-1>", self._drag_start)
                widget.bind("<B1-Motion>", self._drag_move)
        else:
            for widget in (self.root, self.canvas):
                widget.bind("<Button-1>", lambda _e: self.refresh())

    def _draw_pill(self) -> None:
        s = self.scale
        m = max(1, int(3 * s))
        if getattr(self, "_pill", None):
            self.canvas.delete(self._pill)
        self._pill = self._rounded(m, m, self.w - m, self.h - m, int(9 * s), fill=PILL_BG, outline="")

    def _relayout(self) -> None:
        """按文字实际宽度紧凑排布，间距是固定值而不是写死坐标。"""
        cy = self.h // 2
        x = self._pad_l
        self.canvas.coords(self.dot, x, cy - self._r0, x + 2 * self._r0, cy + self._r0)

        x = x + 2 * self._r0 + self._g1
        self.canvas.coords(self.t_temp, x, cy)
        b = self.canvas.bbox(self.t_temp)
        x = (b[2] if b else x) + self._g2
        self.canvas.coords(self.t_hum, x, cy)
        b = self.canvas.bbox(self.t_hum)
        x = (b[2] if b else x) + self._g3
        self.canvas.coords(self.t_volt, x, cy)
        b = self.canvas.bbox(self.t_volt)
        x = (b[2] if b else x) + self._g2
        self.canvas.coords(self.t_time, x, cy)
        b = self.canvas.bbox(self.t_time)
        right = (b[2] if b else x) + self._pad_r

        new_w = max(int(150 * self.scale), right)
        if abs(new_w - self.w) >= 3:
            self.w = new_w
            self.canvas.configure(width=new_w)
            if self.pill:
                self._draw_pill()
            if self.mode == "overlay":
                self._overlay_place()

    def _set_fg(self, rgb) -> None:
        lum = (0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]) / 255.0
        self._fg = FG_DARK if lum > 0.55 else FG_LIGHT
        self._fg_dim = FG_DIM_DARK if lum > 0.55 else FG_DIM_LIGHT
        if self.pill:
            self._fg, self._fg_dim = FG_LIGHT, FG_DIM_LIGHT
        self.canvas.itemconfig(
            self.t_temp, fill=self._fg if self.state == "live" else self._fg_dim
        )
        self.canvas.itemconfig(self.t_hum, fill=self._fg)
        self.canvas.itemconfig(self.t_volt, fill=self._fg_dim)
        self.canvas.itemconfig(self.t_time, fill=self._fg_dim)

    def _sample_fg(self) -> None:
        """采任务栏在我们左侧的底色，只用来决定文字用亮色还是暗色。"""
        if self.pill:
            return
        try:
            from PIL import ImageGrab
        except Exception:
            return
        tray = self._tray_hwnd or user32.FindWindowW("Shell_TrayWnd", None)
        if not tray:
            return
        tr = rect_of(tray)
        x2 = self.root.winfo_x() - int(4 * self.scale)
        x1 = max(tr.left + 2, x2 - int(28 * self.scale))
        y1, y2 = tr.top + 4, tr.bottom - 4
        if x2 - x1 < 4:
            return
        try:
            im = ImageGrab.grab(bbox=(x1, y1, x2, y2)).convert("RGB")
        except Exception:
            return
        buf = im.tobytes()
        n = len(buf) // 3
        if not n:
            return
        self._rgb = tuple(sum(buf[i::3]) // n for i in range(3))
        self._set_fg(self._rgb)

    # ---------- 任务栏 ----------
    def _top_hwnd(self) -> int:
        """Tk 的 winfo_id 是内部子窗口，真正挂在桌面上的是它的父窗口。"""
        return user32.GetParent(self.root.winfo_id()) or 0

    def _is_above_taskbar(self, tray: int) -> bool:
        """任务栏本身就是置顶窗口，explorer 随时会把它提到我们前面。
        枚举 z 序（GetTopWindow → GW_HWNDNEXT 逐层往下），序号小的是上层。"""
        me = self._top_hwnd()
        if not me or not tray:
            return True
        seen: dict[int, int] = {}
        h = user32.GetTopWindow(0)
        i = 0
        while h and i < 4000:
            if h == me or h == tray:
                seen[h] = i
                if len(seen) == 2:
                    break
            h = user32.GetWindow(h, GW_HWNDNEXT)
            i += 1
        a, b = seen.get(me), seen.get(tray)
        if a is None or b is None:
            return True
        return a < b

    def _raise_above_taskbar(self) -> None:
        me = self._top_hwnd()
        if me:
            user32.SetWindowPos(me, HWND_TOPMOST, 0, 0, 0, 0,
                                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)

    @staticmethod
    def _taskbar_rect():
        tray = user32.FindWindowW("Shell_TrayWnd", None)
        if not tray:
            return None
        return rect_of(tray)

    def _slot_x(self, tbr: RECT) -> int:
        """托盘区左边界往左排，任务图标再多也不会压到时钟。"""
        x = tbr.right - self.w - int(220 * self.scale)
        notify = user32.FindWindowExW(self._tray_hwnd or 0, 0, "TrayNotifyWnd", None)
        if notify:
            x = rect_of(notify).left - self.w - int(6 * self.scale)
        return max(tbr.left, x)

    # ---------- overlay：置顶透明，覆盖在任务栏上 ----------
    def _overlay_place(self) -> None:
        tray = user32.FindWindowW("Shell_TrayWnd", None)
        if not tray:
            return
        self._tray_hwnd = tray
        tbr = rect_of(tray)
        h = tbr.bottom - tbr.top
        if h != self.h and h > 10:
            self.h = h
            self.canvas.configure(height=h)
            self.canvas.delete("all")
            self._build()
        x = self._slot_x(tbr)
        self._target_x = x
        self.root.geometry(f"{self.w}x{self.h}+{x}+{tbr.top}")
        self._raise_above_taskbar()

    def _taskbar_hidden(self, tbr: RECT) -> bool:
        sh = user32.GetSystemMetrics(1)
        return tbr.top >= sh - 4 or tbr.bottom - tbr.top < 4

    def _fullscreen_fg(self, tbr: RECT) -> bool:
        """前景窗口是不是一个"占满整屏"的程序（游戏、全屏视频、全屏浏览器）。

        判定故意给 2 像素容差：无边框全屏的窗口常常比屏幕大一点或差一两个
        像素（有些游戏故意做成 1px 外扩防止边界闪烁），要求精确等于屏幕
        会漏判，表现就是"看全屏视频时状态条还杵在下面"。
        """
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return False
        r = rect_of(hwnd)
        cls = window_class(hwnd)
        zoomed = bool(user32.IsZoomed(hwnd))
        # 只记类名和坐标，不记可能含私人内容的窗口标题。
        self._fg_detail = (f"hwnd={hwnd} class={cls!r} zoomed={zoomed} "
                           f"rect=({r.left},{r.top},{r.right},{r.bottom})")
        if hwnd in (self._top_hwnd(), self._tray_hwnd):
            return False
        if cls in ("Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
            return False
        if not user32.IsWindowVisible(hwnd):
            return False
        # 普通最大化也可能盖满工作区，尤其在任务栏自动隐藏时；它不是全屏。
        if zoomed:
            return False
        sw, sh = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
        tol = 2
        return (r.left <= tol and r.top <= tol
                and r.right >= sw - tol and r.bottom >= sh - tol)

    # ---------- child：SetParent 内嵌（本机不显示，实验留档） ----------
    def _child_attach(self) -> bool:
        tray = user32.FindWindowW("Shell_TrayWnd", None)
        if not tray:
            return False
        self._tray_hwnd = tray
        tbr = rect_of(tray)
        x = self._slot_x(tbr) - tbr.left
        self._target_x = x
        top = user32.GetParent(self.root.winfo_id())
        style = user32.GetWindowLongW(top, GWL_STYLE)
        user32.SetWindowLongW(top, GWL_STYLE, (style | WS_CHILD) & ~WS_POPUP & 0xFFFFFFFF)
        user32.SetParent(top, tray)
        self._win = top
        user32.MoveWindow(top, x, 0, self.w, self.h, True)
        self._sample_fg()
        return True

    # ---------- 浮窗 ----------
    def _float_pos(self) -> tuple[int, int]:
        r = RECT()
        user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(r), 0)
        return r.left + (r.right - r.left - self.w) // 2, r.bottom - self.h - self.pad

    def _drag_start(self, event) -> None:
        self._drag_off = (event.x_root - self.root.winfo_x(), event.y_root - self.root.winfo_y())

    def _drag_move(self, event) -> None:
        dx, dy = self._drag_off
        self.root.geometry(f"{self.w}x{self.h}+{event.x_root - dx}+{event.y_root - dy}")

    def interval_text(self) -> str:
        if self.interval % 60 == 0:
            return f"{int(self.interval // 60)} 分钟"
        return f"{self.interval:g} 秒"

    def refresh(self) -> None:
        """手动刷新：正在读的时候点一下不做重复排队。"""
        started = self.sampler.refresh()
        if started:
            self.canvas.itemconfig(self.dot, fill=WARN)
            log_line("手动刷新")

    def _menu(self, event) -> None:
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(label="立即刷新", command=self.refresh)
        last = f"{self._last_ok:%H:%M:%S}" if self._last_ok else "尚未取到"
        menu.add_command(label=f"上次更新  {last}", state="disabled")
        menu.add_command(label=f"自动刷新  每 {self.interval_text()}", state="disabled")
        menu.add_separator()
        menu.add_command(label="退出", command=lambda: self.quit(user=True))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    # ---------- 看门狗 ----------
    def _z_watchdog(self) -> None:
        """点击托盘时 explorer 会立即抬高任务栏，单独快速恢复 z 序。"""
        try:
            if self.mode == "overlay" and not self._hidden:
                tray = user32.FindWindowW("Shell_TrayWnd", None)
                if tray and not self._is_above_taskbar(tray):
                    self._raise_above_taskbar()
                    self._z_fix += 1
                    if self._z_fix in (1, 100):
                        log_line(f"状态条被任务栏盖住，已重新置顶（累计 {self._z_fix} 次）")
        except Exception:
            pass
        self.root.after(250, self._z_watchdog)

    def _watchdog(self) -> None:
        try:
            self._tick_no += 1
            if self.mode == "overlay":
                tray = user32.FindWindowW("Shell_TrayWnd", None)
                if tray:
                    if tray != self._tray_hwnd:      # 资源管理器重启过
                        self._tray_hwnd = tray
                        self._apply_layered()
                        self.root.attributes("-topmost", True)
                    tbr = rect_of(tray)
                    fs = self.fullscreen_hide and self._fullscreen_fg(tbr)
                    hide = self._taskbar_hidden(tbr) or fs
                    if fs != self._fs_now:
                        self._fs_now = fs
                        msg = "检测到全屏程序，状态条暂时隐藏" if fs else "全屏结束，状态条恢复显示"
                        log_line(f"{msg}（{getattr(self, '_fg_detail', '无前台窗口信息')}）")
                    if hide and not self._hidden:
                        self.root.withdraw()
                        self._hidden = True
                    elif not hide and self._hidden:
                        self._apply_layered()          # 重新显示后透明键要重新挂
                        self.root.deiconify()
                        self.root.attributes("-topmost", True)
                        self._hidden = False
                    if not self._hidden:
                        x = self._slot_x(tbr)
                        if (x != self._target_x or rect_of(self.root.winfo_id()).top != tbr.top
                                or self.root.winfo_width() != self.w):
                            self._overlay_place()
                    if self._tick_no % RESAMPLE_EVERY == 0 and not self._hidden:
                        self._sample_fg()
            elif self.mode == "child":
                self._child_attach()
        except Exception:
            pass
        self.root.after(1500, self._watchdog)

    # ---------- 数据 ----------
    def _tick(self) -> None:
        try:
            while True:
                kind, payload = self.queue.get_nowait()
                if kind == "data":
                    self._apply(payload)
                elif kind == "state":
                    self._state(payload)
                else:
                    self._error(payload)
        except queue.Empty:
            pass
        except Exception:
            log_line("_tick 处理异常:\n" + traceback.format_exc())
        self.root.after(400, self._tick)

    def _age_text(self) -> str:
        """相对时间比绝对时间有用：旁边就是系统时钟，写 23:21 只会看串。"""
        if not self._last_ok:
            return ""
        sec = (datetime.now() - self._last_ok).total_seconds()
        if sec < 90:
            return "刚刚"
        if sec < 90 * 60:
            return f"{int(sec // 60)}分前"
        return f"{int(sec // 3600)}小时前"

    def _dot_by_battery(self) -> None:
        pct = self._last["battery_pct"] if self._last else 100
        self.canvas.itemconfig(self.dot, fill=OK if pct >= 30 else (WARN if pct >= 15 else BAD))

    def _apply(self, d: dict) -> None:
        first_success = self._last_ok is None
        recovered = self.state == "stale" and not first_success
        self._last = d
        self._last_ok = datetime.now()
        self.canvas.itemconfig(self.t_temp, text=f"{d['temperature_c']:.1f} ℃", fill=self._fg)
        self.canvas.itemconfig(self.t_hum, text=f"{d['humidity_pct']} %")
        self.canvas.itemconfig(self.t_volt, text=f"{d['voltage_v']:.2f}V")
        self.canvas.itemconfig(self.t_time, text=self._age_text(), fill=self._fg_dim)
        self.state = "live"
        self._dot_by_battery()
        self._relayout()
        if first_success or recovered:
            action = "首次读取成功" if first_success else "读取恢复"
            log_line(f"{action}: {d['temperature_c']:.1f}℃，{d['humidity_pct']}%，{d['voltage_v']:.2f}V")
        if self.selftest:
            print(f"[selftest] 取数成功: {d}", flush=True)
            self.root.after(2500, self._shot_and_quit)

    def _shot_and_quit(self) -> None:
        try:
            from PIL import ImageGrab

            tr = rect_of(self._tray_hwnd or user32.FindWindowW("Shell_TrayWnd", None))
            path = "probe_taskbar.png"
            ImageGrab.grab(bbox=(tr.left, max(0, tr.top - 2), tr.right, tr.bottom)).save(path)
            print(f"[selftest] 已截图 {path}", flush=True)
        except Exception as exc:
            print(f"[selftest] 截图失败: {exc}", flush=True)
        self.quit()

    def _state(self, state: str) -> None:
        self.state = state
        if state == "reading":
            if self._last is None:
                self.canvas.itemconfig(self.t_temp, text="读取中…", fill=self._fg_dim)
                self.canvas.itemconfig(self.t_hum, text="")
                self.canvas.itemconfig(self.t_volt, text="")
                self.canvas.itemconfig(self.t_time, text="")
                self._relayout()
            self.canvas.itemconfig(self.dot, fill=WARN)
        elif state == "stale":
            # 读失败：有旧值就留着旧值，只把圆点和时间标红，别让人以为是最新的
            self.canvas.itemconfig(self.dot, fill=BAD)
            if self._last is None:
                self.canvas.itemconfig(self.t_temp, text="读取失败", fill=BAD)
                self.canvas.itemconfig(self.t_hum, text="")
                self.canvas.itemconfig(self.t_volt, text="")
                self.canvas.itemconfig(self.t_time, text="")
            else:
                self.canvas.itemconfig(self.t_temp, fill=self._fg)
                self.canvas.itemconfig(self.t_time, text="读取失败", fill=BAD)
            self._relayout()
        elif state == "live":
            self._dot_by_battery()
            self.canvas.itemconfig(self.t_time, text=self._age_text(), fill=self._fg_dim)
            self._relayout()
        elif state == "offline":
            self.canvas.itemconfig(self.dot, fill=BAD)
            self.canvas.itemconfig(self.t_time, text="离线", fill=BAD)
            self._relayout()

    def _age_check(self) -> None:
        """数值放旧了也要看得出来：超过 1.8 个间隔就转黄点，顺便刷新「几分钟前」。"""
        try:
            if self.state == "live" and self._last_ok:
                txt = self._age_text()
                if self.canvas.itemcget(self.t_time, "text") != txt:
                    self.canvas.itemconfig(self.t_time, text=txt)
                    self._relayout()
                age = (datetime.now() - self._last_ok).total_seconds()
                if age > self.interval * 1.8:
                    self.canvas.itemconfig(self.dot, fill=WARN)
                else:
                    self._dot_by_battery()
        except Exception:
            pass
        self.root.after(15000, self._age_check)

    def _error(self, msg: str) -> None:
        log_line(msg)
        # pythonw 的 stderr 本来就指向同一个日志文件，再 print 会写两遍。
        stderr_name = getattr(sys.stderr, "name", "")
        stderr_is_log = bool(stderr_name) and os.path.abspath(stderr_name) == os.path.abspath(LOGFILE)
        if sys.stderr is not None and not stderr_is_log:
            print(f"{datetime.now():%H:%M:%S}  {msg}", file=sys.stderr, flush=True)
        if self.selftest:
            print(f"[selftest] 失败: {msg}", flush=True)
            self.root.after(1500, self.quit)

    def _bail(self) -> None:
        print("[selftest] 超时未取到数据", flush=True)
        self.quit()

    def quit(self, user: bool = False) -> None:
        self._user_quit = bool(user)
        if user:
            # 让守护进程知道这是"用户主动关的"，别再拉起来
            try:
                with open(QUIT_FLAG, "w", encoding="utf-8") as f:
                    f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} 用户退出\n")
            except Exception:
                pass
        self.sampler.stop()
        self.root.destroy()

    def run(self) -> None:
        log_line(f"启动 pid={os.getpid()} 间隔={self.interval_text()} mode={self.mode}")
        try:
            self.root.mainloop()
        finally:
            # 主循环正常返回会走到这里；强杀进程或关机可能没有这条退出记录。
            log_line(f"退出 pid={os.getpid()}")


def main() -> int:
    ap = argparse.ArgumentParser(description="任务栏温湿度显示")
    ap.add_argument("--mac", default=DEFAULT_MAC)
    ap.add_argument("--interval", type=float, default=300.0,
                    help="自动刷新间隔秒数，默认 300（5 分钟）")
    ap.add_argument("--tries", type=int, default=2, help="单次读取重试次数，默认 2")
    ap.add_argument("--timeout", type=float, default=30.0,
                    help="单次连接超时秒数，默认 30（实测需要 20~25 秒）")
    ap.add_argument("--pill", action="store_true", help="文字加深色胶囊底，更醒目")
    ap.add_argument("--float", action="store_true", help="浮窗模式（贴任务栏上方）")
    ap.add_argument("--child", action="store_true", help="实验：SetParent 内嵌（本机不显示）")
    ap.add_argument("--fullscreen", choices=("hide", "show"), default="hide",
                    help="有全屏程序时：hide=暂时隐藏（默认），show=照常显示")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    enable_dpi()
    redirect_stdio()
    enable_crash_dump()
    if not ensure_single_instance():
        print("已有实例在运行，本实例退出。", file=sys.stderr)
        log_line("重复启动被拦截（已有实例）")
        return 0
    # 手动启动时清掉上一次的退出标记，免得守护进程随后自己结束
    try:
        if os.path.exists(QUIT_FLAG):
            os.remove(QUIT_FLAG)
    except Exception:
        pass
    mode = "child" if args.child else ("float" if args.float else "overlay")
    while True:
        bar = StatusBar(args.mac, mode=mode, pill=args.pill, selftest=args.selftest,
                        interval=args.interval, tries=args.tries, timeout=args.timeout,
                        fullscreen_hide=args.fullscreen == "hide")
        bar.run()
        if bar._user_quit:
            return 42                       # 用户主动退出，别再重建
        if args.selftest:
            return 0
        # 主循环不是被"退出"结束的：大概率是某个回调把 Tk 带崩了。
        # 与其整个进程消失（屏幕上就是"东西没了"），不如原地重建窗口。
        log_line("主循环意外结束，3 秒后重建窗口")
        time.sleep(3)


if __name__ == "__main__":
    raise SystemExit(main())
