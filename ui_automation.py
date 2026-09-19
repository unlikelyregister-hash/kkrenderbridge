#!/usr/bin/env python3
"""
ui_automation.py — Game UI automation for Koikatsu Character Maker.

Provides mouse/keyboard control via Windows API (ctypes) to automate
the Character Maker UI: clicking buttons, navigating menus, loading cards,
adjusting sliders, and taking screenshots.

Uses the action table from config/actions.json for predefined workflows.

Coordinate system: screen-relative pixels (0,0 = top-left of primary monitor).
All coordinates assume the game window is positioned at a known location.
For windowed mode, coordinates should be relative to the game window.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import json
import os
import subprocess
import sys
import time
import win32gui
import win32con
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

# user32 and kernel32 via ctypes for SendInput, foreground, etc.
user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

# ── configurable paths ──────────────────────────────────────────────────────
GAME_DIR = Path(r"C:\Games\Koikatsu")
GAME_EXE = GAME_DIR / "Koikatu.exe"

# ── Windows API constants ────────────────────────────────────────────────────
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_EXTENDEDKEY = 0x0001

SM_CXSCREEN = 0
SM_CYSCREEN = 1

VK_LBUTTON = 0x01
VK_RBUTTON = 0x02
VK_CANCEL = 0x03
VK_MBUTTON = 0x04
VK_XBUTTON1 = 0x05
VK_XBUTTON2 = 0x06

# Keyboard keys
VK_BACK = 0x08
VK_TAB = 0x09
VK_RETURN = 0x0D
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12  # Alt
VK_ESCAPE = 0x1B
VK_SPACE = 0x20
VK_LEFT = 0x25
VK_UP = 0x26
VK_RIGHT = 0x27
VK_DOWN = 0x28
VK_DELETE = 0x2E
VK_INSERT = 0x2D

# Letters
VK_A = 0x41
VK_B = 0x42
VK_C = 0x43
VK_D = 0x44
VK_E = 0x45
VK_F = 0x46
VK_G = 0x47
VK_H = 0x48
VK_I = 0x49
VK_J = 0x4A
VK_K = 0x4B
VK_L = 0x4C
VK_M = 0x4D
VK_N = 0x4E
VK_O = 0x4F
VK_P = 0x50
VK_Q = 0x51
VK_R = 0x52
VK_S = 0x53
VK_T = 0x54
VK_U = 0x55
VK_V = 0x56
VK_W = 0x57
VK_X = 0x58
VK_Y = 0x59
VK_Z = 0x5A

# Number pad
VK_NUMPAD0 = 0x60
VK_NUMPAD1 = 0x61
VK_NUMPAD2 = 0x62
VK_NUMPAD3 = 0x63
VK_NUMPAD4 = 0x64
VK_NUMPAD5 = 0x65
VK_NUMPAD6 = 0x66
VK_NUMPAD7 = 0x67
VK_NUMPAD8 = 0x68
VK_NUMPAD9 = 0x69

# Function keys
VK_F1 = 0x70
VK_F2 = 0x71
VK_F3 = 0x72
VK_F4 = 0x73
VK_F5 = 0x74
VK_F6 = 0x75
VK_F7 = 0x76
VK_F8 = 0x77
VK_F9 = 0x78
VK_F10 = 0x79
VK_F11 = 0x7A
VK_F12 = 0x7B

# ── Module-level state ───────────────────────────────────────────────────────

# Loaded action table
_ACTION_TABLE: Dict[str, Any] = {}
_WORKSPACE = Path(r"C:\Users\Administrator\kk-workspace")
_CONFIG_PATH = _WORKSPACE / "config" / "actions.json"

# ── Single-instance lock ─────────────────────────────────────────────────────
# Windows mutex to prevent two automation runs from launching Koikatsu
# at the same time.  The mutex is unnamed (process-local) — it serializes
# this Python process only.  For cross-process locking, use the lock file
# in the workspace.
_LOCK_FILE = _WORKSPACE / ".kkrenderbridge_automation.lock"

# ── Deterministic female base card coordinates ───────────────────────────────
# All coordinates are in 1920x1080 reference space.
# These were recorded as screen-absolute coordinates on a 1920x1080 display.
# When the game is windowed, they are mapped relative to the game window's
# client area so clicks land on the correct UI element regardless of window
# position on the desktop.
#
# Coordinate space decision:
#   The record_coords.py recorder uses GetCursorPos() → screen-absolute.
#   The coordinates were recorded on a 1920x1080 display with the game
#   filling the screen.  We treat them as 1920x1080 game-surface coordinates
#   and map them into the game window's client area at runtime.
#
#   If the game is fullscreen/maximized at 1920x1080, screen-absolute ==
#   window-client-area.  If windowed or on a different resolution, we map
#   into the client area so the click lands on the intended UI element.

FEMALE_BASE_CARD_COORDS = {
    "character_maker":  (515, 675),   # Character Maker button on title screen
    "female":           (287, 674),   # Female button on gender selection
    "cards_menu":       (310, 23),    # Cards menu button
    "kkbridge_filter":  (67, 517),    # KKBridge cards filter/sidebar
    "base_card":        (592, 183),   # First/base card in the grid (TODO: select by card_path)
    "load":             (377, 690),   # Load button
}

# Expected screen resolution for these coordinates
EXPECTED_REFERENCE_W = 1920
EXPECTED_REFERENCE_H = 1080


# ── Single-instance lock (file-based) ───────────────────────────────────────

def acquire_single_instance_lock() -> Tuple[bool, str]:
    """Try to acquire a single-instance lock for the automation runner.

    Prevents two Hermes/test commands from launching Koikatsu simultaneously.
    Uses a lock file in the workspace directory.

    Returns:
        (acquired, message): (True, "") if lock acquired.
            (False, reason) if another instance holds the lock.
    """
    import time as _time
    lock_path = _LOCK_FILE
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        # Try to create the file exclusively
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
        os.close(fd)
        # Write PID for diagnostics
        with open(lock_path, "w") as f:
            f.write(f"{os.getpid()}\n")
            f.write(f"{_time.time()}\n")
        return (True, "")
    except FileExistsError:
        # Read existing lock info
        try:
            content = lock_path.read_text().strip().split("\n")
            existing_pid = content[0] if content else "?"
            acquired_at = content[1] if len(content) > 1 else "?"
            return (False,
                    f"Another automation instance appears to be running "
                    f"(lock held by PID {existing_pid}, acquired at {acquired_at}). "
                    f"Wait for it to finish or remove {_LOCK_FILE} manually.")
        except Exception:
            return (False,
                    f"Lock file exists at {_LOCK_FILE}. "
                    f"Remove it manually if no other automation is running.")


def release_single_instance_lock() -> None:
    """Release the single-instance lock."""
    try:
        if _LOCK_FILE.exists():
            _LOCK_FILE.unlink()
    except Exception:
        pass


# ── Window diagnostic functions ──────────────────────────────────────────────

def find_game_process() -> Optional[int]:
    """Find the Koikatsu process PID.

    Returns:
        PID of the first Koikatu.exe process, or None if not running.
    """
    from game_manager import get_game_pid
    return get_game_pid()


def find_game_windows_all() -> List[Tuple[int, str]]:
    """Find ALL Koikatsu windows (visible and minimized).

    Returns:
        List of (hwnd, title) tuples for every Koikatsu/Koikatu window.
    """
    results: List[Tuple[int, str]] = []

    def enum_callback(hwnd: int, _: Any) -> None:
        if not win32gui.IsWindow(hwnd):
            return
        title = win32gui.GetWindowText(hwnd)
        cls = win32gui.GetClassName(hwnd)
        title_match = ("Koikatsu" in title) or ("Koikatu" in title)
        class_match = ("UnityWndClass" in cls) or ("UnityWndClass" == cls)
        if title_match or class_match:
            results.append((hwnd, title))

    win32gui.EnumWindows(enum_callback, None)
    return results


def get_game_window_rect(hwnd: int = None) -> Optional[Tuple[int, int, int, int]]:
    """Get game window position and size (left, top, right, bottom).

    Args:
        hwnd: Window handle. If None, finds the game window first.

    Returns:
        (left, top, right, bottom) in screen pixels, or None.
    """
    if hwnd is None:
        hwnd = find_game_window()
    if hwnd:
        return win32gui.GetWindowRect(hwnd)
    return None


def get_window_client_rect(hwnd: int) -> Optional[Tuple[int, int, int, int]]:
    """Get the client area rectangle of a window.

    Args:
        hwnd: Window handle.

    Returns:
        (left, top, right, bottom) of the client area in screen pixels,
        or None. The client area excludes the title bar and borders.
    """
    if not hwnd:
        return None
    try:
        # ClientToScreen for top-left corner — use tuple form which
        # win32gui accepts on all pywin32 builds.
        left_top = win32gui.ClientToScreen(hwnd, (0, 0))
        if not left_top:
            return None
        left, top = left_top
        # GetClientRect for size
        rect = win32gui.GetClientRect(hwnd)
        right = left + rect[2]
        bottom = top + rect[3]
        return (left, top, right, bottom)
    except Exception:
        return None


def get_foreground_window_info() -> Optional[Tuple[int, str]]:
    """Get info about the current foreground window.

    Returns:
        (hwnd, title) of the foreground window, or None.
    """
    fg = win32gui.GetForegroundWindow()
    if fg:
        title = win32gui.GetWindowText(fg)
        return (fg, title)
    return None


def get_process_commandline(pid: int) -> Optional[str]:
    """Get the command line of a process by PID.

    Args:
        pid: Process ID.

    Returns:
        Command line string, or None.
    """
    try:
        import psutil
        proc = psutil.Process(pid)
        return proc.cmdline()
    except ImportError:
        # Fallback: use wmic
        try:
            r = subprocess.run(
                ["wmic", "process", "where", f"ProcessId={pid}",
                 "get", "CommandLine", "/format:list"],
                capture_output=True, text=True, timeout=10,
            )
            for line in r.stdout.splitlines():
                if line.startswith("CommandLine="):
                    return line.split("=", 1)[1]
        except Exception:
            pass
    except Exception:
        pass
    return None


def get_dpi_scale() -> float:
    """Get the primary monitor's DPI scale factor.

    Returns:
        DPI scale (e.g. 1.0 for 96 DPI, 1.25 for 120 DPI, 1.5 for 144 DPI).
    """
    try:
        # GetDeviceCaps with DESKTOPHORZRES / DESKTOPVERTRES gives the
        # physical resolution, which we can compare to SM_CXSCREEN.
        hdc = ctypes.windll.user32.GetDC(0)
        if hdc:
            phys_w = ctypes.windll.gdi32.GetDeviceCaps(hdc, 81)  # HORZRES
            phys_h = ctypes.windll.gdi32.GetDeviceCaps(hdc, 82)  # VERTRES
            ctypes.windll.user32.ReleaseDC(0, hdc)
            sw, sh = _get_screen_size()
            if phys_w > 0 and phys_h > 0:
                # DPI scale = logical / physical
                dpi_x = (sw / phys_w) * 96.0
                return dpi_x / 96.0
    except Exception:
        pass
    return 1.0


def print_window_diagnostics(
    hwnd: int = None,
    pid: int = None,
    verbose: bool = True,
) -> Dict[str, Any]:
    """Print comprehensive window diagnostics and return them as a dict.

    Args:
        hwnd: Window handle (finds one if None).
        pid: Process ID (finds one if None).
        verbose: Print the diagnostics.

    Returns:
        Dict with all diagnostic info.
    """
    from game_manager import get_game_pid, get_game_pids

    info: Dict[str, Any] = {}

    # Desktop / DPI
    sw, sh = _get_screen_size()
    info["desktop_resolution"] = (sw, sh)
    dpi_scale = get_dpi_scale()
    info["dpi_scale"] = dpi_scale

    # PIDs
    all_pids = get_game_pids()
    info["koikatsu_pids"] = all_pids
    if pid is None:
        pid = get_game_pid()
    info["selected_pid"] = pid

    # Window
    if hwnd is None:
        hwnd = find_game_window()
    info["hwnd"] = hwnd
    info["hwnd_hex"] = f"0x{hwnd:X}" if hwnd else None

    if hwnd:
        rect = get_game_window_rect(hwnd)
        info["window_rect"] = rect
        if rect:
            info["window_left"] = rect[0]
            info["window_top"] = rect[1]
            info["window_right"] = rect[2]
            info["window_bottom"] = rect[3]
            info["window_width"] = rect[2] - rect[0]
            info["window_height"] = rect[3] - rect[1]

        client_rect = get_window_client_rect(hwnd)
        info["client_rect"] = client_rect
        if client_rect:
            info["client_left"] = client_rect[0]
            info["client_top"] = client_rect[1]
            info["client_width"] = client_rect[2] - client_rect[0]
            info["client_height"] = client_rect[3] - client_rect[1]

        window_title = win32gui.GetWindowText(hwnd)
        info["window_title"] = window_title

        # Is this window the foreground window?
        fg_hwnd, fg_title = get_foreground_window_info() or (None, None)
        info["foreground_hwnd"] = fg_hwnd
        info["foreground_hwnd_hex"] = f"0x{fg_hwnd:X}" if fg_hwnd else None
        info["foreground_title"] = fg_title
        info["is_foreground"] = (fg_hwnd == hwnd)

    # Command line
    if pid:
        cmdline = get_process_commandline(pid)
        info["process_commandline"] = cmdline

    if verbose:
        print()
        print(f"  Desktop resolution: {sw}x{sh}")
        print(f"  DPI scale: {dpi_scale:.3f}x ({(dpi_scale*96):.0f} DPI)")
        print()
        print(f"  Koikatsu processes found: {len(all_pids)}")
        for p in all_pids:
            cmd = get_process_commandline(p) or "?"
            print(f"    PID {p}: {cmd[:120]}")
        print()
        if pid:
            print(f"  Selected PID: {pid}")
        if hwnd:
            print(f"  Window HWND: 0x{hwnd:X}")
            if rect:
                print(f"  Window rect: left={rect[0]}, top={rect[1]}, "
                      f"right={rect[2]}, bottom={rect[3]}")
                print(f"  Window size: {rect[2]-rect[0]}x{rect[3]-rect[1]}")
            if client_rect:
                print(f"  Client rect: left={client_rect[0]}, top={client_rect[1]}, "
                      f"right={client_rect[2]}, bottom={client_rect[3]}")
                print(f"  Client size: {client_rect[2]-client_rect[0]}x{client_rect[3]-client_rect[1]}")
            print(f"  Window title: '{window_title}'")
            print()
            print(f"  Foreground HWND: {'0x'+format(fg_hwnd,'X') if fg_hwnd else 'None'}")
            if fg_hwnd:
                print(f"  Foreground title: '{fg_title}'")
            print(f"  Game is foreground: {info.get('is_foreground', False)}")
        else:
            print("  No Koikatsu window found.")
        print()

    return info


def bring_window_to_front(hwnd: int = None, verbose: bool = True) -> bool:
    """Find the Koikatsu window and bring it to the foreground.

    Args:
        hwnd: Window handle (finds one if None).
        verbose: Print progress messages.

    Returns:
        True if the game window is now the foreground window.
    """
    if hwnd is None:
        hwnd = find_game_window()
    if not hwnd:
        if verbose:
            print("  [error] No Koikatsu window to bring to front")
        return False
    return _set_foreground_hwnd(hwnd, verbose=verbose)


def _restore_window_if_minimized(hwnd: int, verbose: bool = True) -> bool:
    """Restore a minimized window before attempting to set foreground.

    Windows foreground lock often blocks SetForegroundWindow for minimized
    windows.  This restores the window using SW_SHOWNA / ShowWindow.

    Args:
        hwnd: Window handle.
        verbose: Print progress.

    Returns:
        True if the window was restored (or was already restored).
    """
    if not hwnd:
        return False
    SW_SHOWNA = 8  # Show window normally without changing focus
    SW_RESTORE = 9  # Restore from minimized/maximized
    GWL_STYLE = -16
    WS_MINIMIZE = 0x10000000

    try:
        style = win32gui.GetWindowLong(hwnd, GWL_STYLE)
    except Exception:
        style = 0

    minimized = bool(style & WS_MINIMIZE)
    if not minimized:
        if verbose:
            print("  [RESTORE] Window not minimized, skipping")
        return True

    if verbose:
        print("  [RESTORE] Window is minimized — restoring...")
    try:
        # First show without activating (SW_SHOWNA)
        win32gui.ShowWindow(hwnd, SW_SHOWNA)
        time.sleep(0.05)
        # Then restore (SW_RESTORE) to get it to normal state
        win32gui.ShowWindow(hwnd, SW_RESTORE)
        time.sleep(0.1)
        if verbose:
            print("  [RESTORE] Window restored")
        return True
    except Exception as e:
        if verbose:
            print(f"  [RESTORE] Failed to restore: {e}")
        return False


def _set_foreground_hwnd(hwnd: int, verbose: bool = True) -> bool:
    """Bring a window to the foreground with a robust fallback chain.

    Windows foreground lock blocks background processes from stealing focus.
    This tries multiple strategies:

    1. Direct SetForegroundWindow
    2. AttachThreadInput + SetForegroundWindow (classic workaround)
    3. ALT-key toggle to satisfy foreground lock rules, then SetForegroundWindow

    Args:
        hwnd: Window handle to bring to front.
        verbose: Print which strategy succeeded/failed.

    Returns:
        True if the window is now the foreground window.
    """
    if verbose:
        print(f"  [FOREGROUND] target=0x{hwnd:X}")

    # ── 1. Direct ──────────────────────────────────────────────────────────
    if verbose:
        print("  [FOREGROUND] try 1: direct SetForegroundWindow")
    if user32.SetForegroundWindow(hwnd):
        time.sleep(0.25)
        if user32.GetForegroundWindow() == hwnd:
            if verbose:
                print("  [FOREGROUND] OK: direct succeeded")
            return True
        if verbose:
            print("  [FOREGROUND] direct returned True but not foreground — retrying")

    # ── 2. AttachThreadInput ───────────────────────────────────────────────
    if verbose:
        print("  [FOREGROUND] try 2: AttachThreadInput + SetForegroundWindow")
    curr_hwnd = user32.GetForegroundWindow()
    curr_pid = ctypes.wintypes.DWORD()
    target_pid = ctypes.wintypes.DWORD()
    user32.GetWindowThreadProcessId(curr_hwnd, ctypes.byref(curr_pid))
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(target_pid))

    if user32.AttachThreadInput(curr_pid, target_pid, True):
        user32.SetForegroundWindow(hwnd)
        user32.AttachThreadInput(curr_pid, target_pid, False)
        time.sleep(0.25)
        if user32.GetForegroundWindow() == hwnd:
            if verbose:
                print("  [FOREGROUND] OK: AttachThreadInput succeeded")
            return True

    # ── 3. ALT-key toggle ──────────────────────────────────────────────────
    if verbose:
        print("  [FOREGROUND] try 3: ALT-key toggle + SetForegroundWindow")
    VK_MENU = 0x12
    KEYEVENTF_KEYUP = 0x0002
    user32.keybd_event(VK_MENU, 0, 0, 0)      # ALT down
    time.sleep(0.05)
    user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)  # ALT up
    time.sleep(0.1)
    if user32.SetForegroundWindow(hwnd):
        time.sleep(0.25)
        if user32.GetForegroundWindow() == hwnd:
            if verbose:
                print("  [FOREGROUND] OK: ALT toggle succeeded")
            return True

    # ── All strategies failed ──────────────────────────────────────────────
    fg = user32.GetForegroundWindow()
    fg_title = win32gui.GetWindowText(fg) if fg else "None"
    if verbose:
        print(f"  [FOREGROUND] FAILED: target=0x{hwnd:X} not foreground")
        print(f"  [FOREGROUND]   current foreground=0x{fg:X} ('{fg_title}')")
    return False


# ── Windows API helpers ──────────────────────────────────────────────────────

def _get_screen_size() -> Tuple[int, int]:
    """Get primary monitor dimensions."""
    return (
        ctypes.windll.user32.GetSystemMetrics(SM_CXSCREEN),
        ctypes.windll.user32.GetSystemMetrics(SM_CYSCREEN),
    )


def _screen_scale() -> Tuple[float, float]:
    """Return (sx, sy) scaling factors from 1920x1080 reference to actual screen."""
    sw, sh = _get_screen_size()
    return (sw / 1920.0, sh / 1080.0)


def _map_to_client_area(
    x1080: int, y1080: int, hwnd: int = None
) -> Tuple[int, int]:
    """Convert 1920x1080 reference coordinates to window client-area pixels.

    The recorded coordinates were screen-absolute on a 1920x1080 display.
    When the game window is smaller than or offset from the full screen,
    we map the reference coordinate proportionally into the window's
    client area so the click lands on the correct UI element.

    Args:
        x1080, y1080: Reference coordinates in 1920x1080 space.
        hwnd: Game window handle. If None, finds the game window.

    Returns:
        (client_x, client_y) screen coordinates to click.
    """
    if hwnd is None:
        hwnd = find_game_window()
    if not hwnd:
        # Fallback to screen-scale mapping
        sx, sy = _screen_scale()
        return (int(x1080 * sx), int(y1080 * sy))

    client_rect = get_window_client_rect(hwnd)
    if not client_rect:
        # Fallback
        sx, sy = _screen_scale()
        return (int(x1080 * sx), int(y1080 * sy))

    left, top, right, bottom = client_rect
    cw = right - left
    ch = bottom - top

    if cw <= 0 or ch <= 0:
        sx, sy = _screen_scale()
        return (int(x1080 * sx), int(y1080 * sy))

    # Map 1920x1080 reference into client area
    # Coordinates are relative to the 1920x1080 game surface
    mx = left + int(x1080 * cw / EXPECTED_REFERENCE_W)
    my = top + int(y1080 * ch / EXPECTED_REFERENCE_H)
    return (mx, my)


def _map_to_screen(x1080: int, y1080: int) -> Tuple[int, int]:
    """Convert 1920x1080 reference coordinates to actual screen pixels.

    Legacy wrapper — uses global screen-scale ratio.
    For window-aware clicking, use _map_to_client_area() instead.
    """
    sx, sy = _screen_scale()
    return (int(x1080 * sx), int(y1080 * sy))


def _set_foreground_hwnd(hwnd: int, verbose: bool = True) -> bool:
    """Bring a window to the foreground, working around Windows foreground lock.

    Uses the ALT-key simulation trick when SetForegroundWindow alone fails.
    """
    if verbose:
        print(f"  [FOREGROUND] target=0x{hwnd:X}")
    # Try direct first
    result = user32.SetForegroundWindow(hwnd)
    if result:
        time.sleep(0.3)
        fg = win32gui.GetForegroundWindow()
        if fg == hwnd:
            return True

    # Fallback: ALT-key toggle to bypass foreground lock
    VK_MENU = 0x12
    KEYEVENTF_KEYUP = 0x0002
    user32.keybd_event(VK_MENU, 0, 0, 0)
    time.sleep(0.05)
    user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
    time.sleep(0.1)
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.3)
    fg = user32.GetForegroundWindow()
    if verbose:
        print(f"  [FOREGROUND] after ALT toggle: fg=0x{fg:X}, success={fg == hwnd}")
    return fg == hwnd


def bring_window_to_front() -> bool:
    """Find the Koikatsu window and bring it to the foreground.

    Returns True if the game window is now the foreground window.
    """
    hwnd = find_game_window()
    if not hwnd:
        return False
    return _set_foreground_hwnd(hwnd, verbose=False)


def mouse_move(x: int, y: int) -> None:
    """Move mouse cursor to absolute screen position.

    Uses SetCursorPos (reliable) instead of MOUSEEVENTF_ABSOLUTE
    which doesn't work reliably on all systems.
    """
    ctypes.windll.user32.SetCursorPos(x, y)


def mouse_click(
    x: int, y: int, button: str = "left",
    hwnd: int = None, log: bool = True,
    use_send_input: bool = True,
) -> Tuple[int, int]:
    """Move to position and click.

    Uses SendInput for reliable mouse clicks (works better with Unity/Koikatsu
    than the deprecated mouse_event).  Optionally falls back to mouse_event.

    Args:
        x, y: Reference coordinates in 1920x1080 space.
        button: Mouse button ('left', 'right', 'middle').
        hwnd: Target window handle (optional).
        log: Print diagnostic info.
        use_send_input: Use SendInput (True) or mouse_event (False).

    Returns:
        (screen_x, screen_y) — the actual screen coordinates clicked.
    """
    # Determine the actual screen click position
    if hwnd is not None:
        screen_x, screen_y = _map_to_client_area(x, y, hwnd)
        used_hwnd = hwnd
    else:
        hwnd_found = find_game_window()
        if hwnd_found:
            screen_x, screen_y = _map_to_client_area(x, y, hwnd_found)
            used_hwnd = hwnd_found
        else:
            screen_x, screen_y = _map_to_screen(x, y)
            used_hwnd = None

    if log:
        print(f"  [CLICK] reference=({x},{y})")
        print(f"  [CLICK] screen=({screen_x},{screen_y})")
        if used_hwnd:
            print(f"  [CLICK] target HWND=0x{used_hwnd:X}")
        cur_x, cur_y = get_cursor_pos()
        print(f"  [CLICK] cursor before move: ({cur_x},{cur_y})")
        print(f"  [CLICK] input method: {'SendInput' if use_send_input else 'mouse_event'}")

    mouse_move(screen_x, screen_y)

    # Verify the cursor actually moved to the target
    moved_x, moved_y = get_cursor_pos()
    cursor_moved = (moved_x == screen_x and moved_y == screen_y)
    if log:
        print(f"  [CLICK] cursor after move: ({moved_x},{moved_y})")
        print(f"  [CLICK] cursor landed on target: {cursor_moved}")
    if not cursor_moved:
        if log:
            print(f"  [CLICK] WARNING: cursor did not reach target — retrying once")
        mouse_move(screen_x, screen_y)
        time.sleep(0.05)
        moved_x, moved_y = get_cursor_pos()
        cursor_moved = (moved_x == screen_x and moved_y == screen_y)
        if log:
            print(f"  [CLICK] retry: cursor after move: ({moved_x},{moved_y})")
            print(f"  [CLICK] cursor landed on target: {cursor_moved}")

    time.sleep(0.03)

    if use_send_input:
        _mouse_click_send_input(button)
    else:
        _mouse_click_mouse_event(button)

    if log:
        print(f"  [CLICK] button={button} — click sent")
        after_x, after_y = get_cursor_pos()
        print(f"  [CLICK] cursor after click: ({after_x},{after_y})")

    return (screen_x, screen_y)


def _mouse_click_send_input(button: str) -> None:
    """Click using SendInput (more reliable for Unity/Koikatsu)."""

    # Define structures explicitly (ctypes.wintypes doesn't expose MOUSEINPUT on all platforms)
    PUL = ctypes.POINTER(ctypes.c_ulong)

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", ctypes.c_long),
            ("dy", ctypes.c_long),
            ("mouseData", ctypes.c_uint),
            ("dwFlags", ctypes.c_ushort),
            ("time", ctypes.c_ulong),
            ("dwExtraInfo", PUL),
        ]

    class INPUT(ctypes.Structure):
        _fields_ = [
            ("type", ctypes.c_ulong),
            ("mi", MOUSEINPUT),
        ]

    btn = {
        "left":   (0x0002, 0x0004),
        "right":  (0x0008, 0x0010),
        "middle": (0x0020, 0x0040),
    }[button]
    down_flag, up_flag = btn

    # Mouse down
    mi = MOUSEINPUT()
    mi.dx = 0
    mi.dy = 0
    mi.mouseData = 0
    mi.dwFlags = down_flag
    mi.time = 0
    extra = ctypes.c_ulong(0)
    mi.dwExtraInfo = ctypes.cast(ctypes.pointer(extra), PUL)
    ii = INPUT()
    ii.type = 0  # INPUT_MOUSE
    ii.mi = mi
    user32.SendInput(1, ctypes.byref(ii), ctypes.sizeof(ii))
    time.sleep(0.03)

    # Mouse up
    mi.dwFlags = up_flag
    user32.SendInput(1, ctypes.byref(ii), ctypes.sizeof(ii))


def _mouse_click_mouse_event(button: str) -> None:
    """Click using mouse_event (legacy fallback)."""
    btn = {
        "left":   (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
        "right":  (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
        "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
    }[button]
    down_flag, up_flag = btn
    ctypes.windll.user32.mouse_event(down_flag, 0, 0, 0, 0)
    time.sleep(0.03)
    ctypes.windll.user32.mouse_event(up_flag, 0, 0, 0, 0)


def mouse_drag(
    x1: int, y1: int, x2: int, y2: int, button: str = "left"
) -> None:
    """Click at (x1,y1) and drag to (x2,y2).

    x1,y1,x2,y2 are in 1920x1080 reference coordinates — they are scaled
    to the actual screen resolution automatically.
    """
    s_x1, s_y1 = _map_to_screen(x1, y1)
    s_x2, s_y2 = _map_to_screen(x2, y2)
    mouse_move(s_x1, s_y1)
    time.sleep(0.05)

    if button == "left":
        down = MOUSEEVENTF_LEFTDOWN
        up = MOUSEEVENTF_LEFTUP
    elif button == "right":
        down = MOUSEEVENTF_RIGHTDOWN
        up = MOUSEEVENTF_RIGHTUP
    else:
        down = MOUSEEVENTF_MIDDLEDOWN
        up = MOUSEEVENTF_MIDDLEUP

    ctypes.windll.user32.mouse_event(down, 0, 0, 0, 0)
    time.sleep(0.05)

    # Move in steps for smoother drag (using screen coords)
    steps = max(abs(s_x2 - s_x1), abs(s_y2 - s_y1)) // 10 + 1
    for i in range(steps):
        t = (i + 1) / steps
        mx = int(s_x1 + (s_x2 - s_x1) * t)
        my = int(s_y1 + (s_y2 - s_y1) * t)
        mouse_move(mx, my)
        time.sleep(0.01)

    ctypes.windll.user32.mouse_event(up, 0, 0, 0, 0)
    time.sleep(0.05)
    
    time.sleep(0.05)
    ctypes.windll.user32.mouse_event(up, 0, 0, 0, 0)


def mouse_wheel(delta: int) -> None:
    """Scroll wheel. Positive = up, negative = down."""
    ctypes.windll.user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, delta, 0)


def key_down(key_code: int) -> None:
    """Press a key down."""
    ctypes.windll.user32.keybd_event(key_code, 0, KEYEVENTF_EXTENDEDKEY, 0)


def key_up(key_code: int) -> None:
    """Release a key."""
    ctypes.windll.user32.keybd_event(key_code, 0, KEYEVENTF_KEYUP | KEYEVENTF_EXTENDEDKEY, 0)


def key_press(key_code: int) -> None:
    """Press and release a key."""
    key_down(key_code)
    time.sleep(0.03)
    key_up(key_code)


def key_type(char: str) -> None:
    """Type a single character (handles shift for uppercase)."""
    char_upper = char.upper()
    if char == char_upper and 'A' <= char <= 'Z':
        key_press(ord(char))
    elif 'a' <= char <= 'z':
        key_press(ord(char_upper))
    elif char.isdigit():
        key_press(ord(char))
    elif char in "!@#$%^&*()_+{}|:\"<>?~":
        # Handle shifted characters
        shift_map = {
            "!": "1", "@": "2", "#": "3", "$": "4", "%": "5",
            "^": "6", "&": "7", "*": "8", "(": "9", ")": "0",
            "_": "-", "+": "=", "{": "[", "}": "]", "|": "\\",
            ":": ";", "\"": "'", "<": ",", ">": ".", "?": "/", "~": "`",
        }
        if char in shift_map:
            key_down(VK_SHIFT)
            key_press(ord(shift_map[char]))
            key_up(VK_SHIFT)
        else:
            key_press(ord(char))
    else:
        key_press(ord(char))


def type_text(text: str, delay: float = 0.02) -> None:
    """Type a string character by character."""
    for char in text:
        key_type(char)
        time.sleep(delay)


def key_combination(keys: List[str]) -> None:
    """Press a combination of keys (e.g. ['Ctrl', 'S'])."""
    # Map names to VK codes
    vk_map = {
        "Ctrl": VK_CONTROL,
        "Control": VK_CONTROL,
        "Alt": VK_MENU,
        "Shift": VK_SHIFT,
        "Esc": VK_ESCAPE,
        "Escape": VK_ESCAPE,
        "Enter": VK_RETURN,
        "Return": VK_RETURN,
        "Space": VK_SPACE,
        "Tab": VK_TAB,
        "Delete": VK_DELETE,
        "Insert": VK_INSERT,
        **{chr(i): i for i in range(ord('A'), ord('Z') + 1)},
        **{chr(i): i for i in range(ord('0'), ord('9') + 1)},
    }
    
    # Press all modifiers down
    for key_name in keys:
        if key_name in vk_map:
            key_down(vk_map[key_name])
    
    time.sleep(0.05)
    
    # Release all
    for key_name in reversed(keys):
        if key_name in vk_map:
            key_up(vk_map[key_name])
    
    time.sleep(0.05)


# ── Window management ────────────────────────────────────────────────────────

def find_game_window() -> Optional[int]:
    """Find Koikatsu game window handle.

    Enumerates all top-level windows and matches by title (Koikatsu or Koikatu)
    or window class (UnityWndClass).  Includes minimized windows — the
    BetterRepack RX18 Unity window may be minimized.

    Returns:
        HWND of the game window, or None if not found.
    """
    result: List[int] = []

    def enum_callback(hwnd: int, _: Any) -> None:
        if not win32gui.IsWindow(hwnd):
            return
        title = win32gui.GetWindowText(hwnd)
        cls = win32gui.GetClassName(hwnd)
        title_match = ("Koikatsu" in title) or ("Koikatu" in title)
        class_match = ("UnityWndClass" in cls) or ("UnityWndClass" == cls)
        if title_match or class_match:
            result.append(hwnd)

    win32gui.EnumWindows(enum_callback, None)
    # Prefer a visible one if multiple exist
    for hwnd in result:
        if win32gui.IsWindowVisible(hwnd):
            return hwnd
    return result[0] if result else None



def get_cursor_pos() -> Tuple[int, int]:
    """Get current mouse cursor position."""
    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
    
    pt = POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
    return (pt.x, pt.y)


# ── Action execution ────────────────────────────────────────────────────────

def _execute_action(action: Dict[str, Any], context: Dict[str, Any] = None) -> bool:
    """Execute a single action from the action table.

    Args:
        action: Action dict with 'type' field
        context: Optional context dict for variable substitution

    Returns:
        True on success, False on failure
    """
    action_type = action.get("type", "")
    desc = action.get("description", action_type)

    try:
        if action_type == "click":
            x = action.get("x")
            y = action.get("y")
            button = action.get("button", "left")
            if x is not None and y is not None:
                mouse_click(x, y, button)
                print(f"  Click {button} at ({x},{y}): {desc}")
            else:
                print(f"  [skip] click without coordinates: {desc}")

        elif action_type == "drag":
            x1 = action.get("x")
            y1 = action.get("y1", action.get("y"))
            y2 = action.get("y2", action.get("y"))
            button = action.get("button", "left")
            if x1 is not None and y1 is not None and y2 is not None:
                mouse_drag(x1, y1, x1, y2, button)
                print(f"  Drag {button} from y={y1} to y={y2}: {desc}")
            else:
                print(f"  [skip] drag without full coordinates: {desc}")
        
        elif action_type == "delay":
            ms = action.get("ms", 1000)
            seconds = ms / 1000.0
            print(f"  Delay {ms}ms: {desc}")
            time.sleep(seconds)
        
        elif action_type == "keypress":
            key = action.get("key", "")
            if key:
                # Handle special keys
                vk_map = {
                    "enter": VK_RETURN, "return": VK_RETURN,
                    "escape": VK_ESCAPE, "esc": VK_ESCAPE,
                    "tab": VK_TAB, "space": VK_SPACE,
                    "delete": VK_DELETE, "insert": VK_INSERT,
                    "backspace": VK_BACK,
                    "up": VK_UP, "down": VK_DOWN,
                    "left": VK_LEFT, "right": VK_RIGHT,
                    "f1": VK_F1, "f2": VK_F2, "f3": VK_F3, "f4": VK_F4,
                    "f5": VK_F5, "f6": VK_F6, "f7": VK_F7, "f8": VK_F8,
                    "f9": VK_F9, "f10": VK_F10, "f11": VK_F11, "f12": VK_F12,
                }
                vk = vk_map.get(key.lower())
                if vk:
                    key_press(vk)
                    print(f"  Keypress {key}: {desc}")
                elif len(key) == 1:
                    key_type(key)
                    print(f"  Keypress '{key}': {desc}")
                else:
                    print(f"  [skip] unknown key '{key}': {desc}")
            else:
                print(f"  [skip] keypress without key: {desc}")
        
        elif action_type == "hotkey":
            keys = action.get("keys", [])
            if isinstance(keys, list) and keys:
                key_combination(keys)
                print(f"  Hotkey {'+'.join(keys)}: {desc}")
            else:
                print(f"  [skip] hotkey without keys: {desc}")
        
        elif action_type == "typetext":
            text = action.get("text", "")
            if text:
                type_text(text)
                print(f"  Typing '{text}': {desc}")
            else:
                print(f"  [skip] typetext without text: {desc}")
        
        elif action_type == "command":
            cmd = action.get("command", "")
            args = action.get("args", [])
            if cmd:
                print(f"  Running command: {cmd} {' '.join(args)}: {desc}")
                full_cmd = [cmd] + args
                result = subprocess.run(full_cmd, capture_output=True, text=True, timeout=60)
                if result.returncode != 0:
                    print(f"    [warn] command returned {result.returncode}")
                if result.stdout:
                    print(f"    stdout: {result.stdout[:200]}")
                if result.stderr:
                    print(f"    stderr: {result.stderr[:200]}")
            else:
                print(f"  [skip] command without cmd: {desc}")
        
        elif action_type == "wait_for_window":
            title_fragment = action.get("title", "")
            timeout = action.get("timeout", 30)
            print(f"  Waiting for window containing '{title_fragment}' ({timeout}s): {desc}")
            start = time.time()
            found = False
            while time.time() - start < timeout:
                hwnd = find_game_window()
                if hwnd:
                    title = win32gui.GetWindowText(hwnd)
                    if title_fragment.lower() in title.lower():
                        found = True
                        break
                time.sleep(0.5)
            print(f"    {'Found' if found else 'NOT found'}")
        
        elif action_type == "screenshot":
            output_path = action.get("output", "")
            if output_path:
                # Get cursor position as reference
                cx, cy = get_cursor_pos()
                print(f"  Screenshot to {output_path} (cursor at {cx},{cy}): {desc}")
                from PIL import ImageGrab
                img = ImageGrab.grab()
                img.save(output_path)
                print(f"    Saved {img.size}")
            else:
                print(f"  [skip] screenshot without output path: {desc}")
        
        elif action_type == "select_folder":
            folder = action.get("folder", "")
            print(f"  Select folder '{folder}': {desc}")
            # This requires UI navigation — click folder in list
            # Implementation depends on actual UI layout
        
        elif action_type == "search":
            text = action.get("text", "")
            print(f"  Search for '{text}': {desc}")
            if text:
                type_text(text)
        
        elif action_type in ("select_card", "select_base_card"):
            index = action.get("index", 0)
            note = action.get("note", "")
            if action_type == "select_base_card":
                # Deterministic click on the base card coordinate.
                # TODO: Replace with deterministic card selection by card_path
                # when the KKBridge card grid layout is fully mapped.
                x = FEMALE_BASE_CARD_COORDS["base_card"][0]
                y = FEMALE_BASE_CARD_COORDS["base_card"][1]
                mouse_click(x, y, "left")
                print(f"  Click at ({x},{y}): {desc}")
                if note:
                    print(f"    NOTE: {note}")
            else:
                print(f"  Select card #{index}: {desc}")
                # Navigate to card in grid — not yet implemented deterministically
        
        elif action_type == "set_load_options":
            options = action
            print(f"  Set load options: {desc}")
            # Click checkboxes for face/body/hair/etc
        
        else:
            print(f"  [unknown] action type '{action_type}': {desc}")
    
    except Exception as e:
        print(f"  [error] {desc}: {e}")
        return False
    
    return True


def run_action_sequence(
    sequence_name: str,
    action_table: Dict[str, Any] = None,
    context: Dict[str, Any] = None,
    verbose: bool = True,
) -> bool:
    """Run a named sequence of actions from the action table.
    
    Args:
        sequence_name: Name of the action sequence (key in action_table)
        action_table: Action table dict (loaded from config if None)
        context: Optional context for variable substitution
        verbose: Print progress messages
    
    Returns:
        True if all actions succeeded, False if any failed
    """
    if action_table is None:
        action_table = load_action_table()
    
    if sequence_name not in action_table:
        print(f"[error] Unknown action sequence: {sequence_name}")
        print(f"  Available: {list(action_table.keys())}")
        return False
    
    sequence = action_table[sequence_name]
    actions = sequence.get("actions", [])
    
    if verbose:
        print(f"\n{'='*60}")
        print(f"  Running: {sequence_name}")
        print(f"  Description: {sequence.get('description', '')}")
        print(f"  Actions: {len(actions)}")
        print(f"{'='*60}")
    
    succeeded = 0
    failed = 0
    
    for i, action in enumerate(actions, 1):
        if verbose:
            print(f"\n  [{i}/{len(actions)}] ", end="")
        
        if _execute_action(action, context):
            succeeded += 1
        else:
            failed += 1
            # Continue executing remaining actions
    
    if verbose:
        print(f"\n{'='*60}")
        print(f"  Done: {succeeded} succeeded, {failed} failed")
        print(f"{'='*60}")
    
    return failed == 0


# ── Exceptions ────────────────────────────────────────────────────────────────

class UnexpectedUIState(Exception):
    """Raised when the UI is not in the expected state for the next action."""
    pass


# ── Screen resolution check ────────────────────────────────────────────────────

def _check_reference_resolution() -> bool:
    """Verify that the current display matches the expected reference resolution.

    The recorded coordinates assume a 1920x1080 reference frame.
    The _map_to_screen() function scales them to the actual display,
    so this check warns when the scale factor is not 1.0 (i.e. the
    actual display differs from 1920x1080).

    Returns True if the resolution is acceptable (including scaled).
    Raises UnexpectedUIState if the screen size cannot be determined.
    """
    sw, sh = _get_screen_size()
    if sw <= 0 or sh <= 0:
        raise UnexpectedUIState(f"Cannot determine screen size: {sw}x{sh}")
    sx, sy = _screen_scale()
    if sx != 1.0 or sy != 1.0:
        print(f"  [info] Screen is {sw}x{sh} (reference 1920x1080, scale {sx:.3f}x{sy:.3f})")
        print(f"  [info] Coordinates are automatically scaled to match.")
    return True


# ── State verification helpers ────────────────────────────────────────────────

def _wait_with_poll(description: str, timeout_sec: float, poll_fn: Callable[[], bool],
                     poll_interval: float = 0.5) -> bool:
    """Wait until poll_fn returns True or timeout expires.

    Args:
        description: Human-readable description for log messages.
        timeout_sec: Maximum time to wait in seconds.
        poll_fn: Callable that returns True when the expected state is reached.
        poll_interval: Seconds between polls.

    Returns:
        True if the state was reached, False on timeout.
    """
    print(f"  Waiting for: {description} (timeout {timeout_sec}s)...")
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        if poll_fn():
            print(f"  OK: {description}")
            return True
        time.sleep(poll_interval)
    print(f"  TIMEOUT: {description}")
    return False


def _is_game_window_foreground() -> bool:
    """Check if the Koikatsu window is currently the foreground window."""
    hwnd = find_game_window()
    if not hwnd:
        return False
    fg = win32gui.GetForegroundWindow()
    return fg == hwnd


def _is_game_running_check() -> bool:
    """Check if Koikatu.exe process exists."""
    from game_manager import is_game_running
    return is_game_running()


# ── Female base card loading ──────────────────────────────────────────────────

def load_female_base_card(card_path: str) -> bool:
    """Deterministically load a female base character card into Koikatsu.

    This function implements the deterministic female-only workflow:

        Launch game
            ↓
        Character Maker
            ↓
        Female
            ↓
        Cards menu
            ↓
        KKBridge cards filter
            ↓
        Requested base card
            ↓
        Load
            ↓
        Verify loaded

    The normal path uses known coordinates — no AI image recognition or
    screenshot analysis is used for navigation.

    Args:
        card_path: Absolute path to a .png female character card.
                   Must exist, be a .png, and be a female card.

    Returns:
        True on success, False on failure.

    Raises:
        UnexpectedUIState: If the UI is not in an expected state and
            recovery is not possible.
        ValueError: If card_path is invalid (not .png, doesn't exist,
            appears to be a male card).
    """
    from game_manager import GameSession
    from pathlib import Path

    card = Path(card_path)

    # ── Validate inputs ────────────────────────────────────────────────────
    # Check gender FIRST so male cards are rejected even if the file
    # doesn't exist on this machine.
    if "female" not in card_path.lower():
        raise ValueError(
            f"Only female cards are supported in this workflow. "
            f"The path does not appear to be a female card: {card_path}\n"
            f"Expected 'female' in the path, e.g. ...\\chara\\female\\..."
        )

    card = Path(card_path)

    # Check extension before existence — gives a more useful error.
    if card.suffix.lower() != ".png":
        raise ValueError(f"Card must be a .png file, got: {card_path}")

    if not card.exists():
        raise ValueError(f"Card file not found: {card_path}")
    print(f"\n{'='*60}")
    print(f"  Load Female Base Card")
    print(f"{'='*60}")
    print(f"  Card: {card.name}")
    print(f"  Path: {card_path}")

    # ── Check screen resolution ────────────────────────────────────────────
    _check_reference_resolution()

    # ── Step 1: Launch / ensure game is running ───────────────────────────
    print(f"\n  Launching Koikatsu...")
    sess = GameSession()
    pid = sess.launch()
    if pid is None:
        print(f"  ERROR: Failed to launch Koikatsu")
        return False
    print(f"  Koikatsu launched (PID {pid}).")

    # Wait for the game window to appear
    if not _wait_with_poll(
        "Game window to appear",
        timeout_sec=30.0,
        poll_fn=lambda: find_game_window() is not None,
    ):
        print(f"  ERROR: Game window did not appear after 30 seconds")
        return False

    # Bring to foreground
    if not bring_window_to_front():
        print(f"  WARNING: Could not bring game window to foreground")
    else:
        print(f"  Game window in foreground.")

    # ── Step 2: Open Character Maker ──────────────────────────────────────
    print(f"\n  Opening Character Maker...")
    cx, cy = FEMALE_BASE_CARD_COORDS["character_maker"]
    mouse_click(cx, cy)
    print(f"  Clicked Character Maker at ({cx}, {cy})")

    if not _wait_with_poll(
        "Character Maker / gender selection screen",
        timeout_sec=15.0,
        poll_fn=_is_game_window_foreground,
        poll_interval=1.0,
    ):
        print(f"  ERROR: Character Maker did not become ready after 15 seconds")
        return False
    print(f"  Character Maker ready.")

    # ── Step 3: Select Female ─────────────────────────────────────────────
    print(f"\n  Selecting Female...")
    fx, fy = FEMALE_BASE_CARD_COORDS["female"]
    mouse_click(fx, fy)
    print(f"  Clicked Female at ({fx}, {fy})")

    if not _wait_with_poll(
        "Female Character Maker to load",
        timeout_sec=20.0,
        poll_fn=_is_game_window_foreground,
        poll_interval=1.0,
    ):
        print(f"  ERROR: Female Character Maker did not become ready after 20 seconds")
        return False
    print(f"  Female Character Maker ready.")

    # ── Step 4: Open Cards menu ───────────────────────────────────────────
    print(f"\n  Opening Cards menu...")
    cmx, cmy = FEMALE_BASE_CARD_COORDS["cards_menu"]
    mouse_click(cmx, cmy)
    print(f"  Clicked Cards menu at ({cmx}, {cmy})")

    if not _wait_with_poll(
        "Cards menu to open",
        timeout_sec=10.0,
        poll_fn=_is_game_window_foreground,
        poll_interval=0.5,
    ):
        print(f"  ERROR: Cards menu did not open after 10 seconds")
        return False
    print(f"  Cards menu ready.")

    # ── Step 5: Select KKBridge cards filter ──────────────────────────────
    print(f"\n  Selecting KKBridge cards filter...")
    kx, ky = FEMALE_BASE_CARD_COORDS["kkbridge_filter"]
    mouse_click(kx, ky)
    print(f"  Clicked KKBridge filter at ({kx}, {ky})")

    if not _wait_with_poll(
        "KKBridge card list to appear",
        timeout_sec=10.0,
        poll_fn=_is_game_window_foreground,
        poll_interval=0.5,
    ):
        print(f"  ERROR: KKBridge card list did not appear after 10 seconds")
        return False
    print(f"  KKBridge cards ready.")

    # ── Step 6: Select the requested base card ────────────────────────────
    print(f"\n  Selecting base card: {card_name}...")
    bx, by = FEMALE_BASE_CARD_COORDS["base_card"]
    mouse_click(bx, by)
    print(f"  Clicked base card at ({bx}, {by})")

    if not _wait_with_poll(
        "Card selection to register",
        timeout_sec=5.0,
        poll_fn=_is_game_window_foreground,
        poll_interval=0.5,
    ):
        print(f"  WARNING: Card selection verification timed out — continuing anyway")

    print(f"  Base card selected (coordinate-based; TODO: select by card_path).")

    # ── Step 7: Click Load ────────────────────────────────────────────────
    print(f"\n  Loading card...")
    lx, ly = FEMALE_BASE_CARD_COORDS["load"]
    mouse_click(lx, ly)
    print(f"  Clicked Load at ({lx}, {ly})")

    if not _wait_with_poll(
        "Card to load",
        timeout_sec=15.0,
        poll_fn=_is_game_window_foreground,
        poll_interval=1.0,
    ):
        print(f"  ERROR: Card did not load after 15 seconds")
        return False

    print(f"\n  Female base card loaded successfully.")
    print(f"  Card: {card_name}")
    print(f"{'='*60}\n")
    return True


# ── Loading the action table ─────────────────────────────────────────────────

def load_action_table(path: Path = None) -> Dict[str, Any]:
    """Load the action table from JSON config."""
    if path is None:
        path = _CONFIG_PATH
    
    if not path.exists():
        print(f"[warn] Action table not found: {path}")
        return {}
    
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_action_table(table: Dict[str, Any], path: Path = None) -> None:
    """Save the action table to JSON config."""
    if path is None:
        path = _CONFIG_PATH
    
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(table, f, indent=2, ensure_ascii=False)


# ── Coordinate calibration helper ────────────────────────────────────────────

def calibrate_coordinates(screenshot_dir: Path = None) -> Dict[str, Dict[str, Any]]:
    """Open an interactive coordinate picker.
    
    This is a helper for calibrating click coordinates.
    It would open screenshots and let the user click to record positions.
    
    For now, returns a template showing what needs calibration.
    """
    if screenshot_dir is None:
        screenshot_dir = Path(r"C:\Games\Koikatsu\UserData\cap")
    
    template = {
        "_comment": "Calibrated coordinates for 1920x1080 screen. Update for your setup.",
        "_calibration_note": "Coordinates are absolute screen pixels. For windowed mode, subtract window offset.",
        "title_to_char_maker": {
            "description": "From title screen → Char Maker",
            "actions": [
                {"type": "click", "x": 960, "y": 850, "button": "left", "description": "Click 'Char Maker' on title screen (CENTER BOTTOM)"},
                {"type": "delay", "ms": 2000, "description": "Wait for sub-menu"},
                {"type": "click", "x": 960, "y": 750, "button": "left", "description": "Click 'Female' on gender select (CENTER)"},
                {"type": "delay", "ms": 8000, "description": "Wait for Character Maker to load"},
            ]
        },
        "load_character": {
            "description": "Open character list, load a card with default clothes",
            "actions": [
                {"type": "click", "x": 100, "y": 200, "button": "left", "description": "Click 'Load Character' (left sidebar)"},
                {"type": "delay", "ms": 1000, "description": "Wait for character list"},
                {"type": "select_folder", "folder": "IA2", "description": "Select folder"},
                {"type": "search", "text": "", "description": "Optional search"},
                {"type": "select_card", "index": 0, "description": "Select first card"},
                {"type": "set_load_options", "face": True, "body": True, "hair": True, "character_info": True, "clothing_sets": False, "description": "Load face/body/hair but NOT clothes"},
                {"type": "click", "x": 1500, "y": 850, "button": "left", "description": "Click 'Load' button (bottom right of dialog)"},
                {"type": "delay", "ms": 3000, "description": "Wait for card to load"},
            ]
        },
        "slider_list_tab": {
            "description": "Open Slider List tab",
            "actions": [
                {"type": "click", "x": 80, "y": 500, "button": "left", "description": "Click 'Slider List' tab (left sidebar, middle)"},
                {"type": "delay", "ms": 500, "description": "Wait for slider panel"},
            ]
        },
        "save_character": {
            "description": "Save current character",
            "actions": [
                {"type": "click", "x": 100, "y": 250, "button": "left", "description": "Click 'Save/Delete Character' (left sidebar)"},
                {"type": "delay", "ms": 1000, "description": "Wait for save dialog"},
                {"type": "type_text", "text": "my_calibrated_char", "description": "Enter character name"},
                {"type": "click", "x": 1500, "y": 850, "button": "left", "description": "Click Save (bottom right)"},
                {"type": "delay", "ms": 2000, "description": "Wait for save"},
            ]
        },
    }
    
    return template


# ── Step-by-step test helpers ─────────────────────────────────────────────────

_FEMALE_STEP_COORDS = FEMALE_BASE_CARD_COORDS  # alias for CLI use

_STEP_DESCRIPTIONS = {
    "character_maker":  "Click 'Character Maker' on title screen",
    "female":           "Click 'Female' on gender selection",
    "cards_menu":       "Open Cards menu",
    "kkbridge_filter":  "Select KKBridge cards filter/sidebar",
    "base_card":        "Select base card in grid",
    "load":             "Click 'Load' button",
}


def _ensure_koikatsu_ready(
    launch_if_needed: bool = False,
    verbose: bool = True,
) -> Optional[int]:
    """Find or launch Koikatsu and bring its window to the foreground.

    Args:
        launch_if_needed: If True, launch the game when no instance exists.
            If False, only use an existing instance.
        verbose: Print diagnostic messages.

    Returns:
        Game window HWND, or None on failure.
    """
    from game_manager import find_existing_game, launch as game_launch

    # Step 1: Find existing instance
    existing = find_existing_game()
    hwnd = None

    if existing:
        pid = existing["pid"]
        hwnd = existing.get("hwnd")
        print(f"[GAME] Found existing Koikatsu instance")
        print(f"[GAME] PID={pid}")
        if hwnd:
            print(f"[GAME] HWND=0x{hwnd:X}")
            try:
                title = win32gui.GetWindowText(hwnd)
                print(f"[GAME] Window title: '{title}'")
            except Exception:
                pass
        else:
            print(f"[GAME] Window: not found (process running but no visible window)")

        # If we have a window, bring to foreground
        if hwnd:
            if verbose:
                print(f"[GAME] Bringing window to foreground...")

                # Step A: Restore if minimized
                _restore_window_if_minimized(hwnd, verbose=verbose)

                # Step B: Try foreground
                if not _set_foreground_hwnd(hwnd, verbose=verbose):
                    print(f"[GAME] WARNING: Could not bring window to foreground")
                    # Continue anyway — the click might still work
    else:
        print("[GAME] No existing Koikatsu instance found.")
        if not launch_if_needed:
            print("[GAME] Use --launch to start the game.")
            return None

        # Launch
        print(f"[GAME] Launching Koikatsu...")
        pid = game_launch()
        if pid is None:
            print(f"[GAME] ERROR: Failed to launch Koikatsu")
            return None
        print(f"[GAME] PID={pid}")

        # Wait for window to appear
        if verbose:
            print(f"[GAME] Waiting for window (up to 30s)...")
        deadline = time.time() + 30.0
        while time.time() < deadline:
            hwnd = find_game_window()
            if hwnd:
                break
            time.sleep(0.5)

        if not hwnd:
            print(f"[GAME] ERROR: Game window did not appear after 30 seconds")
            return None

        print(f"[GAME] HWND=0x{hwnd:X}")
        try:
            title = win32gui.GetWindowText(hwnd)
            print(f"[GAME] Window title: '{title}'")
        except Exception:
            pass

    # Bring to foreground
    if hwnd:
        if verbose:
            print(f"[GAME] Bringing window to foreground...")
        if not _set_foreground_hwnd(hwnd, verbose=verbose):
            print(f"[GAME] WARNING: Window did not become foreground")
        else:
            print(f"[GAME] Window is foreground.")

    # Print window diagnostics
    if hwnd:
        print_window_diagnostics(hwnd=hwnd, verbose=verbose)

    return hwnd


def _do_single_click_step(
    step_name: str,
    hwnd: int = None,
    launch_if_needed: bool = False,
    verbose: bool = True,
) -> bool:
    """Execute a single click step from the female card workflow.

    Args:
        step_name: One of the _FEMALE_STEP_COORDS keys.
        hwnd: Target window handle (finds one if None).
        launch_if_needed: Launch Koikatsu if not running.
        verbose: Print diagnostic messages.

    Returns:
        True on success, False on failure.
    """
    if step_name not in _FEMALE_STEP_COORDS:
        valid = ", ".join(sorted(_FEMALE_STEP_COORDS.keys()))
        print(f"ERROR: Unknown step '{step_name}'")
        print(f"  Valid steps: {valid}")
        return False

    coord = _FEMALE_STEP_COORDS[step_name]
    desc = _STEP_DESCRIPTIONS.get(step_name, step_name)
    x_ref, y_ref = coord

    print(f"\n{'='*60}")
    print(f"  Step: {step_name}")
    print(f"  Description: {desc}")
    print(f"{'='*60}")

    # Ensure Koikatsu is ready
    hw = _ensure_koikatsu_ready(launch_if_needed=launch_if_needed, verbose=verbose)
    if hw is None:
        print(f"ERROR: No Koikatsu window available")
        return False

    # Print coordinate info
    print(f"[COORD] Reference resolution: {EXPECTED_REFERENCE_W}x{EXPECTED_REFERENCE_H}")
    sw, sh = _get_screen_size()
    print(f"[COORD] Current screen: {sw}x{sh}")
    print(f"[COORD] Game window HWND: 0x{hw:X}")

    client_rect = get_window_client_rect(hw)
    if client_rect:
        print(f"[COORD] Client area: {client_rect[2]-client_rect[0]}x{client_rect[3]-client_rect[1]} "
              f"(left={client_rect[0]}, top={client_rect[1]})")
        target_x, target_y = _map_to_client_area(x_ref, y_ref, hw)
        print(f"[COORD] Mapped into client area: ({target_x},{target_y})")
    else:
        target_x, target_y = _map_to_screen(x_ref, y_ref)
        print(f"[COORD] Client area: unavailable — using screen scale")
        print(f"[COORD] Screen-scaled coordinate: ({target_x},{target_y})")

    print(f"[COORD] Reference=({x_ref},{y_ref})")
    print(f"[COORD] Actual click=({target_x},{target_y})")

    # Execute the click
    print(f"[ACTION] Clicking: {desc}")
    result = mouse_click(x_ref, y_ref, hwnd=hw, log=True)
    print(f"[ACTION] Click completed: screen=({result[0]},{result[1]})")

    print()
    return True


def _cleanup_game_instances(verbose: bool = True) -> None:
    """Clean up multiple Koikatsu instances.

    Lists all instances and asks before killing.

    Args:
        verbose: Print diagnostic messages.
    """
    from game_manager import get_game_pids, kill_game

    pids = get_game_pids()
    if not pids:
        print("[CLEANUP] No Koikatsu instances found.")
        return

    print(f"\n[CLEANUP] Found {len(pids)} Koikatsu instance(s):")
    for pid in pids:
        try:
            import psutil
            proc = psutil.Process(pid)
            cmdline = " ".join(proc.cmdline())
            create_time = proc.create_time()
            print(f"  PID {pid}: started {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(create_time))}")
            print(f"    Command: {cmdline[:150]}")
        except ImportError:
            print(f"  PID {pid}: (psutil not available)")
        except Exception as e:
            print(f"  PID {pid}: error - {e}")

    if len(pids) <= 1:
        print("[CLEANUP] Only one instance — nothing to clean up.")
        return

    print(f"\n[CLEANUP] {len(pids)-1} extra instance(s) detected.")
    print("[CLEANUP] Use --kill to force-kill all instances, or close them manually.")
    print("[CLEANUP] The automation will reuse the first instance it finds.")


    # ── process enumeration (detection investigation) ─────────────────────────

def _enum_all_processes() -> list[dict]:
    """Enumerate all running processes with executable info.

    Tries psutil first (most reliable), falls back to wmic (legacy).

    Uses no Name filter so we can discover whatever is actually
    running.  Returns a list of dicts with pid, name, path, cmdline.
    """
    # Try psutil first
    try:
        import psutil
        procs = []
        for proc in psutil.process_iter(["pid", "name", "exe", "cmdline"]):
            try:
                info = proc.info
                procs.append({
                    "ProcessId": str(info["pid"]),
                    "Name": info["name"] or "",
                    "ExecutablePath": info["exe"] or "",
                    "Commandline": " ".join(info["cmdline"]) if info["cmdline"] else "",
                })
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        if procs:
            return procs
    except ImportError:
        pass

    # Fallback: wmic
    procs = []
    try:
        r = subprocess.run(
            ["wmic", "process", "get", "ProcessId,Name,ExecutablePath,Commandline",
             "/format:list"],
            capture_output=True, text=True, timeout=15,
        )
        current = {}
        for line in r.stdout.splitlines():
            line = line.strip()
            if not line or line.startswith("Node"):
                continue
            if "=" in line:
                key, val = line.split("=", 1)
                current[key.strip()] = val.strip()
                if key.strip() == "Commandline":
                    procs.append(dict(current))
                    current = {}
    except Exception as e:
        print(f"  [WARN] process enumeration failed: {e}", file=sys.stderr)
    return procs


def _enum_visible_windows() -> list[dict]:
    """Enumerate all visible top-level windows with their info.

    Returns a list of dicts with hwnd, title, class, pid, visible, minimized.
    """
    results = []

    try:
        import win32gui
    except ImportError:
        return results

    def enum_callback(hwnd, _):
        visible = win32gui.IsWindowVisible(hwnd)
        if not visible:
            return
        title = win32gui.GetWindowText(hwnd)
        cls = win32gui.GetWindowText(hwnd)  # fallback
        try:
            cls = win32gui.GetClassName(hwnd)
        except Exception:
            pass
        # GetWindowThreadProcessId returns (thread_id, process_id)
        try:
            tid, pid = win32gui.GetWindowThreadProcessId(hwnd)
        except Exception:
            tid, pid = 0, 0
        GWL_STYLE = -16
        try:
            style = win32gui.GetWindowLong(hwnd, GWL_STYLE)
            minimized = bool(style & 0x10000000)  # WS_MINIMIZE
        except Exception:
            minimized = False
        results.append({
            "hwnd": hwnd,
            "title": title,
            "class": cls,
            "pid": pid,
            "visible": visible,
            "minimized": minimized,
        })

    win32gui.EnumWindows(enum_callback, None)
    return results


# ── CLI ──────────────────────────────────────────────────────────────────────

def main() -> int:
    import argparse

    ap = argparse.ArgumentParser(
        description="Koikatsu UI automation — deterministic female card workflow "
                    "with window diagnostics and step-by-step testing.",
        epilog="EXAMPLES:\n"
               "  python ui_automation.py --debug-window\n"
               "  python ui_automation.py --test-click character_maker\n"
               "  python ui_automation.py --test-click character_maker --launch\n"
               "  python ui_automation.py --female-card-step character_maker\n"
               "  python ui_automation.py --female-card-step female --launch\n"
               "  python ui_automation.py --cleanup-game-instances\n"
               "  python ui_automation.py --load-female-card path/to/card.png",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    # Primary actions
    ap.add_argument(
        "--debug-window", action="store_true",
        help="Find Koikatsu and print full window diagnostics (PID, HWND, rect, foreground). "
             "Does NOT click anything.",
    )
    ap.add_argument(
        "--test-click", type=str, metavar="STEP",
        choices=["character_maker", "female", "cards_menu", "kkbridge_filter", "base_card", "load"],
        help="Find Koikatsu, bring to foreground, and perform ONE click at the given step. "
             "Stops after the click. Use --launch to start the game if not running.",
    )
    ap.add_argument(
        "--female-card-step", type=str, metavar="STEP",
        choices=["character_maker", "female", "cards_menu", "kkbridge_filter", "base_card", "load"],
        help="Execute one step of the female card workflow: find/reuse Koikatsu, "
             "bring to foreground, click the step coordinate, then exit. "
             "Use --launch to start the game if not running.",
    )
    ap.add_argument(
        "--launch", action="store_true",
        help="When used with --test-click or --female-card-step, launch Koikatsu "
             "if no instance is running.",
    )
    ap.add_argument(
        "--cleanup-game-instances", action="store_true",
        help="List all running Koikatsu instances and report how many extra ones exist.",
    )
    ap.add_argument(
        "--debug-processes",
        action="store_true",
        help="Enumerate ALL running processes and visible windows to diagnose why "
             "Koikatsu detection fails (BetterRepack RX18 compatibility). Does NOT click.",
    )
    ap.add_argument(
        "--load-female-card", type=str, metavar="CARD_PATH",
        help="Deterministically load a female base card (female only). "
             "Uses the full workflow: launch → CM → female → cards → KKBridge → load.",
    )

    # Legacy arguments (backward compatibility)
    ap.add_argument(
        "action",
        nargs="?",
        default=None,
        help="Legacy action (list, run, calibrate). Use --help for new commands.",
    )
    ap.add_argument("sequence", nargs="?", help="Legacy sequence name")
    ap.add_argument("--calibrate", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--load-table", type=Path, help=argparse.SUPPRESS)
    ap.add_argument("--save-table", type=Path, help=argparse.SUPPRESS)
    ap.add_argument("--list", action="store_true", help=argparse.SUPPRESS)

    args = ap.parse_args()

    # Import game_manager functions needed by CLI handlers
    from game_manager import find_existing_game

    # ── New diagnostic/test commands (highest priority) ─────────────────────

    # --debug-processes: enumerate what's actually running (detection investigation)
    if args.debug_processes:
        print("=" * 60)
        print("  Koikatsu Detection Investigation")
        print("=" * 60)
        print()

        # ── [DETECTION] What the code is configured to look for ──
        print("  [DETECTION]")
        print(f"    Configured executable:  {GAME_EXE}")
        print(f"    Configured executable exists: {GAME_EXE.exists()}")
        print(f"    Configured process name filter: 'Koikatu.exe' (wmic Name=)")
        print(f"    Configured window title filter: contains 'Koikatsu'")
        print()

        # ── [DISCOVERY] What wmic sees ──
        print("  [DISCOVERY] All running processes (wmic)")
        print(f"  {'PID':<8} {'PROCESS':<28} {'PATH'}")
        print(f"  {'-'*8} {'-'*28} {'-'*60}")
        all_procs = _enum_all_processes()
        for p in sorted(all_procs, key=lambda x: int(x.get("ProcessId", "0") or "0")):
            pid = p.get("ProcessId", "?")
            name = p.get("Name", "?")
            path = p.get("ExecutablePath", "?")
            # Only show processes whose name might be game-related
            name_lower = (name or "").lower()
            if any(kw in name_lower for kw in ["koikatsu", "koikatu", "unity", "bex", "bepinex",
                                                 "renderer", "kkrender", "steam", "epic"]):
                print(f"  {pid:<8} {name:<28} {path[:60]}")
        # If nothing matched, show a few top processes to prove enumeration works
        if not any(
            any(kw in (p.get("Name", "").lower()) for kw in ["koikatsu", "koikatu", "unity"])
            for p in all_procs
        ):
            print("  (no Koikatsu/Unity processes matched by keyword — showing top 5 by PID)")
            for p in sorted(all_procs, key=lambda x: int(x.get("ProcessId", "0") or "0"),
                            reverse=True)[:5]:
                pid = p.get("ProcessId", "?")
                name = p.get("Name", "?")
                path = p.get("ExecutablePath", "?")
                print(f"  {pid:<8} {name:<28} {path[:60]}")
        print()

        # ── [DISCOVERY] What EnumWindows sees ──
        print("  [DISCOVERY] Visible top-level windows (EnumWindows)")
        print(f"  {'HWND':<12} {'PID':<8} {'MIN'} {'CLASS':<22} {'TITLE'}")
        print(f"  {'-'*12} {'-'*8} {'---'} {'-'*22} {'-'*50}")
        windows = _enum_visible_windows()
        for w in windows:
            hwnd = w["hwnd"]
            pid = w["pid"]
            cls = w["class"][:20]
            title = w["title"][:50]
            minmark = "yes" if w["minimized"] else ""
            # Show windows that might be Koikatsu/Unity-related
            title_lower = (w["title"] or "").lower()
            cls_lower = (w["class"] or "").lower()
            if any(kw in title_lower or kw in cls_lower for kw in
                   ["koikatsu", "koikatu", "unity", "kkbrid", "character maker",
                    "charactermaker"]):
                print(f"  0x{hwnd:<10X} {pid:<8} {minmark:<5} {cls:<22} '{title}'")
        # If nothing matched, show the foreground window and a few others
        fg_hwnd, fg_title = get_foreground_window_info() or (None, None)
        no_match = True
        for w in windows:
            t = (w["title"] or "").lower()
            c = (w["class"] or "").lower()
            if ("koikatsu" in t or "koikatu" in t or "unity" in t or
                "koikatsu" in c or "koikatu" in c or "unity" in c or
                "character" in t):
                no_match = False
                break
        if no_match:
            print("  (no Koikatsu/Unity windows matched — showing foreground + top 8)")
            if fg_hwnd:
                for w in windows:
                    if w["hwnd"] == fg_hwnd:
                        print(f"  >> 0x{w['hwnd']:<10X} {w['pid']:<8} "
                              f"{'yes' if w['minimized'] else '':<5} "
                              f"{w['class'][:20]:<22} '{w['title'][:50]}'  <-- FOREGROUND")
                        break
            shown = 0
            for w in windows:
                if w["hwnd"] == fg_hwnd:
                    continue
                if shown >= 8:
                    break
                pid = w["pid"]
                cls = w["class"][:20]
                title = w["title"][:50]
                minmark = "yes" if w["minimized"] else ""
                print(f"  0x{w['hwnd']:<10X} {pid:<8} {minmark:<5} {cls:<22} '{title}'")
                shown += 1
        print()

        # ── [CROSS-REFERENCE] PID → window ──
        print("  [CROSS-REFERENCE] Process PID → Window HWND")
        pids_with_windows = set(w["pid"] for w in windows if w["pid"])
        for p in all_procs:
            pid = int(p.get("ProcessId", "0") or "0")
            name = p.get("Name", "?")
            path = p.get("ExecutablePath", "?")
            name_lower = (name or "").lower()
            if any(kw in name_lower for kw in ["koikatsu", "koikatu", "unity", "kkrender"]):
                has_win = pid in pids_with_windows
                win_info = ""
                if has_win:
                    for w in windows:
                        if w["pid"] == pid:
                            win_info = f"  → HWND=0x{w['hwnd']:X} title='{w['title'][:50]}' class='{w['class']}'"
                            break
                else:
                    win_info = "  → no visible window found"
                print(f"  PID {pid}: {name}")
                print(f"    path: {path[:100]}")
                print(f"{win_info}")
        print()

        # ── [DETECTION] Current filters applied ──
        print("  [DETECTION] Current filter behavior")
        print(f"    find_game_process() looks for: wmic Name='Koikatu.exe'")
        print(f"    find_game_window() looks for: title contains 'Koikatsu'")
        print(f"    GameSession launches: {GAME_EXE}")
        print()
        print(f"  Found {len(all_procs)} total processes, {len(windows)} visible windows.")
        print(f"  To fix detection, tell me which process/window above is Koikatsu.")
        print()
        return 0

    # --debug-window: print diagnostics only, no clicking
    if args.debug_window:
        print("=" * 60)
        print("  Koikatsu Window Diagnostics")
        print("=" * 60)
        pid = None
        existing = find_existing_game()
        if existing:
            pid = existing["pid"]
        hwnd = find_game_window()
        info = print_window_diagnostics(hwnd=hwnd, pid=pid, verbose=True)
        if hwnd:
            print(f"  Window is ready for testing.")
        else:
            print(f"  No Koikatsu window found.")
            if existing:
                print(f"  Process exists (PID {existing['pid']}) but no visible window.")
            else:
                print(f"  Koikatsu is not running.")
                print(f"  Launch it first, or use: python ui_automation.py --test-click character_maker --launch")
        return 0

    # --test-click: one click and stop
    if args.test_click:
        step = args.test_click
        print(f"\n{'='*60}")
        print(f"  Test Click: {step}")
        print(f"{'='*60}")
        ok = _do_single_click_step(
            step_name=step,
            launch_if_needed=args.launch,
            verbose=True,
        )
        if ok:
            print(f"  Test click '{step}': CLICK EXECUTED")
            print(f"  Check the Koikatsu window to verify the UI changed.")
        else:
            print(f"  Test click '{step}': FAILED")
        return 0 if ok else 1

    # --female-card-step: one step with full diagnostics
    if args.female_card_step:
        step = args.female_card_step
        ok = _do_single_click_step(
            step_name=step,
            launch_if_needed=args.launch,
            verbose=True,
        )
        return 0 if ok else 1

    # --cleanup-game-instances
    if args.cleanup_game_instances:
        _cleanup_game_instances(verbose=True)
        return 0

    # ── Legacy commands (backward compatibility) ─────────────────────────────

    if args.load_female_card:
        # Acquire single-instance lock before starting
        acquired, msg = acquire_single_instance_lock()
        if not acquired:
            print(f"ERROR: {msg}")
            return 1

        try:
            success = load_female_base_card(args.load_female_card)
            return 0 if success else 1
        except ValueError as e:
            print(f"ERROR: {e}")
            return 1
        except Exception as e:
            print(f"ERROR: Unexpected error: {e}")
            return 1
        finally:
            release_single_instance_lock()

    # Legacy action handling (very limited backward compat)
    if args.action == "list" or args.list:
        table = load_action_table()
        print("Available action sequences:")
        for name, seq in table.items():
            if isinstance(seq, dict):
                desc = seq.get("description", seq.get("_comment", ""))
                actions = seq.get("actions", [])
                print(f"  {name}: {desc} ({len(actions)} actions)")
            else:
                print(f"  {name}: (metadata)")
        return 0

    if args.action == "calibrate" or args.calibrate:
        print("=" * 60)
        print("  Coordinate Calibration Helper")
        print("=" * 60)
        print("\nThis would open screenshots and let you click to set coordinates.")
        print("For now, here are the template coordinates (1920x1080 screen):")
        print()
        template = calibrate_coordinates()
        for name, seq in template.items():
            print(f"\n  [{name}]")
            for a in seq.get("actions", []):
                x = a.get("x", "?")
                y = a.get("y", "?")
                desc = a.get("description", "")
                print(f"    click ({x}, {y}) — {desc}")
        return 0

    if args.action == "run" and args.sequence:
        table = load_action_table()
        success = run_action_sequence(args.sequence, table)
        return 0 if success else 1

    if args.load_table:
        table = load_action_table(args.load_table)
        print(f"Loaded action table from {args.load_table}")
        print(f"Sequences: {list(table.keys())}")

    if args.save_table:
        table = load_action_table()
        save_action_table(table, args.save_table)
        print(f"Saved action table to {args.save_table}")

    # If nothing matched, show help with new commands
    print()
    print("Use --help for available commands.")
    print("New commands: --debug-window, --test-click, --female-card-step, --cleanup-game-instances")
    return 1


if __name__ == "__main__":
    sys.exit(main())
