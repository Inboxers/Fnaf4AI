"""Autoplay agent for Five Nights at Freddy's 4.

Patrols the office, listens for breathing animatronics via audio analysis,
flashes rooms, and asks a local vision model for help at the center node.
Press F12 to stop.
"""

import base64
import ctypes
import io
import os
import threading
import time

import keyboard
import mss
import numpy as np
import pyaudiowpatch as pyaudio
import requests
from PIL import Image

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

API_URL = "http://localhost:8080/v1/chat/completions"
MODEL_NAME = "Your Vision Capable Model"

BREATHING_THRESHOLD = 0.0285
BED_STATIC_THRESHOLD = 0.0060

SYSTEM_PROMPT = (
    "You are playing Five Nights at Freddy's 4. You are in CENTER. "
    "Choose next spot to check: LEFT_DOOR, RIGHT_DOOR, BED, or CLOSET. "
    "Reply with ONLY ONE word."
)

PATROL_CYCLE = ["LEFT_DOOR", "RIGHT_DOOR", "BED", "LEFT_DOOR", "RIGHT_DOOR", "BED", "CLOSET"]

# ---------------------------------------------------------------------------
# Image helpers
# ---------------------------------------------------------------------------


def enhance_dark_frame(pil_img):
    """Gamma-correct a dark frame so details are visible to the vision model."""
    small = pil_img.resize((640, 360), Image.Resampling.BILINEAR)
    arr = np.asarray(small, dtype=np.float32) / 255.0
    arr = np.power(np.clip(arr, 0.0, 1.0), 0.55)
    return Image.fromarray((arr * 255).astype(np.uint8))


def encode_jpg_b64(pil_img, quality=75):
    """Encode a PIL image as a base64 JPEG string."""
    buf = io.BytesIO()
    pil_img.save(buf, format="JPEG", quality=quality)
    return base64.b64encode(buf.getvalue()).decode("ascii")


# ---------------------------------------------------------------------------
# Win32 input helpers (keyboard + mouse via SendInput)
# ---------------------------------------------------------------------------

user32 = ctypes.windll.user32

VK_SHIFT = 0x10
VK_CONTROL = 0x11
KEYEVENTF_KEYUP = 0x0002

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_ABSOLUTE = 0x8000


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_ulong),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class INPUT_UNION(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("union", INPUT_UNION)]


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def send_vk(vk, down=True):
    """Press or release a virtual key via keybd_event."""
    scan_codes = {VK_CONTROL: 0x1D, VK_SHIFT: 0x2A}
    scan = scan_codes.get(vk, 0)
    flags = 0 if down else KEYEVENTF_KEYUP
    user32.keybd_event(vk, scan, flags, 0)
    time.sleep(0.06)


def move_and_click(x, y, click=True):
    """Smoothly move the cursor to (x, y) over 10 steps, then optionally click."""
    sw = user32.GetSystemMetrics(0)
    sh = user32.GetSystemMetrics(1)

    cur = POINT()
    user32.GetCursorPos(ctypes.byref(cur))
    sx, sy = cur.x, cur.y

    nx, ny = sx, sy
    for i in range(1, 11):
        ix = int(sx + (x - sx) * (i / 10.0))
        iy = int(sy + (y - sy) * (i / 10.0))
        nx = int(round(ix * 65535.0 / max(1, sw - 1)))
        ny = int(round(iy * 65535.0 / max(1, sh - 1)))
        m_move = INPUT(
            type=0,
            union=INPUT_UNION(
                mi=MOUSEINPUT(dx=nx, dy=ny, dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE)
            ),
        )
        user32.SendInput(1, ctypes.byref(m_move), ctypes.sizeof(m_move))
        time.sleep(0.012)

    if click:
        time.sleep(0.05)
        m_dn = INPUT(
            type=0,
            union=INPUT_UNION(
                mi=MOUSEINPUT(dx=nx, dy=ny, dwFlags=MOUSEEVENTF_LEFTDOWN | MOUSEEVENTF_ABSOLUTE)
            ),
        )
        m_up = INPUT(
            type=0,
            union=INPUT_UNION(
                mi=MOUSEINPUT(dx=nx, dy=ny, dwFlags=MOUSEEVENTF_LEFTUP | MOUSEEVENTF_ABSOLUTE)
            ),
        )
        user32.SendInput(1, ctypes.byref(m_dn), ctypes.sizeof(m_dn))
        time.sleep(0.06)
        user32.SendInput(1, ctypes.byref(m_up), ctypes.sizeof(m_up))


