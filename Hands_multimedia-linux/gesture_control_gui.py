#!/home/astraadm/python310/bin/python3.10
# -*- coding: utf-8 -*-
"""Tictonic-Control (Linux GUI): управление медиа и микрофоном жестами."""
import base64
import os
import queue
import subprocess
import threading
import time
from collections import deque
import tkinter as tk
from tkinter import ttk
import cv2
from hand_tracking.landmark_detector import LiveLandmarkDetector
# ==================== НАСТРОЙКИ ====================
HOLD_DURATION = 1.0
DIRECTION_THRESHOLD = 0.095
DYNAMIC_COOLDOWN = 0.85
DIRECTION_STABILITY_FRAMES = 3
CAMERA_INDEX = 0
OVERLAY_TIMEOUT_MS = 2000
_PACTL_ENV = dict(os.environ, LC_ALL="C")
# ==================== СИСТЕМНЫЕ КОМАНДЫ (Linux) ====================
def run_cmd(args):
    try:
        result = subprocess.run(args, capture_output=True, text=True,
                                timeout=3, env=_PACTL_ENV)
        if result.returncode != 0:
            err = (result.stderr or result.stdout or "").strip()
            if err:
                print(f"[Cmd] {args[0]}: {err}")
        return result.returncode == 0
    except Exception as e:
        print(f"[Cmd Error] {e}")
        return False
def change_volume(step):
    """step: '+5%' или '-5%'."""
    return run_cmd(["pactl", "set-sink-volume", "@DEFAULT_SINK@", step])
def get_microphone_mute_state():
    try:
        result = subprocess.run(
            ["pactl", "get-source-mute", "@DEFAULT_SOURCE@"],
            capture_output=True, text=True, timeout=3, env=_PACTL_ENV)
        return "Mute: yes" in result.stdout
    except Exception as e:
        print(f"[Mic Error] {e}")
        return None
def toggle_microphone_mute():
    print("[Mic] переключаю микрофон")
    ok = run_cmd(["pactl", "set-source-mute", "@DEFAULT_SOURCE@", "toggle"])
    state = get_microphone_mute_state()
    print(f"[Mic] команда отправлена: {ok}, новый статус: {state}")
    return state
# ==================== МЕДИА: MPRIS + XDOTOOL ====================
_MEDIA_KEYS = {"play-pause": "XF86AudioPlay", "next": "XF86AudioNext", "previous": "XF86AudioPrev"}
_MPRIS_METHODS = {"play-pause": "PlayPause", "next": "Next", "previous": "Previous"}
# Известные имена плееров в MPRIS: напрямую, без ListNames
_KNOWN_MPRIS_PLAYERS = [
    "org.mpris.MediaPlayer2.vlc",
    "org.mpris.MediaPlayer2.rhythmbox",
    "org.mpris.MediaPlayer2.mpv",
    "org.mpris.MediaPlayer2.clementine",
    "org.mpris.MediaPlayer2.strawberry",
    "org.mpris.MediaPlayer2.audacious",
    "org.mpris.MediaPlayer2.smplayer",
]
# ==================== D-BUS (MPRIS) ====================
try:
    from jeepney import DBusAddress, new_method_call
    from jeepney.io.blocking import open_dbus_connection
    _HAVE_JEEPNEY = True
except ImportError:
    _HAVE_JEEPNEY = False
_dbus_conn = None
def _get_dbus_conn():
    global _dbus_conn
    if _dbus_conn is None:
        _dbus_conn = open_dbus_connection(bus="SESSION")
    return _dbus_conn
def _close_dbus_conn():
    global _dbus_conn
    if _dbus_conn is not None:
        try:
            _dbus_conn.close()
        except Exception:
            pass
        _dbus_conn = None
def _dbus_call(conn, msg):
    """Отправляет method call и получает ответ."""
    if hasattr(conn, "send_message_get_reply"):
        return conn.send_message_get_reply(msg)
    if hasattr(conn, "send_message_with_reply"):
        res = conn.send_message_with_reply(msg)
        if res is not None and hasattr(res, "get_reply"):
            return res.get_reply()
    # Старый API
    serial = conn.send_message(msg)
    while True:
        reply = conn.receive()
        if getattr(reply.header, "reply_serial", None) == serial:
            if getattr(reply.header, "message_type", 4) == 4:
                raise RuntimeError("D-Bus вернул ошибку на запрос")
            return reply
