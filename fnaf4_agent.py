import os
import base64, ctypes, io, threading, time
import keyboard, mss, numpy as np, pyaudiowpatch as pyaudio, requests
from PIL import Image

API_URL = "http://localhost:8080/v1/chat/completions"
MODEL_NAME = "Use Your Own Vision Model"
BREATHING_THRESHOLD = 0.0285
BED_STATIC_THRESHOLD = 0.0060

def enhance_dark_frame(pil_img):
    small = pil_img.resize((640, 360), Image.Resampling.BILINEAR)
    arr = np.asarray(small, dtype=np.float32) / 255.0
    arr = np.power(np.clip(arr, 0.0, 1.0), 0.55)
    return Image.fromarray((arr * 255).astype(np.uint8))

def encode_jpg_b64(pil_img, quality=75):
    buf = io.BytesIO()
    pil_img.save(buf, format="JPEG", quality=quality)
    return base64.b64encode(buf.getvalue()).decode("ascii")

user32 = ctypes.windll.user32
VK_SHIFT, VK_CONTROL = 0x10, 0x11
KEYEVENTF_KEYUP = 0x0002
MOUSEEVENTF_MOVE, MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, MOUSEEVENTF_ABSOLUTE = 0x0001, 0x0002, 0x0004, 0x8000

class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort), ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong), ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]

class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long), ("mouseData", ctypes.c_ulong), ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong), ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]

class INPUT_UNION(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]

class INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("union", INPUT_UNION)]

def send_vk(vk, down=True):
    scan = 0x1D if vk == VK_CONTROL else (0x2A if vk == VK_SHIFT else 0)
    user32.keybd_event(vk, scan, 0 if down else KEYEVENTF_KEYUP, 0)
    time.sleep(0.06)
def move_and_click(x, y, click=True):
    sw, sh = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
    cur = POINT()
    user32.GetCursorPos(ctypes.byref(cur))
    sx, sy = cur.x, cur.y
    for i in range(1, 11):
        ix = int(sx + (x - sx) * (i / 10.0))
        iy = int(sy + (y - sy) * (i / 10.0))
        nx = int(round(ix * 65535.0 / max(1, sw - 1)))
        ny = int(round(iy * 65535.0 / max(1, sh - 1)))
        m_move = INPUT(type=0, union=INPUT_UNION(mi=MOUSEINPUT(dx=nx, dy=ny, dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE)))
        user32.SendInput(1, ctypes.byref(m_move), ctypes.sizeof(m_move))
        time.sleep(0.012)
    if click:
        time.sleep(0.05)
        m_dn = INPUT(type=0, union=INPUT_UNION(mi=MOUSEINPUT(dx=nx, dy=ny, dwFlags=MOUSEEVENTF_LEFTDOWN | MOUSEEVENTF_ABSOLUTE)))
        m_up = INPUT(type=0, union=INPUT_UNION(mi=MOUSEINPUT(dx=nx, dy=ny, dwFlags=MOUSEEVENTF_LEFTUP | MOUSEEVENTF_ABSOLUTE)))
        user32.SendInput(1, ctypes.byref(m_dn), ctypes.sizeof(m_dn))
        time.sleep(0.06)
        user32.SendInput(1, ctypes.byref(m_up), ctypes.sizeof(m_up))

class RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

def get_fnaf4_rect():
    hwnd = user32.FindWindowW(None, "Five Nights at Freddy's 4") or user32.GetForegroundWindow()
    cr = RECT()
    user32.GetClientRect(hwnd, ctypes.byref(cr))
    pt = POINT(0, 0)
    user32.ClientToScreen(hwnd, ctypes.byref(pt))
    return (pt.x, pt.y, max(640, cr.right), max(480, cr.bottom))

latest_rms = 0.0
audio_history = [0.0, 0.0, 0.0]
running = True

def audio_loop():
    global latest_rms, audio_history
    try:
        p = pyaudio.PyAudio()
        loopbacks = list(p.get_loopback_device_info_generator())
        streams = []
        for lb in loopbacks:
            try:
                rate = int(lb["defaultSampleRate"])
                ch = lb["maxInputChannels"]
                st = p.open(format=pyaudio.paInt16, channels=ch, rate=rate, frames_per_buffer=1024, input=True, input_device_index=lb["index"])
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
                    val = (2.0 * float(np.sqrt(np.mean(sub_band ** 2))) + float(np.sqrt(np.mean(mid_band ** 2)))) / max(1.0, np.sqrt(len(arr)))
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