def get_fnaf4_rect():
    """Return (left, top, width, height) of the FNaF 4 window client area."""
    hwnd = user32.FindWindowW(None, "Five Nights at Freddy's 4") or user32.GetForegroundWindow()
    cr = RECT()
    user32.GetClientRect(hwnd, ctypes.byref(cr))
    pt = POINT(0, 0)
    user32.ClientToScreen(hwnd, ctypes.byref(pt))
    return (pt.x, pt.y, max(640, cr.right), max(480, cr.bottom))


# ---------------------------------------------------------------------------
# Audio analysis (loopback capture -> breathing detection)
# ---------------------------------------------------------------------------

latest_rms = 0.0
audio_history = [0.0, 0.0, 0.0]
running = True


def audio_loop():
    """Capture loopback audio and track peak RMS across a short history."""
    global latest_rms, audio_history
    try:
        p = pyaudio.PyAudio()
        streams = []
        for lb in p.get_loopback_device_info_generator():
            try:
                rate = int(lb["defaultSampleRate"])
                ch = lb["maxInputChannels"]
                st = p.open(
                    format=pyaudio.paInt16,
                    channels=ch,
                    rate=rate,
                    frames_per_buffer=1024,
                    input=True,
                    input_device_index=lb["index"],
                )
                streams.append((st, rate, ch))
            except Exception:
                pass

        while running and streams:
            frame_max = 0.0
            for st, rate, ch in streams:
                try:
                    avail = st.get_read_available()
                    if avail <= 0:
                        continue
                    data = st.read(avail, exception_on_overflow=False)
                    arr = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
                    if ch > 1:
                        arr = arr.reshape(-1, ch).mean(axis=1)
                    if len(arr) < 256:
                        continue

                    fft = np.abs(np.fft.rfft(arr))
                    freqs = np.fft.rfftfreq(len(arr), 1.0 / rate)
                    sub_band = fft[(freqs >= 25) & (freqs <= 250)]
                    mid_band = fft[(freqs > 250) & (freqs <= 1000)]
                    val = (
                        2.0 * float(np.sqrt(np.mean(sub_band**2)))
                        + float(np.sqrt(np.mean(mid_band**2)))
                    ) / max(1.0, np.sqrt(len(arr)))
                    if val > frame_max:
                        frame_max = val
                except Exception:
                    pass

            audio_history.pop(0)
            audio_history.append(frame_max)
            latest_rms = max(audio_history)
            time.sleep(0.25)
    except Exception as e:
        print(f"[Audio warning] {e}")


def reset_audio():
    """Clear the audio history and current RMS reading."""
    global latest_rms
    audio_history[:] = [0.0, 0.0, 0.0]
    latest_rms = 0.0


# ---------------------------------------------------------------------------
# Game actions
# ---------------------------------------------------------------------------


def emergency_stop():
    global running
    running = False
    send_vk(VK_SHIFT, False)
    send_vk(VK_CONTROL, False)
    print("\n[F12 PRESSED] Emergency stop!")


def hold_door_until_clear(hold_sec=5.5):
    """Hold Shift (close door), then re-check audio and hold longer if still breathing."""
    global latest_rms
    send_vk(VK_SHIFT, True)
    time.sleep(hold_sec)
    send_vk(VK_SHIFT, False)

    reset_audio()
    time.sleep(0.65)

    if latest_rms >= BREATHING_THRESHOLD:
        print(f"[STILL BREATHING] ({latest_rms:.5f}) -> holding door 3.5s more!")
        send_vk(VK_SHIFT, True)
        time.sleep(3.5)
        send_vk(VK_SHIFT, False)


def sweep_bottom(rect):
    """Move the cursor across the lower half of the screen (bed area)."""
    left, top, w, h = rect
    for y_frac in (0.45, 0.72, 0.90, 0.96):
        move_and_click(left + int(w * 0.50), top + int(h * y_frac), click=False)
        time.sleep(0.05)
    time.sleep(0.12)
    move_and_click(left + int(w * 0.50), top + int(h * 0.50), click=False)