def press_media_key(action):
    """Команда плееру: вызов MPRIS, при сбое — xdotool."""
    if _HAVE_JEEPNEY:
        try:
            conn = _get_dbus_conn()
            for name in _KNOWN_MPRIS_PLAYERS:
                try:
                    addr = DBusAddress(object_path="/org/mpris/MediaPlayer2",
                                       bus_name=name,
                                       interface="org.mpris.MediaPlayer2.Player")
                    _dbus_call(conn, new_method_call(addr, _MPRIS_METHODS[action]))
                    print(f"[Media] MPRIS: {_MPRIS_METHODS[action]} -> {name}")
                    return True
                except Exception:
                    continue
            print("[Media] MPRIS: ни один известный плеер не ответил")
        except Exception as e:
            print(f"[Media Error] {e}")
    key = _MEDIA_KEYS[action]
    print(f"[Media] xdotool: {key}")
    return run_cmd(["xdotool", "key", key])
def get_media_playback_state():
    if not _HAVE_JEEPNEY:
        return None
    for name in _KNOWN_MPRIS_PLAYERS:
        try:
            conn = _get_dbus_conn()
            addr = DBusAddress(object_path="/org/mpris/MediaPlayer2",
                               bus_name=name,
                               interface="org.freedesktop.DBus.Properties")
            call = new_method_call(addr, "Get", signature="ss",
                                   body=("org.mpris.MediaPlayer2.Player", "PlaybackStatus"))
            reply = _dbus_call(conn, call)
            body = getattr(reply, "body", ()) or ()
            status = None
            if len(body) >= 1 and isinstance(body[0], (list, tuple)) and body[0]:
                status = body[0][0]
            elif body:
                status = body[0]
            if status in ("Playing", "Paused", "Stopped"):
                return status
        except Exception:
            continue
    return None
# ==================== СОСТОЯНИЕ ЖЕСТОВ ====================
gesture_states = {}
last_direction = None
last_dynamic_time = 0
direction_history = deque(maxlen=DIRECTION_STABILITY_FRAMES)
def get_or_create_state(key):
    if key not in gesture_states:
        gesture_states[key] = {"start_time": None, "triggered": False, "last_action": 0}
    return gesture_states[key]
def reset_all_states():
    global last_direction
    for state in gesture_states.values():
        state["start_time"] = None
        state["triggered"] = False
    last_direction = None
    direction_history.clear()
# ==================== ЛОГИКА ЖЕСТОВ ====================
def handle_play_pause_gesture(raised, frame):
    key = "open_palm"
    if len(raised) != 5:
        if key in gesture_states:
            gesture_states[key]["start_time"] = None
            gesture_states[key]["triggered"] = False
        return None
    state = get_or_create_state(key)
    now = time.time()
    if state["start_time"] is None:
        state["start_time"] = now
        state["triggered"] = False
    elapsed = now - state["start_time"]
    progress = min(elapsed / HOLD_DURATION, 1.0)
    bar_x, bar_y, bar_w, bar_h = 10, 180, 200, 20
    cv2.rectangle(frame, (bar_x, bar_y), (bar_x + bar_w, bar_y + bar_h), (50, 50, 50), -1)
    cv2.rectangle(frame, (bar_x, bar_y), (bar_x + int(bar_w * progress), bar_y + bar_h), (0, 255, 0), -1)
    cv2.putText(frame, f"Play/Pause: {elapsed:.1f}s", (bar_x, bar_y - 8),
                cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 1)
    if elapsed >= HOLD_DURATION and not state["triggered"]:
        state["triggered"] = True
        state["last_action"] = now
        press_media_key("play-pause")
        return "play_pause"
    return None
def handle_mic_mute_gesture(raised, frame):
    key = "mic_mute"
    if raised != ["thumb"]:
        if key in gesture_states:
            gesture_states[key]["start_time"] = None
            gesture_states[key]["triggered"] = False
        return None
    state = get_or_create_state(key)
    now = time.time()
    if state["start_time"] is None:
        state["start_time"] = now
        state["triggered"] = False
    elapsed = now - state["start_time"]
    progress = min(elapsed / HOLD_DURATION, 1.0)
    bar_x, bar_y, bar_w, bar_h = 10, 210, 200, 20
    cv2.rectangle(frame, (bar_x, bar_y), (bar_x + bar_w, bar_y + bar_h), (50, 50, 50), -1)
    cv2.rectangle(frame, (bar_x, bar_y), (bar_x + int(bar_w * progress), bar_y + bar_h), (0, 255, 255), -1)
    cv2.putText(frame, f"Mic Mute: {elapsed:.1f}s", (bar_x, bar_y - 8),
                cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 1)
    if elapsed >= HOLD_DURATION and not state["triggered"]:
        state["triggered"] = True
        state["last_action"] = now
        toggle_microphone_mute()
        return "mic_mute"
    return None