def emergency_stop():
    global running
    running = False
    send_vk(VK_SHIFT, False)
    send_vk(VK_CONTROL, False)
    print("\n[F12 PRESSED] Emergency stop!")

keyboard.add_hotkey("f12", emergency_stop)
threading.Thread(target=audio_loop, daemon=True).start()
print("Switch to FNaF 4 now! Starting in 3 seconds (F12 to stop)...")
time.sleep(3)
def hold_door_until_clear(hold_sec=5.5):
    global latest_rms, audio_history
    send_vk(VK_SHIFT, True)
    time.sleep(hold_sec)
    send_vk(VK_SHIFT, False)
    audio_history[:] = [0.0, 0.0, 0.0]
    latest_rms = 0.0
    time.sleep(0.65)
    if latest_rms >= BREATHING_THRESHOLD:
        print(f"[STILL BREATHING] ({latest_rms:.5f}) -> holding door 3.5s more!")
        send_vk(VK_SHIFT, True)
        time.sleep(3.5)
        send_vk(VK_SHIFT, False)

def sweep_bottom():
    left, top, w, h = get_fnaf4_rect()
    for y_frac in (0.45, 0.72, 0.90, 0.96):
        move_and_click(left + int(w * 0.50), top + int(h * y_frac), click=False)
        time.sleep(0.05)
    time.sleep(0.12)
    move_and_click(left + int(w * 0.50), top + int(h * 0.50), click=False)

SYSTEM_PROMPT = "You are playing Five Nights at Freddy's 4. You are in CENTER. Choose next spot to check: LEFT_DOOR, RIGHT_DOOR, BED, or CLOSET. Reply with ONLY ONE word."
current_node = "CENTER"
flashed_here = False
patrol_cycle = ["LEFT_DOOR", "RIGHT_DOOR", "BED", "LEFT_DOOR", "RIGHT_DOOR", "BED", "CLOSET"]
patrol_idx = 0
night_start_time = time.time()
recent_targets = []