def listen_at_door(rect, side):
    """Click through to a door, then listen for breathing."""
    left, top, w, h = rect
    x_frac = 0.08 if side == "LEFT_DOOR" else 0.92
    x_inner = 0.16 if side == "LEFT_DOOR" else 0.84

    move_and_click(left + int(w * x_frac), top + int(h * 0.52), click=True)
    time.sleep(0.45)
    move_and_click(left + int(w * x_inner), top + int(h * 0.50), click=True)

    time.sleep(1.60)
    reset_audio()
    time.sleep(2.0)
    print(f"[DOOR LISTEN] Peak doorway RMS={latest_rms:.5f}")


def check_closet_with_vision(sct, rect):
    """Flash the closet and ask the vision model whether Foxy is inside."""
    left, top, w, h = rect

    send_vk(VK_CONTROL, True)
    time.sleep(0.55)
    raw = sct.grab({"left": left, "top": top, "width": w, "height": h})
    frame_b64 = encode_jpg_b64(enhance_dark_frame(Image.frombytes("RGB", raw.size, raw.rgb)), 75)
    send_vk(VK_CONTROL, False)

    refs_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "refs")
    closet_msgs = []
    references = [
        ("CLOSET", "REFERENCE = SAFE (closed/empty white louvered closet doors with NO animatronic inside):"),
        ("FOXY", "REFERENCE = FOXY (Nightmare Foxy with glowing orange eyes and sharp teeth peeking out of the closet crack):"),
    ]
    for stem, desc in references:
        for ext in (".png", ".jpg", ".jpeg"):
            fpath = os.path.join(refs_dir, stem + ext)
            if os.path.exists(fpath):
                ref_b64 = encode_jpg_b64(
                    enhance_dark_frame(Image.open(fpath).convert("RGB")).resize(
                        (320, 180), Image.Resampling.BILINEAR
                    ),
                    70,
                )
                closet_msgs.append({"type": "text", "text": desc})
                closet_msgs.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{ref_b64}"}})
                break

    closet_msgs.append({"type": "text", "text": "CURRENT ILLUMINATED CLOSET — Compare with SAFE vs FOXY above. Reply FOXY ONLY if Nightmare Foxy is visibly inside the closet; otherwise reply SAFE:"})
    closet_msgs.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{frame_b64}"}})

    payload = {
        "model": MODEL_NAME,
        "max_tokens": 8,
        "reasoning_budget": 0,
        "chat_template_kwargs": {"enable_thinking": False},
        "temperature": 0.1,
        "messages": [{"role": "user", "content": closet_msgs}],
    }
    try:
        r = requests.post(API_URL, json=payload, timeout=10).json()
        verdict = (r["choices"][0]["message"].get("content") or "SAFE").strip().upper()
    except Exception:
        verdict = "SAFE"

    print(f"[CLOSET VISION] Verdict={verdict}")
    if "FOXY" in verdict:
        print("[FOXY DETECTED] Holding closet doors shut (Shift) for 4.5s!")
        send_vk(VK_SHIFT, True)
        time.sleep(4.5)
        send_vk(VK_SHIFT, False)


def ask_vision_model(sct, rect, suggested, audio_level):
    """Ask the vision model where to check next from the center office view."""
    left, top, w, h = rect
    raw = sct.grab({"left": left, "top": top, "width": w, "height": h})
    frame_b64 = encode_jpg_b64(enhance_dark_frame(Image.frombytes("RGB", raw.size, raw.rgb)), 75)

    payload = {
        "model": MODEL_NAME,
        "max_tokens": 8,
        "reasoning_budget": 0,
        "chat_template_kwargs": {"enable_thinking": False},
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": f"Node=CENTER | Audio={audio_level:.5f} | Suggested={suggested}. Strongly follow Suggested={suggested}. Reply ONLY that word:",
                    },
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{frame_b64}"}},
                ],
            },
        ],
    }
    try:
        r = requests.post(API_URL, json=payload, timeout=15).json()
        tokens = (r["choices"][0]["message"].get("content") or suggested).strip().upper().split()
        last = tokens[-1] if tokens else ""
        return last if last in ("LEFT_DOOR", "RIGHT_DOOR", "BED", "CLOSET") else suggested
    except Exception:
        return suggested


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------