def handle_pointing_gesture(hand, raised, frame):
    global last_direction, last_dynamic_time
    if raised != ["index"]:
        last_direction = None
        direction_history.clear()
        return None
    try:
        index_finger = hand.fingers['index']
        p5 = index_finger[0]
        p8 = index_finger[-1]
    except (KeyError, IndexError):
        return None
    dx = p8[0] - p5[0]
    dy = p8[1] - p5[1]
    direction = None
    if abs(dx) > abs(dy):
        if abs(dx) > DIRECTION_THRESHOLD:
            direction = "RIGHT" if dx > 0 else "LEFT"
    else:
        if abs(dy) > DIRECTION_THRESHOLD:
            direction = "DOWN" if dy > 0 else "UP"
    if direction is None:
        last_direction = None
        direction_history.clear()
        return None
    h, w = frame.shape[:2]
    cv2.arrowedLine(frame, (int(p5[0] * w), int(p5[1] * h)),
                    (int(p8[0] * w), int(p8[1] * h)), (0, 255, 255), 3, tipLength=0.3)
    cv2.putText(frame, f"{direction} ({len(direction_history)}/{DIRECTION_STABILITY_FRAMES})",
                (10, 230), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 255, 255), 2)
    direction_history.append(direction)
    if len(direction_history) == DIRECTION_STABILITY_FRAMES:
        if all(d == direction for d in direction_history):
            now = time.time()
            if (now - last_dynamic_time) >= DYNAMIC_COOLDOWN and direction != last_direction:
                last_direction = direction
                last_dynamic_time = now
                direction_history.clear()
                if direction == "RIGHT":
                    press_media_key("next")
                    return "next_track"
                elif direction == "LEFT":
                    press_media_key("previous")
                    return "prev_track"
                elif direction == "UP":
                    change_volume("+5%")
                    return "vol_up"
                elif direction == "DOWN":
                    change_volume("-5%")
                    return "vol_down"
    return None
