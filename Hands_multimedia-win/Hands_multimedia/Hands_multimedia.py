import base64
import queue
import threading
import time
import tkinter as tk
from tkinter import ttk
import cv2
import math
import ctypes
import uuid
import asyncio
from collections import deque

from hand_tracking.landmark_detector import LiveLandmarkDetector

# ==================== НАСТРОЙКИ ====================
HOLD_DURATION = 1.1
COOLDOWN = 1.1
DIRECTION_THRESHOLD = 0.08
DYNAMIC_COOLDOWN = 0.8
DIRECTION_STABILITY_FRAMES = 4
REPEAT_INTERVAL = 0.25

# ==================== WINDOWS API ====================
MOUSEEVENTF_WHEEL = 0x0800
KEYEVENTF_KEYUP = 0x0002

VK_MEDIA_PLAY_PAUSE = 0xB3
VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_VOLUME_UP = 0xAF
VK_VOLUME_DOWN = 0xAE

def press_media_key(vk_code):
    ctypes.windll.user32.keybd_event(vk_code, 0, 0, 0)
    ctypes.windll.user32.keybd_event(vk_code, 0, KEYEVENTF_KEYUP, 0)

# ==================== СОСТОЯНИЕ МИКРОФОНА (Core Audio) ====================
class GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16), ("Data3", ctypes.c_uint16), ("Data4", ctypes.c_ubyte * 8)]

def _guid(value):
    parsed = uuid.UUID(value)
    return GUID(parsed.time_low, parsed.time_mid, parsed.time_hi_version, (ctypes.c_ubyte * 8)(*parsed.bytes[8:]))