def main():
    global BREATHING_THRESHOLD

    current_node = "CENTER"
    flashed_here = False
    patrol_idx = 0
    night_start_time = time.time()
    recent_targets = []

    keyboard.add_hotkey("f12", emergency_stop)
    threading.Thread(target=audio_loop, daemon=True).start()
    print("Switch to FNaF 4 now! Starting in 3 seconds (F12 to stop)...")
    time.sleep(3)

    with mss.mss() as sct:
        while running:
            t0 = time.time()
            rect = get_fnaf4_rect()
            left, top, w, h = rect

            # --- Decide action ---
            if current_node != "CENTER" and flashed_here:
                action = "BACK"
            elif current_node in ("LEFT_DOOR", "RIGHT_DOOR"):
                action = "CLOSE_DOOR" if latest_rms >= BREATHING_THRESHOLD else "FLASH"
            elif current_node in ("BED", "CLOSET"):
                action = "FLASH"
            else:
                suggested = PATROL_CYCLE[patrol_idx % len(PATROL_CYCLE)]
                patrol_idx += 1

                if patrol_idx % 3 == 1:
                    action = ask_vision_model(sct, rect, suggested, latest_rms)
                else:
                    action = suggested

                # Guard against repeating the same target too often
                too_soon_for_closet = action == "CLOSET" and (time.time() - night_start_time) < 75
                repeated = action in recent_targets[-2:]
                closet_recently = action == "CLOSET" and "CLOSET" in recent_targets[-5:]
                if too_soon_for_closet or repeated or closet_recently:
                    action = suggested

                recent_targets.append(action)

            # --- Adapt breathing threshold ---
            if current_node == "CENTER" and latest_rms > 0.002:
                BREATHING_THRESHOLD = max(0.0085, latest_rms * 1.25)

            elapsed_ms = int((time.time() - t0) * 1000)
            print(f"[{elapsed_ms}ms] Node={current_node} | Audio={latest_rms:.5f} (Thresh={BREATHING_THRESHOLD:.5f}) -> {action}")

            # --- Execute action ---
            if action == "LEFT_DOOR":
                listen_at_door(rect, "LEFT_DOOR")
                current_node, flashed_here = "LEFT_DOOR", False

            elif action == "RIGHT_DOOR":
                listen_at_door(rect, "RIGHT_DOOR")
                current_node, flashed_here = "RIGHT_DOOR", False

            elif action == "CLOSET":
                for x_frac in (0.42, 0.58, 0.50):
                    move_and_click(left + int(w * x_frac), top + int(h * 0.48), click=False)
                    time.sleep(0.06)
                move_and_click(left + int(w * 0.50), top + int(h * 0.48), click=True)
                current_node, flashed_here = "CLOSET", False
                time.sleep(1.75)

            elif action == "BED":
                sweep_bottom(rect)
                current_node, flashed_here = "BED", False
                time.sleep(1.60)
                reset_audio()
                time.sleep(2.0)
                print(f"[DOOR LISTEN] Peak doorway RMS={latest_rms:.5f}")

            elif action == "BACK":
                sweep_bottom(rect)
                current_node, flashed_here = "CENTER", False
                time.sleep(0.75)

            elif action == "FLASH":
                time.sleep(0.35)
                if current_node in ("LEFT_DOOR", "RIGHT_DOOR"):
                    if latest_rms >= BREATHING_THRESHOLD:
                        print(f"[REFLEX] Breathing ({latest_rms:.5f}) -> slamming CLOSE_DOOR!")
                        hold_sec = 6.5 if current_node == "RIGHT_DOOR" else 5.5
                        hold_door_until_clear(hold_sec)
                    else:
                        print(f"[DOOR FLASH] Shining flashlight down {current_node} hallway!")
                        send_vk(VK_CONTROL, True)
                        time.sleep(1.25)
                        send_vk(VK_CONTROL, False)
                elif current_node == "BED":
                    hold = 4.2 if latest_rms >= BED_STATIC_THRESHOLD else 2.8
                    print(f"[BED FLASH] Audio={latest_rms:.5f} -> holding flashlight {hold}s!")
                    send_vk(VK_CONTROL, True)
                    time.sleep(hold)
                    send_vk(VK_CONTROL, False)
                elif current_node == "CLOSET":
                    check_closet_with_vision(sct, rect)
                flashed_here = True

            elif action == "CLOSE_DOOR":
                hold_sec = 6.5 if current_node == "RIGHT_DOOR" else 5.5
                hold_door_until_clear(hold_sec)
                flashed_here = True


if __name__ == "__main__":
    main()