# ==================== ОВЕРЛЕЙ ====================
class OverlayWindow:
    """Плашка поверх всех окон. Прозрачность задаётся через -alpha (X11)."""
    def __init__(self, root):
        self.root = root
        self.win = tk.Toplevel(root)
        self.win.overrideredirect(True)
        for attr, value in (("-topmost", True), ("-alpha", 0.92)):
            try:
                self.win.attributes(attr, value)
            except tk.TclError:
                pass
        self.win.configure(bg="#101010")
        win_w, win_h = 300, 80
        x = max((self.win.winfo_screenwidth() - win_w) // 2, 0)
        y = max(self.win.winfo_screenheight() - win_h - 80, 0)
        self.win.geometry(f"{win_w}x{win_h}+{x}+{y}")
        self.label = tk.Label(self.win, text="", font=("DejaVu Sans", 16, "bold"),
                              bg="#101010", fg="#ffffff")
        self.label.pack(expand=True)
        self.hide_timer = None
        self.win.withdraw()
    def show(self, text, color="#ffffff"):
        self.label.configure(text=text, fg=color)
        self.win.deiconify()
        self.win.lift()
        if self.hide_timer:
            self.root.after_cancel(self.hide_timer)
        self.hide_timer = self.root.after(OVERLAY_TIMEOUT_MS, self.hide)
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
        self.camera_thread = None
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
        style.configure("TFrame", background="#00008B")
        style.configure("Panel.TFrame", background="#00008B",
                        bordercolor="#FFFFFF", borderwidth=2, relief="solid")
        style.configure("Border.TFrame", background="#00008B",
                        bordercolor="#FFFFFF", borderwidth=3, relief="solid")
        style.configure("TLabel", background="#00008B", foreground="#FFFFFF",
                        font=("DejaVu Sans", 10))
        style.configure("Muted.TLabel", background="#00008B", foreground="#A8A8A8",
                        font=("DejaVu Sans", 9))
        style.configure("Title.TLabel", background="#00008B", foreground="#FFFFFF",
                        font=("DejaVu Sans", 22, "bold"))
        style.configure("Section.TLabel", background="#00008B", foreground="#FFFFFF",
                        font=("DejaVu Sans", 12, "bold"))
        style.configure("TButton", background="#C0C0C0", foreground="#00008B",
                        padding=(12, 9), font=("DejaVu Sans", 9, "bold"),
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
        ttk.Label(header, text="Управление мультимедиа и микрофоном (Linux)",
                  style="Muted.TLabel").pack(anchor="w", pady=(4, 0))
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
        self.preview = tk.Label(preview_panel, text="КАМЕРА ВЫКЛЮЧЕНА", bg="#050505",
                                fg="#9b9b9b", font=("DejaVu Sans", 16, "bold"))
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
            "ЛАДОНЬ РАСКРЫТА\n"
            "   Удержание 1.1 сек -> Play / Pause\n\n"
            "БОЛЬШОЙ ПАЛЕЦ ВВЕРХ\n"
            "   Удержание 1.1 сек -> Микрофон вкл/выкл\n\n"
            "УКАЗАТЕЛЬНЫЙ ПАЛЕЦ влево/вправо\n"
            "   -> Предыдущий / Следующий трек\n\n"
            "УКАЗАТЕЛЬНЫЙ ПАЛЕЦ вверх/вниз\n"
            "   -> Громкость + / -"
        )
        ttk.Label(panel, text=legend_text, style="TLabel", justify="left").grid(row=1, column=0, sticky="nw")
    def start_camera(self):
        if self.camera_running:
            return
        self.stop_event.clear()
        self.camera_running = True
        self.camera_button.configure(text="Отключить камеру", command=self.stop_camera)
        self.camera_status.configure(text="Подключение...")
        self.camera_thread = threading.Thread(target=self._camera_loop, daemon=True)
        self.camera_thread.start()
    def stop_camera(self):
        self.stop_event.set()
        self.camera_status.configure(text="Остановка...")
    def _camera_loop(self):
        camera = None
        try:
            detector = LiveLandmarkDetector()
            camera = cv2.VideoCapture(CAMERA_INDEX)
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
                    cv2.putText(display_frame, "Hand not found", (10, 30),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 0, 255), 2)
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
                        cv2.putText(display_frame, f"{side} | Fingers: {raised if raised else 'none'}",
                                    (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 255, 0), 2)
                        g1 = handle_play_pause_gesture(raised, display_frame)
                        g2 = handle_mic_mute_gesture(raised, display_frame)
                        g3 = handle_pointing_gesture(hand, raised, display_frame)
                        triggered = g1 or g2 or g3
                    except Exception as e:
                        cv2.putText(display_frame, f"API error: {e}", (10, 30),
                                    cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 255), 2)
                if self.stop_event.is_set():
                    break
                self._publish_preview(display_frame)
                if triggered:
                    self._show_overlay_safe(triggered)
        except Exception as error:
            self._update_status(str(error))
        finally:
            if camera is not None:
                camera.release()
            self._update_status("Камера не запущена")
    def _show_overlay_safe(self, gesture_name):
        try:
            if self.root.winfo_exists():
                self.root.after(0, lambda g=gesture_name: self.show_gesture_overlay(g))
        except tk.TclError:
            pass
    def show_gesture_overlay(self, gesture_name):
        try:
            if not self.root.winfo_exists():
                return
        except tk.TclError:
            return
        if gesture_name == "play_pause":
            state = get_media_playback_state()
            if state == "Playing":
                self.overlay.show("> Playing", "#00ff00")
            elif state == "Paused":
                self.overlay.show("|| Paused", "#ffff00")
            else:
                self.overlay.show("Play / Pause", "#ffffff")
        elif gesture_name == "mic_mute":
            muted = get_microphone_mute_state()
            if muted is True:
                self.overlay.show("Mic: MUTED", "#ff4444")
            elif muted is False:
                self.overlay.show("Mic: ACTIVE", "#00ff00")
            else:
                self.overlay.show("Mic: unknown", "#ff9900")
        elif gesture_name == "next_track":
            self.overlay.show("Next Track", "#ffff00")
        elif gesture_name == "prev_track":
            self.overlay.show("Prev Track", "#ffff00")
        elif gesture_name == "vol_up":
            self.overlay.show("Vol +", "#00ff00")
        elif gesture_name == "vol_down":
            self.overlay.show("Vol -", "#ff9900")
    def _update_status(self, text):
        try:
            if self.root.winfo_exists():
                self.root.after(0, lambda: self.camera_status.configure(text=text))
        except tk.TclError:
            pass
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
        if not self.root.winfo_exists():
            return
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
        if self.camera_thread is not None and self.camera_thread.is_alive():
            self.camera_thread.join(timeout=3)
        _close_dbus_conn()
        self.root.destroy()
def main():
    root = tk.Tk()
    app = GestureControlApp(root)
    root.mainloop()
if __name__ == "__main__":
    main()