with mss.mss() as sct:
    while running:
        t0 = time.time()
        left, top, w, h = get_fnaf4_rect()
        if current_node != "CENTER" and flashed_here:
            action = "BACK"
        elif current_node in ("LEFT_DOOR", "RIGHT_DOOR"):
            action = "CLOSE_DOOR" if latest_rms >= BREATHING_THRESHOLD else "FLASH"
        elif current_node in ("BED", "CLOSET"):
            action = "FLASH"
        else:
            suggested = patrol_cycle[patrol_idx % len(patrol_cycle)]
            patrol_idx += 1
            if patrol_idx % 3 == 1:
                raw = sct.grab({"left": left, "top": top, "width": w, "height": h})
                b64 = encode_jpg_b64(enhance_dark_frame(Image.frombytes("RGB", raw.size, raw.rgb)), 75)
                payload = {"model": MODEL_NAME, "max_tokens": 8, "reasoning_budget": 0, "chat_template_kwargs": {"enable_thinking": False}, "temperature": 0.2, "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": [{"type": "text", "text": f"Node=CENTER | Audio={latest_rms:.5f} | Suggested={suggested}. Strongly follow Suggested={suggested}. Reply ONLY that word:"}, {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}]}]}
                try:
                    r = requests.post(API_URL, json=payload, timeout=15).json()
                    tok = (r["choices"][0]["message"].get("content") or suggested).strip().upper().split()
                    action = tok[-1] if tok and tok[-1] in ("LEFT_DOOR", "RIGHT_DOOR", "BED", "CLOSET") else suggested
                except Exception:
                    action = suggested
            else:
                action = suggested
            if (action == "CLOSET" and (time.time() - night_start_time) < 75) or action in recent_targets[-2:] or (action == "CLOSET" and "CLOSET" in recent_targets[-5:]):
                action = suggested
            recent_targets.append(action)

        if current_node == "CENTER" and latest_rms > 0.002:
            BREATHING_THRESHOLD = max(0.0085, latest_rms * 1.25)
        print(f"[{int((time.time() - t0) * 1000)}ms] Node={current_node} | Audio={latest_rms:.5f} (Thresh={BREATHING_THRESHOLD:.5f}) -> {action}")

        if action == "LEFT_DOOR":
            move_and_click(left + int(w * 0.08), top + int(h * 0.52), click=True)
            time.sleep(0.45)
            move_and_click(left + int(w * 0.16), top + int(h * 0.50), click=True)
            current_node, flashed_here = "LEFT_DOOR", False
            time.sleep(1.60)
            audio_history[:] = [0.0, 0.0, 0.0]
            latest_rms = 0.0
            time.sleep(2.0)
            print(f"[DOOR LISTEN] Peak doorway RMS={latest_rms:.5f}")
        elif action == "RIGHT_DOOR":
            move_and_click(left + int(w * 0.92), top + int(h * 0.52), click=True)
            time.sleep(0.45)
            move_and_click(left + int(w * 0.84), top + int(h * 0.50), click=True)
            current_node, flashed_here = "RIGHT_DOOR", False
            time.sleep(1.60)
            audio_history[:] = [0.0, 0.0, 0.0]
            latest_rms = 0.0
            time.sleep(2.0)
            print(f"[DOOR LISTEN] Peak doorway RMS={latest_rms:.5f}")
        elif action == "CLOSET":
            for x_frac in (0.42, 0.58, 0.50):
                move_and_click(left + int(w * x_frac), top + int(h * 0.48), click=False)
                time.sleep(0.06)
            move_and_click(left + int(w * 0.50), top + int(h * 0.48), click=True)
            current_node, flashed_here = "CLOSET", False
            time.sleep(1.75)
        elif action == "BED":
            sweep_bottom()
            current_node, flashed_here = "BED", False
            time.sleep(1.60)
            audio_history[:] = [0.0, 0.0, 0.0]
            latest_rms = 0.0
            time.sleep(2.0)
            print(f"[DOOR LISTEN] Peak doorway RMS={latest_rms:.5f}")
        elif action == "BACK":
            sweep_bottom()
            current_node, flashed_here = "CENTER", False
            time.sleep(0.75)
        elif action == "FLASH":
            time.sleep(0.35)
            if current_node in ("LEFT_DOOR", "RIGHT_DOOR"):
                if latest_rms >= BREATHING_THRESHOLD:
                    print(f"[REFLEX] Breathing ({latest_rms:.5f}) -> slamming CLOSE_DOOR!")
                    hold_door_until_clear(6.5 if current_node == "RIGHT_DOOR" else 5.5)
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
                send_vk(VK_CONTROL, True)
                time.sleep(0.55)
                raw_c = sct.grab({"left": left, "top": top, "width": w, "height": h})
                b64_c = encode_jpg_b64(enhance_dark_frame(Image.frombytes("RGB", raw_c.size, raw_c.rgb)), 75)
                send_vk(VK_CONTROL, False)
                closet_msgs = []
                refs_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "refs")
                for stem, desc in [
                    ("CLOSET", "REFERENCE = SAFE (closed/empty white louvered closet doors with NO animatronic inside):"),
                    ("FOXY", "REFERENCE = FOXY (Nightmare Foxy with glowing orange eyes and sharp teeth peeking out of the closet crack):")
                ]:
                    for ext in (".png", ".jpg", ".jpeg"):
                        fpath = os.path.join(refs_dir, stem + ext)
                        if os.path.exists(fpath):
                            b64_ref = encode_jpg_b64(enhance_dark_frame(Image.open(fpath).convert("RGB")).resize((320, 180), Image.Resampling.BILINEAR), 70)
                            closet_msgs.append({"type": "text", "text": desc})
                            closet_msgs.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_ref}"}})
                            break
                closet_msgs.append({"type": "text", "text": "CURRENT ILLUMINATED CLOSET — Compare with SAFE vs FOXY above. Reply FOXY ONLY if Nightmare Foxy is visibly inside the closet; otherwise reply SAFE:"})
                closet_msgs.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_c}"}})
                foxy_payload = {
                    "model": MODEL_NAME, "max_tokens": 8, "reasoning_budget": 0,
                    "chat_template_kwargs": {"enable_thinking": False}, "temperature": 0.1,
                    "messages": [{"role": "user", "content": closet_msgs}]
                }
                try:
                    fr = requests.post(API_URL, json=foxy_payload, timeout=10).json()
                    verdict = (fr["choices"][0]["message"].get("content") or "SAFE").strip().upper()
                except Exception:
                    verdict = "SAFE"
                print(f"[CLOSET VISION] Verdict={verdict}")
                if "FOXY" in verdict:
                    print("[FOXY DETECTED] Holding closet doors shut (Shift) for 4.5s!")
                    send_vk(VK_SHIFT, True); time.sleep(4.5); send_vk(VK_SHIFT, False)
            flashed_here = True
        elif action == "CLOSE_DOOR":
            hold_door_until_clear(6.5 if current_node == "RIGHT_DOOR" else 5.5)
            flashed_here = True