def _com_call(interface, index, return_type, argument_types, *arguments):
    vtable = ctypes.cast(interface, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    method_type = ctypes.WINFUNCTYPE(return_type, ctypes.c_void_p, *argument_types)
    return method_type(vtable[index])(interface, *arguments)

def _check_hresult(result, operation):
    if result < 0:
        raise OSError("{} завершилась с HRESULT 0x{:08X}".format(operation, result & 0xFFFFFFFF))

def _with_default_microphone(callback):
    if getattr(ctypes, "windll", None) is None:
        return
    ole32 = ctypes.windll.ole32
    ole32.CoInitialize(None)
    enumerator = ctypes.c_void_p()
    device = ctypes.c_void_p()
    endpoint = ctypes.c_void_p()
    try:
        clsid = _guid("BCDE0395-E52F-467C-8E3D-C4579291692E")
        enumerator_iid = _guid("A95664D2-9614-4F35-A746-DE8DB63617E6")
        endpoint_iid = _guid("5CDF2C82-841E-4546-9722-0CF74078229A")
        _check_hresult(ole32.CoCreateInstance(ctypes.byref(clsid), None, 23, ctypes.byref(enumerator_iid), ctypes.byref(enumerator)), "Поиск аудиоустройств")
        _check_hresult(_com_call(enumerator, 4, ctypes.c_long, [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)], 1, 2, ctypes.byref(device)), "Поиск микрофона")
        _check_hresult(_com_call(device, 3, ctypes.c_long, [ctypes.POINTER(GUID), ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(endpoint_iid), 23, None, ctypes.byref(endpoint)), "Подключение к микрофону")
        return callback(endpoint)
    finally:
        for interface in (endpoint, device, enumerator):
            if interface:
                _com_call(interface, 2, ctypes.c_ulong, [])
        ole32.CoUninitialize()

def get_microphone_mute_state():
    """Возвращает True, если микрофон выключен (muted)."""
    def _get_mute(endpoint):
        muted = ctypes.c_int()
        _check_hresult(_com_call(endpoint, 15, ctypes.c_long, [ctypes.POINTER(ctypes.c_int)], ctypes.byref(muted)), "Чтение mute")
        return bool(muted.value)
    try:
        return _with_default_microphone(_get_mute)
    except Exception as e:
        print(f"[Mic Error] {e}")
        return None

def toggle_microphone_mute():
    """Переключает микрофон и возвращает новое состояние (True = muted)."""
    def _toggle(endpoint):
        muted = ctypes.c_int()
        _check_hresult(_com_call(endpoint, 15, ctypes.c_long, [ctypes.POINTER(ctypes.c_int)], ctypes.byref(muted)), "Чтение mute")
        new_mute = not muted.value
        _check_hresult(_com_call(endpoint, 14, ctypes.c_long, [ctypes.c_int, ctypes.c_void_p], int(new_mute), None), "Переключение mute")
        return bool(new_mute)
    try:
        return _with_default_microphone(_toggle)
    except Exception as e:
        print(f"[Mic Error] {e}")
        return None

# ==================== СОСТОЯНИЕ МЕДИА (WinRT) ====================
def get_media_playback_state():
    """Возвращает 'playing', 'paused', 'stopped' или None."""
    try:
        from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as MediaManager
        async def _fetch():
            manager = await MediaManager.request_async()
            session = manager.get_current_session()
            if not session:
                return None
            info = session.get_playback_info()
            # PlaybackStatus: 4 = PLAYING, 5 = PAUSED, другие = STOPPED/CLOSED
            status = info.playback_status
            if status == 4:
                return "playing"
            elif status == 5:
                return "paused"
            else:
                return "stopped"
        return asyncio.run(_fetch())
    except Exception as e:
        print(f"[Media Error] {e}")
        return None

# ==================== ИНИЦИАЛИЗАЦИЯ ====================
detector = None
gesture_states = {}
last_direction = None
last_dynamic_time = 0
direction_history = deque(maxlen=DIRECTION_STABILITY_FRAMES)

def get_or_create_state(gesture_key):
    if gesture_key not in gesture_states:
        gesture_states[gesture_key] = {"start_time": None, "triggered": False, "last_action": 0}
    return gesture_states[gesture_key]

def reset_all_states():
    global last_direction
    for state in gesture_states.values():
        state["start_time"] = None
        state["triggered"] = False
    last_direction = None
    direction_history.clear()

holding_gesture = None         
last_repeat_time = 0           

# ==================== ЛОГИКА ЖЕСТОВ ====================

def handle_play_pause_gesture(raised, frame):
    is_open_palm = len(raised) == 5
    if not is_open_palm:
        key = "open_palm"
        if key in gesture_states:
            gesture_states[key]["start_time"] = None
            gesture_states[key]["triggered"] = False
        return

    key = "open_palm"
    state = get_or_create_state(key)
    now = time.time()

    if state["start_time"] is None:
        state["start_time"] = now
        state["triggered"] = False

    elapsed = now - state["start_time"]
    progress = min(elapsed / HOLD_DURATION, 1.0)
    bar_x, bar_y = 10, 180
    bar_w, bar_h = 200, 20
    cv2.rectangle(frame, (bar_x, bar_y), (bar_x + bar_w, bar_y + bar_h), (50, 50, 50), -1)
    cv2.rectangle(frame, (bar_x, bar_y), (bar_x + int(bar_w * progress), bar_y + bar_h), (0, 255, 0), -1)
    cv2.putText(frame, f"Play/Pause: {elapsed:.1f}s", (bar_x, bar_y - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 1)

    if elapsed >= HOLD_DURATION and not state["triggered"]:
        state["triggered"] = True
        state["last_action"] = now
        press_media_key(VK_MEDIA_PLAY_PAUSE)
        print("[Play/Pause] Toggled")
        return "play_pause"

def handle_mic_mute_gesture(raised, frame):
    if raised != ["thumb"]:
        key = "mic_mute"
        if key in gesture_states:
            gesture_states[key]["start_time"] = None
            gesture_states[key]["triggered"] = False
        return

    key = "mic_mute"
    state = get_or_create_state(key)
    now = time.time()

    if state["start_time"] is None:
        state["start_time"] = now
        state["triggered"] = False

    elapsed = now - state["start_time"]
    progress = min(elapsed / HOLD_DURATION, 1.0)
    bar_x, bar_y = 10, 210
    bar_w, bar_h = 200, 20
    cv2.rectangle(frame, (bar_x, bar_y), (bar_x + bar_w, bar_y + bar_h), (50, 50, 50), -1)
    cv2.rectangle(frame, (bar_x, bar_y), (bar_x + int(bar_w * progress), bar_y + bar_h), (0, 255, 255), -1)
    cv2.putText(frame, f"Mic Mute: {elapsed:.1f}s", (bar_x, bar_y - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 1)

    if elapsed >= HOLD_DURATION and not state["triggered"]:
        state["triggered"] = True
        state["last_action"] = now
        toggle_microphone_mute()
        print("[Mic] Toggled")
        return "mic_mute"

def handle_pointing_gesture(hand, raised, frame):
    global last_direction, last_dynamic_time, holding_gesture, last_repeat_time
    
    # Если это не указательный палец - сбрасываем всё
    if raised != ["index"]:
        last_direction = None
        holding_gesture = None
        direction_history.clear()
        return

    try:
        index_finger = hand.fingers['index']
        p5 = index_finger[0]
        p8 = index_finger[-1]
    except (KeyError, IndexError):
        return

    dx = p8[0] - p5[0]
    dy = p8[1] - p5[1]

    direction = None
    if abs(dx) > abs(dy):
        if abs(dx) > DIRECTION_THRESHOLD:
            direction = "RIGHT" if dx > 0 else "LEFT"
    else:
        if abs(dy) > DIRECTION_THRESHOLD:
            direction = "DOWN" if dy > 0 else "UP"

    # Если направление не определено (палец просто смотрит прямо) - сбрасываем удержание
    if direction is None:
        last_direction = None
        holding_gesture = None
        direction_history.clear()
        return

    h, w = frame.shape[:2]
    cv2.arrowedLine(frame, (int(p5[0] * w), int(p5[1] * h)), (int(p8[0] * w), int(p8[1] * h)), (0, 255, 255), 3, tipLength=0.3)
    
    now = time.time()

    # --- ЛОГИКА ПЕРВОГО СРАБАТЫВАНИЯ ---
    # Если мы еще не начали удерживать жест
    if holding_gesture is None:
        cv2.putText(frame, f"{direction} ({len(direction_history)}/{DIRECTION_STABILITY_FRAMES})", (10, 230), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 255, 255), 2)
        direction_history.append(direction)
        
        if len(direction_history) == DIRECTION_STABILITY_FRAMES:
            if all(d == direction for d in direction_history):
                if (now - last_dynamic_time) >= DYNAMIC_COOLDOWN:
                    last_dynamic_time = now
                    direction_history.clear()
                    
                    # Фиксируем, что жест начал удерживаться
                    holding_gesture = direction
                    last_repeat_time = now
                    
                    # Выполняем действие
                    if direction == "RIGHT":
                        press_media_key(VK_MEDIA_NEXT_TRACK)
                        return "next_track"
                    elif direction == "LEFT":
                        press_media_key(VK_MEDIA_PREV_TRACK)
                        return "prev_track"
                    elif direction == "UP":
                        press_media_key(VK_VOLUME_UP)
                        return "vol_up"
                    elif direction == "DOWN":
                        press_media_key(VK_VOLUME_DOWN)
                        return "vol_down"

    # --- ЛОГИКА ПОВТОРЕНИЯ ПРИ УДЕРЖАНИИ ---
    else:
        # Если мы удерживаем жест, выводим статус
        cv2.putText(frame, f"HOLDING: {direction}", (10, 230), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 255, 0), 2)
        
        # Если направление изменилось, пока мы держали - сбрасываем (чтобы не было конфликтов)
        if direction != holding_gesture:
            holding_gesture = None
            direction_history.clear()
            return
            
        # Если прошло достаточно времени - повторяем действие
        if (now - last_repeat_time) >= REPEAT_INTERVAL:
            last_repeat_time = now
            # Выполняем действие (для громкости это будет несколько шагов +/-, для треков - переключение)
            if direction == "UP":
                press_media_key(VK_VOLUME_UP)
                return "vol_up"
            elif direction == "DOWN":
                press_media_key(VK_VOLUME_DOWN)
                return "vol_down"
            elif direction == "RIGHT":
                press_media_key(VK_MEDIA_NEXT_TRACK)
                return "next_track"
            elif direction == "LEFT":
                press_media_key(VK_MEDIA_PREV_TRACK)
                return "prev_track"

    # Если ничего не сработало в этом кадре
    return None

# ==================== ОВЕРЛЕЙ ====================
class OverlayWindow:
    def __init__(self, root):
        self.root = root
        self.win = tk.Toplevel(root)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.attributes("-transparentcolor", "#010101")
        self.win.configure(bg="#010101")
        win_w, win_h = 280, 100
        screen_w = self.win.winfo_screenwidth()
        screen_h = self.win.winfo_screenheight()
        x = (screen_w - win_w) // 2
        y = screen_h - win_h - 80
        self.win.geometry(f"{win_w}x{win_h}+{x}+{y}")
        self.label = tk.Label(self.win, text="", font=("Segoe UI", 18, "bold"), bg="#010101", fg="#ffffff")
        self.label.pack(expand=True)
        self.hide_timer = None

    def show(self, text, color="#ffffff"):
        self.label.configure(text=text, fg=color)
        self.win.deiconify()
        self.win.lift()
        if self.hide_timer:
            self.root.after_cancel(self.hide_timer)
        self.hide_timer = self.root.after(2000, self.hide)

    def hide(self):
        self.win.withdraw()

# ==================== GUI ====================
class GestureControlApp:
    def __init__(self, root):
        self.root = root
        self.root.title("Tictonic-Control (Multi-Media)")
        self.root.geometry("1100x700")
        self.root.minsize(900, 600)
        self.root.configure(bg="#080808")
        self.stop_event = threading.Event()
        self.camera_running = False
        self.preview_queue = queue.Queue(maxsize=1)
        self.photo = None
        self.overlay = OverlayWindow(self.root)
        self.overlay.hide()
        self._configure_styles()
        self._build_layout()
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.after(30, self._poll_camera)

    def _configure_styles(self):
        style = ttk.Style(self.root)
        style.theme_use("clam")

    # Основной фон — глубокий BSOD-синий
        style.configure("TFrame", background="#00008B")

    # Панели: тот же синий фон, но с белой рамкой
        style.configure("Panel.TFrame", background="#00008B",
                    bordercolor="#FFFFFF", borderwidth=2, relief="solid")

    # Рамка-контейнер вокруг всего окна
        style.configure("Border.TFrame", background="#00008B",
                    bordercolor="#FFFFFF", borderwidth=3, relief="solid")

        style.configure("TLabel", background="#00008B", foreground="#FFFFFF", font=("Segoe UI", 10))
        style.configure("Muted.TLabel", background="#00008B", foreground="#A8A8A8", font=("Segoe UI", 9))
        style.configure("Title.TLabel", background="#00008B", foreground="#FFFF00", font=("Segoe UI Semibold", 22))
        style.configure("Section.TLabel", background="#00008B", foreground="#FFFFFF", font=("Segoe UI Semibold", 12))

        style.configure("TButton", background="#C0C0C0", foreground="#000080",
                    padding=(12, 9), font=("Segoe UI Semibold", 9),
                    borderwidth=1, bordercolor="#FFFFFF")
        style.map("TButton",
              background=[("active", "#D4D0C8"), ("disabled", "#808080")],
              foreground=[("disabled", "#404040")])

    def _build_layout(self):
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(1, weight=1)
        header = ttk.Frame(self.root, padding=(28, 22, 28, 15))
        header.grid(row=0, column=0, sticky="ew")
        ttk.Label(header, text="Tictonic-Control", style="Title.TLabel").pack(anchor="w")
        ttk.Label(header, text="Управление мультимедиа и микрофоном", style="Muted.TLabel").pack(anchor="w", pady=(4, 0))
        body = ttk.Frame(self.root, padding=(28, 0, 28, 24))
        body.grid(row=1, column=0, sticky="nsew")
        body.columnconfigure(0, weight=3)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)
        preview_panel = ttk.Frame(body, style="Panel.TFrame", padding=16)
        preview_panel.grid(row=0, column=0, sticky="nsew", padx=(0, 14))
        preview_panel.columnconfigure(0, weight=1)
        preview_panel.rowconfigure(1, weight=1)
        ttk.Label(preview_panel, text="КАМЕРА", style="Section.TLabel").grid(row=0, column=0, sticky="w", pady=(2, 12))
        self.preview = tk.Label(preview_panel, text="КАМЕРА ВЫКЛЮЧЕНА", bg="#050505", fg="#9b9b9b", font=("Segoe UI Semibold", 16))
        self.preview.grid(row=1, column=0, sticky="nsew")
        camera_controls = ttk.Frame(preview_panel, style="Panel.TFrame")
        camera_controls.grid(row=2, column=0, sticky="ew", pady=(14, 0))
        self.camera_button = ttk.Button(camera_controls, text="Включить камеру", command=self.start_camera)
        self.camera_button.pack(side="left")
        self.camera_status = ttk.Label(camera_controls, text="Камера не запущена", style="Muted.TLabel")
        self.camera_status.pack(side="left", padx=14)
        panel = ttk.Frame(body, style="Panel.TFrame", padding=18)
        panel.grid(row=0, column=1, sticky="nsew")
        panel.columnconfigure(0, weight=1)
        ttk.Label(panel, text="ЛЕГЕНДА ЖЕСТОВ", style="Section.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 15))
        legend_text = (
            "🖐️ РАСКРЫТАЯ ЛАДОНЬ\n"
            "   Удержание 1.1 сек\n"
            "   → Play / Pause\n\n"
            "👍 БОЛЬШОЙ ПАЛЕЦ ВВЕРХ\n"
            "   Удержание 1.1 сек\n"
            "   → Вкл/Выкл микрофон\n\n"
            "☝️ УКАЗАТЕЛЬНЫЙ ПАЛЕЦ\n"
            "   Вправо / Влево\n"
            "   → Следующий / Предыдущий трек\n\n"
            "☝️ УКАЗАТЕЛЬНЫЙ ПАЛЕЦ\n"
            "   Вверх / Вниз\n"
            "   → Громкость + / -"
        )
        ttk.Label(panel, text=legend_text, style="TLabel", justify="left").grid(row=1, column=0, sticky="nw")

    def start_camera(self):
        if self.camera_running:
            return
        self.stop_event.clear()
        self.camera_running = True
        self.camera_button.configure(text="Отключить камеру", command=self.stop_camera)
        self.camera_status.configure(text="Подключение...")
        threading.Thread(target=self._camera_loop, daemon=True).start()

    def stop_camera(self):
        self.stop_event.set()
        self.camera_status.configure(text="Остановка...")

    def _camera_loop(self):
        global detector
        camera = None
        try:
            detector = LiveLandmarkDetector()
            camera = cv2.VideoCapture(0)
            if not camera.isOpened():
                raise RuntimeError("Не удалось открыть камеру.")
            self._update_status("Камера подключена")
            while not self.stop_event.is_set():
                ok, frame = camera.read()
                if not ok:
                    continue
                frame = cv2.flip(frame, 1)
                rgb_frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                detector.process_frame(rgb_frame)
                _, hands = detector.get_latest_data()
                display_frame = frame.copy()
                triggered = None
                if not hands:
                    reset_all_states()
                    cv2.putText(display_frame, "Hand not found", (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 0, 255), 2)
                else:
                    hand = hands[0]
                    try:
                        display_frame = detector.draw_landmarks_from_hands(rgb_frame.copy(), hands)
                        display_frame = cv2.cvtColor(display_frame, cv2.COLOR_RGB2BGR)
                    except Exception:
                        pass
                    try:
                        raised = hand.get_raised_fingers()
                        side = getattr(hand, "side", "?")
                        cv2.putText(display_frame, f"{side} | Fingers: {raised if raised else 'none'}", (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 255, 0), 2)
                        g1 = handle_play_pause_gesture(raised, display_frame)
                        g2 = handle_mic_mute_gesture(raised, display_frame)
                        g3 = handle_pointing_gesture(hand, raised, display_frame)
                        triggered = g1 or g2 or g3
                        if triggered:
                            self.root.after(0, lambda g=triggered: self.show_gesture_overlay(g))
                    except Exception as e:
                        cv2.putText(display_frame, f"API error: {e}", (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 255), 2)
                self._publish_preview(display_frame)
        except Exception as error:
            self._update_status(str(error))
        finally:
            if camera is not None:
                camera.release()
            if detector is not None:
                try:
                    detector.landmarker.close()
                except Exception:
                    pass
            self._update_status("Камера не запущена")

    def show_gesture_overlay(self, gesture_name):
        """Показывает оверлей с АКТУАЛЬНЫМ состоянием системы."""
        if gesture_name == "play_pause":
            # Даём системе долю секунды на применение команды, затем читаем состояние
            time.sleep(0.05)
            state = get_media_playback_state()
            if state == "playing":
                self.overlay.show("▶️ Playing", "#00ff00")
            elif state == "paused":
                self.overlay.show("⏸️ Paused", "#ffff00")
            else:
                self.overlay.show("⏹️ Stopped", "#ff9900")
        elif gesture_name == "mic_mute":
            time.sleep(0.05)
            muted = get_microphone_mute_state()
            if muted is True:
                self.overlay.show("🎤 Mic Muted", "#ff4444")
            elif muted is False:
                self.overlay.show("🎤 Mic Active", "#00ff00")
            else:
                self.overlay.show("🎤 Mic Unknown", "#ff9900")
        elif gesture_name == "next_track":
            self.overlay.show("⏭️ Next Track", "#ffff00")
        elif gesture_name == "prev_track":
            self.overlay.show("⏮️ Prev Track", "#ffff00")
        elif gesture_name == "vol_up":
            self.overlay.show("🔊 Vol +", "#00ff00")
        elif gesture_name == "vol_down":
            self.overlay.show("🔉 Vol -", "#ff9900")

    def _update_status(self, text):
        self.root.after(0, lambda: self.camera_status.configure(text=text))

    def _publish_preview(self, frame):
        ok, encoded = cv2.imencode(".png", frame)
        if not ok:
            return
        item = base64.b64encode(encoded).decode("ascii")
        try:
            self.preview_queue.put_nowait(item)
        except queue.Full:
            try:
                self.preview_queue.get_nowait()
            except queue.Empty:
                pass
            self.preview_queue.put_nowait(item)

    def _poll_camera(self):
        try:
            encoded = self.preview_queue.get_nowait()
        except queue.Empty:
            pass
        else:
            self.photo = tk.PhotoImage(data=encoded)
            self.preview.configure(image=self.photo, text="")
        if not self.camera_running:
            self.camera_button.configure(text="Включить камеру", command=self.start_camera)
        self.root.after(30, self._poll_camera)

    def close(self):
        self.stop_event.set()
        self.root.destroy()

def main():
    root = tk.Tk()
    app = GestureControlApp(root)
    root.mainloop()

if __name__ == "__main__":
    main()