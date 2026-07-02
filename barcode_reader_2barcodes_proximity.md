# Barcode Reader — 2 Barcodes + Proximity (3-button)

Proximity-enabled verifier that accepts **either of two** registered reference barcodes, with a 3-button UX. Useful when a line runs two valid products/labels.

- **Title shown to user:** `BARCODE READER`
- **Source file on the Pi:** `~/Desktop/copies/barcode_reader_2barcodes_proximity.py`
- **Camera:** `192.168.0.180:9100` (TCP, auto-trigger mode)
- **Read rate:** `SCAN_INTERVAL = 0.1` → 10 reads/sec (100 ms)
- **Buzzer:** GPIO6
- **Proximity sensor:** **GPIO15** (physical pin 10), active-low (LOW = object detected), internal pull-up

## What it does — 3 buttons
| Button 1 | Button 2 | Button 3 |
|----------|----------|----------|
| **Reference 1** | **Reference 2** | **Start / Stop** |

- Clicking **Reference 1** or **Reference 2** scans and stores/overrides **only that one** slot (the other is untouched).
- Once set, each reference button **displays its stored barcode value**.
- **Start** enables once at least one reference is set.

| Proximity | Camera read | Action |
|-----------|-------------|--------|
| Object detected | No barcode / NO READ | 🚨 **ALARM** — product passed unverified |
| No object | No barcode / NO READ | Do nothing (silent idle) |
| any | Matches **either** Ref 1 or Ref 2 | ✓ OK |
| any | Matches **neither** | 🚨 ALARM |

**Fail-safe:** same proximity fail-safe as the single-reference version.

## State machine
`IDLE` → `REGISTERED` (≥1 reference set) → `SCANNING`.

## Extra behaviour
- Register buttons are disabled while matching; press Stop first to change a reference.
- Auto-reconnect to the camera; all events logged to `scan_results.txt`.

## Run
```bash
cd ~/Desktop/copies
DISPLAY=:0 python3 barcode_reader_2barcodes_proximity.py
```

## Full source
```python
#!/usr/bin/env python3
"""
Hamza2 GUI Scanner - TWO-BARCODE variant, 3 buttons (with proximity sensor)
- Button 1: Reference 1  - register / override ONLY reference slot 1
- Button 2: Reference 2  - register / override ONLY reference slot 2
- Button 3: Start/Stop matching
- Camera: 192.168.0.180:9100

TWO-BARCODE MATCHING (3-button UX):
- Reference 1 and Reference 2 are registered independently by their own
  buttons. Clicking a reference button scans a barcode and stores it in
  THAT slot only (registering it if empty, overriding it if already set).
- Once registered, each reference button shows its stored barcode value.
- Press Start once at least one reference is set (both is typical).
- During matching, a scanned code that matches EITHER registered reference
  is accepted (OK / proceed). If it matches NEITHER, the alarm action fires
  (same behaviour as a wrong barcode in the single-reference version).

STATE MACHINE:
1. IDLE: No reference registered yet
   - Only Register button works
   - Start/Stop → ERROR: Must register first
   
2. REGISTERED: Reference set, not scanning
   - Register → Overwrite warning, re-register
   - Start/Stop → Start matching
   
3. SCANNING: Actively matching barcodes
   - Register → ERROR: Must stop before re-register
   - Start/Stop → Stop matching

All button presses and scan results logged to console and file

AUTO-RECONNECT:
- Camera connection is monitored continuously in the background
- If camera is offline at startup or disconnects, the system waits and retries
- Buttons are disabled until camera is connected
- Status bar shows connection state in real time

NO READ HANDLING:
- Camera operates in auto-trigger mode and may send "NO READ" messages
- "NO READ" is NOT treated as a barcode - no buzzer, no mismatch error
- It is logged as a warning only

PROXIMITY SENSOR LOGIC (GPIO15 / physical pin 10, active-low: LOW = object detected):
- If the proximity sensor detects an object AND the camera does NOT read a
  barcode (NO READ / no data)  -> ALARM (a product passed unverified)
- If the proximity sensor detects NOTHING AND the camera does NOT read
  -> DO NOTHING (silent; normal idle, nothing is in front of the camera)
- Wrong / mismatched barcode reads keep the existing behaviour -> ALARM
- Correct barcode read -> OK (no alarm)
"""

import socket
import time
import threading
import tkinter as tk
from tkinter import scrolledtext, messagebox
from datetime import datetime
from enum import Enum
import gpiod

# Configuration
CAMERA_IP = "192.168.0.180"
CAMERA_PORT = 9100
SCAN_INTERVAL = 0.1     # seconds between reads (0.1 = 10 reads/sec / 100 ms)
OUTPUT_FILE = "scan_results.txt"
BUZZER_PIN = 6          # GPIO pin for buzzer
PROXIMITY_PIN = 15      # GPIO pin for proximity sensor (physical pin 10, active-low: LOW = detected)
RECONNECT_INTERVAL = 3  # Seconds between reconnection attempts

# State Machine
class State(Enum):
    IDLE = "IDLE"                  # No reference registered
    REGISTERED = "REGISTERED"      # Reference set, not scanning
    SCANNING = "SCANNING"          # Actively matching

# Global state
running = False
current_state = State.IDLE
reference_barcodes = [None, None] # two independent reference slots: Ref 1, Ref 2
camera_sock = None
camera_connected = False          # Track camera connection status
gui_root = None
status_label = None
reference_label = None
log_text = None
ref1_btn = None
ref2_btn = None
start_stop_btn = None
camera_status_label = None        # Dedicated camera connection indicator
buzzer_request = None
buzzer_chip = None
proximity_request = None           # GPIO line request for the proximity sensor
proximity_chip = None

# Lock to protect camera_sock from concurrent access
camera_lock = threading.Lock()


def init_buzzer():
    """Initialize the buzzer GPIO"""
    global buzzer_request, buzzer_chip
    
    try:
        try:
            chip_path = '/dev/gpiochip4'
            buzzer_chip = gpiod.Chip(chip_path)
            chip_name = 'gpiochip4'
        except Exception:
            chip_path = '/dev/gpiochip0'
            buzzer_chip = gpiod.Chip(chip_path)
            chip_name = 'gpiochip0'
        
        buzzer_request = buzzer_chip.request_lines(
            consumer="scanner_buzzer",
            config={
                BUZZER_PIN: gpiod.LineSettings(
                    direction=gpiod.line.Direction.OUTPUT,
                    output_value=gpiod.line.Value.INACTIVE
                )
            }
        )
        
        update_log(f"✓ Buzzer initialized on GPIO {BUZZER_PIN} ({chip_name})")
        return True
    except Exception as e:
        update_log(f"⚠ Warning: Could not initialize buzzer: {e}")
        buzzer_request = None
        buzzer_chip = None
        return False


def play_mismatch_alarm():
    """Play a small, unique alarm sound for mismatch (double-beep pattern)"""
    global buzzer_request
    
    if buzzer_request is None:
        return
    
    try:
        buzzer_request.set_value(BUZZER_PIN, gpiod.line.Value.ACTIVE)
        time.sleep(0.08)
        buzzer_request.set_value(BUZZER_PIN, gpiod.line.Value.INACTIVE)
        time.sleep(0.05)
        buzzer_request.set_value(BUZZER_PIN, gpiod.line.Value.ACTIVE)
        time.sleep(0.08)
        buzzer_request.set_value(BUZZER_PIN, gpiod.line.Value.INACTIVE)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Proximity sensor
# ---------------------------------------------------------------------------

def init_proximity():
    """
    Initialize the proximity sensor GPIO as an input.
    Sensor is active-low (LOW when an object is detected). We enable an
    internal pull-up and set active_low=True so that a detected object reads
    back as gpiod Value.ACTIVE, which keeps is_object_present() intuitive.
    """
    global proximity_request, proximity_chip

    try:
        try:
            chip_path = '/dev/gpiochip4'
            proximity_chip = gpiod.Chip(chip_path)
            chip_name = 'gpiochip4'
        except Exception:
            chip_path = '/dev/gpiochip0'
            proximity_chip = gpiod.Chip(chip_path)
            chip_name = 'gpiochip0'

        proximity_request = proximity_chip.request_lines(
            consumer="scanner_proximity",
            config={
                PROXIMITY_PIN: gpiod.LineSettings(
                    direction=gpiod.line.Direction.INPUT,
                    bias=gpiod.line.Bias.PULL_UP,
                    active_low=True,   # object detected (physical LOW) -> Value.ACTIVE
                )
            }
        )

        update_log(f"✓ Proximity sensor initialized on GPIO {PROXIMITY_PIN} ({chip_name})")
        return True
    except Exception as e:
        update_log(f"⚠ Warning: Could not initialize proximity sensor: {e}")
        proximity_request = None
        proximity_chip = None
        return False


def is_object_present():
    """
    Return True if the proximity sensor currently detects an object.
    Fails safe: if the sensor is not initialized or a read fails, return
    False so behaviour falls back to the original 'NO READ = ignore' logic.
    """
    if proximity_request is None:
        return False
    try:
        return proximity_request.get_value(PROXIMITY_PIN) == gpiod.line.Value.ACTIVE
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Camera connection / reconnection
# ---------------------------------------------------------------------------

def try_connect_camera():
    """
    Attempt a single connection to the camera.
    Returns a connected socket on success, or None on failure.
    This is intentionally non-blocking with a short timeout.
    """
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(3.0)
        sock.connect((CAMERA_IP, CAMERA_PORT))
        return sock
    except Exception:
        try:
            sock.close()
        except Exception:
            pass
        return None


def camera_watchdog_thread():
    """
    Background thread that:
    - Continuously checks whether the camera socket is alive
    - Reconnects automatically whenever the connection is lost or was never made
    - Updates the GUI connection indicator
    """
    global camera_sock, camera_connected, running

    while running:
        with camera_lock:
            is_alive = _socket_is_alive(camera_sock)

        if not is_alive:
            # Mark as disconnected and update UI
            with camera_lock:
                if camera_sock:
                    try:
                        camera_sock.close()
                    except Exception:
                        pass
                camera_sock = None
                camera_connected = False

            _gui_set_camera_status(connected=False)
            update_log(f"⚠ Camera disconnected. Retrying every {RECONNECT_INTERVAL}s...")

            # Keep trying until connected or app is closing
            while running:
                time.sleep(RECONNECT_INTERVAL)
                if not running:
                    break

                update_log(f"🔄 Trying to connect to camera {CAMERA_IP}:{CAMERA_PORT} ...")
                new_sock = try_connect_camera()

                if new_sock:
                    with camera_lock:
                        camera_sock = new_sock
                        camera_connected = True
                    _gui_set_camera_status(connected=True)
                    update_log(f"✓ Camera connected at {CAMERA_IP}:{CAMERA_PORT}")
                    log_to_file(f"CAMERA CONNECTED: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
                    break  # Exit inner retry loop; outer loop will now monitor
                else:
                    update_log(f"✗ Camera not reachable. Retrying in {RECONNECT_INTERVAL}s...")
        else:
            # Connection looks alive; check again shortly
            time.sleep(1.0)


def _socket_is_alive(sock):
    """Quick non-destructive check of socket health."""
    if sock is None:
        return False
    try:
        sock.setblocking(False)
        data = sock.recv(1, socket.MSG_PEEK)
        sock.setblocking(True)
        return len(data) > 0
    except BlockingIOError:
        # No data available but socket is still open — that's fine
        sock.setblocking(True)
        return True
    except Exception:
        try:
            sock.setblocking(True)
        except Exception:
            pass
        return False


def _gui_set_camera_status(connected: bool):
    """Thread-safe GUI update for camera status indicator."""
    if gui_root is None:
        return
    if connected:
        gui_root.after(0, lambda: _apply_camera_status(
            "🟢 Camera: Connected", "green"))
        gui_root.after(0, _unlock_buttons)
    else:
        gui_root.after(0, lambda: _apply_camera_status(
            "🔴 Camera: Disconnected — waiting...", "red"))
        gui_root.after(0, _lock_buttons)


def _apply_camera_status(text, color):
    if camera_status_label:
        bg = "#06d6a0" if color == "green" else "#ef476f"
        camera_status_label.config(text=text, foreground="#ffffff", background=bg)


def _lock_buttons():
    """Disable all action buttons (e.g. while camera is offline or mid-scan)."""
    for btn in (ref1_btn, ref2_btn, start_stop_btn):
        if btn:
            btn.config(state='disabled')


def _unlock_buttons():
    """Re-enable buttons according to current state after camera reconnects."""
    update_button_states()


# ---------------------------------------------------------------------------
# Scanning helpers
# ---------------------------------------------------------------------------

def scan_code(sock):
    """Scan a barcode from the camera"""
    try:
        sock.send(b"TRIGGER\r\n")
        sock.settimeout(2.0)
        data = sock.recv(1024)
        
        if data:
            code = data.decode('utf-8').strip()
            lines = code.split('\n')
            for line in lines:
                line = line.strip()
                if line:
                    return line
        return None
    except socket.timeout:
        return None
    except Exception as e:
        update_log(f"Error scanning: {e}")
        return None


def is_no_read(code):
    """
    Check if the value received from the camera is a NO READ response.
    Handles all casing and formatting variations the camera might send:
    "NoRead", "NO READ", "No Read", "no_read", "NO-READ", etc.
    """
    if code is None:
        return False
    normalized = code.strip().upper().replace(" ", "").replace("_", "").replace("-", "")
    return normalized == "NOREAD"


def _scan_reference_once(label):
    """
    Scan a single barcode for reference `label` ("1" or "2").
    Retries on NO READ / no-barcode with a Retry/Cancel prompt.
    Returns the scanned code, or None if cancelled / kept failing.
    """
    while True:
        update_status(f"Scanning Reference {label}...")
        update_log(f"📸 Scanning Reference {label} from camera...")

        with camera_lock:
            sock = camera_sock if camera_connected else None
        code = scan_code(sock) if sock else None

        if not is_no_read(code) and code:
            return code

        reason = "NO READ" if is_no_read(code) else "no barcode detected"
        update_log(f"✗ Reference {label} scan failed - {reason}")
        log_to_file(f"REFERENCE {label} SCAN FAILED - {reason}")
        retry = messagebox.askretrycancel(
            f"Scan Failed - Reference {label}",
            f"Camera returned {reason}.\n\n"
            f"Present the barcode for Reference {label} clearly, then click Retry.")
        if not retry:
            return None


def register_single_reference(index):
    """
    Register (or override) ONLY the reference in slot `index` (0 = Ref 1, 1 = Ref 2).
    Scans one barcode and stores it in that slot without touching the other.
    During matching, a scan matching EITHER stored reference is accepted.
    """
    global reference_barcodes, current_state

    label = str(index + 1)

    if current_state == State.SCANNING:
        update_log(f"✗ ERROR: Stop matching before changing Reference {label}!")
        messagebox.showwarning("Error", "Cannot change a reference while matching!\nPlease press Stop first.")
        return

    with camera_lock:
        connected = camera_connected
    if not connected:
        msg = "✗ ERROR: Camera not connected!"
        update_log(msg)
        messagebox.showerror("Error", msg)
        return

    existing = reference_barcodes[index]
    action = "Overriding" if existing else "Registering"

    _lock_buttons()
    gui_root.update()
    try:
        update_log(f"🔖 {action} Reference {label}" + (f" (was: {existing})" if existing else ""))
        code = _scan_reference_once(label)
        if code is None:
            update_log(f"■ Reference {label} cancelled." +
                       (f" Kept previous: {existing}" if existing else ""))
            update_status("Registration cancelled")
            return

        reference_barcodes[index] = code
        if current_state == State.IDLE:
            current_state = State.REGISTERED

        update_log(f"✓ Reference {label} set: {code}")
        log_to_file(f"REFERENCE {label} REGISTERED: {code}")
        update_status(f"Reference {label} = {code}")
        update_reference_display(reference_barcodes)
    finally:
        update_button_states()


def start_scanning():
    global current_state, reference_barcodes

    active = [b for b in reference_barcodes if b]
    if not active:
        return

    current_state = State.SCANNING
    refs = " | ".join(active)

    update_log("=" * 60)
    update_log("▶ MATCHING STARTED (continuous mode)")
    update_log(f"References (accept either): {refs}")
    update_log(f"State: {current_state.value}")
    update_log(f"Matching every {SCAN_INTERVAL} second")
    update_log("Press 'Stop Matching' to stop")
    update_log("=" * 60)
    log_to_file("=" * 70)
    log_to_file(f"MATCHING STARTED - References (either): {refs}")
    log_to_file(f"STATE: {current_state.value}")
    log_to_file("=" * 70)

    update_status(f"SCANNING - Refs: {refs}")
    update_button_states()


def stop_scanning():
    global current_state
    
    current_state = State.REGISTERED
    
    update_log("=" * 60)
    update_log("■ MATCHING STOPPED")
    update_log(f"State: {current_state.value}")
    update_log("Press 'Start Matching' to START again")
    update_log("Press 'Register Reference' to re-register")
    update_log("=" * 60)
    log_to_file("=" * 70)
    log_to_file("MATCHING STOPPED")
    log_to_file(f"STATE: {current_state.value}")
    log_to_file("=" * 70)
    
    update_status(f"Stopped - Refs: {' | '.join(b for b in reference_barcodes if b)}")
    update_button_states()


def compare_and_log(scanned_code):
    """
    Compare scanned code against reference, taking the proximity sensor into account.

    Decision table:
      * Camera read a NO barcode (NO READ / None):
          - proximity DETECTS an object -> ALARM (a product passed unverified)
          - proximity detects NOTHING   -> DO NOTHING (silent idle)
      * Camera read a barcode:
          - matches EITHER of the 2 references -> OK   (no alarm)
          - matches NEITHER reference          -> ALARM (unchanged legacy action)
    """
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # ── No barcode read from the camera (NO READ or empty/timeout) ────────────
    # Camera is in auto-trigger mode and sends "NO READ" (or nothing) when it
    # cannot decode a barcode. Whether this is a problem depends on the
    # proximity sensor: an object present + no read means a product went by
    # unverified and must raise the alarm.
    if scanned_code is None or is_no_read(scanned_code):
        if is_object_present():
            update_log(f"[{timestamp}] 🚨 ALARM — object detected but camera NO READ (unverified product)")
            log_to_file(f"[{timestamp}] ALARM: PROXIMITY DETECTED + NO READ (unverified product)")
            play_mismatch_alarm()
            return False
        # No object in front of the camera -> nothing is happening, stay silent.
        return None  # None signals "not applicable" — neither match nor mismatch

    # ── Normal comparison (accept EITHER registered barcode) ─────────────────
    active = [b for b in reference_barcodes if b]
    if scanned_code in active:
        result = "OK"
        update_log(f"[{timestamp}] ✓ MATCH - {scanned_code}")
    else:
        result = "ERROR"
        expected = " or ".join(active) if active else "(none)"
        update_log(f"[{timestamp}] ✗ ERROR - {scanned_code} (expected: {expected})")
        play_mismatch_alarm()

    log_to_file(f"[{timestamp}] {result}: {scanned_code}")
    return result == "OK"


def log_to_file(message):
    try:
        with open(OUTPUT_FILE, 'a') as f:
            f.write(f"{message}\n")
    except Exception as e:
        update_log(f"Error writing to file: {e}")


def scanning_loop_thread():
    """Thread that performs continuous scanning when active"""
    global running, current_state

    while running:
        if current_state == State.SCANNING:
            with camera_lock:
                sock = camera_sock if camera_connected else None

            if sock:
                start_time = time.time()
                code = scan_code(sock)
                # Always evaluate — a None/NO READ result combined with the
                # proximity sensor may itself be an alarm condition.
                compare_and_log(code)
                elapsed = time.time() - start_time
                time.sleep(max(0, SCAN_INTERVAL - elapsed))
            else:
                # Camera temporarily offline during scanning
                update_log("⚠ Camera offline during scan — waiting for reconnect...")
                time.sleep(1.0)
        else:
            time.sleep(0.1)


# ---------------------------------------------------------------------------
# Button handlers
# ---------------------------------------------------------------------------

def on_ref_button(index):
    """Handler for the Reference 1 / Reference 2 buttons. Registers/overrides
    only that one slot."""
    label = index + 1
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    update_log(f"\n[{timestamp}] 🔘 REFERENCE {label} BUTTON PRESSED")
    log_to_file(f"[{timestamp}] REFERENCE {label} BUTTON PRESSED")
    register_single_reference(index)


def on_start_stop_button():
    global current_state

    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    update_log(f"\n[{timestamp}] 🔘 START/STOP BUTTON PRESSED")

    active = [b for b in reference_barcodes if b]

    if current_state == State.SCANNING:
        log_to_file(f"[{timestamp}] START/STOP BUTTON PRESSED - Stop Matching")
        stop_scanning()

    elif not active:
        msg = "✗ ERROR: Register at least one reference (1 or 2) first!"
        update_log(msg)
        log_to_file(f"[{timestamp}] ERROR: Cannot start - no reference registered")
        messagebox.showwarning("Error", "No reference registered!\nPlease register Reference 1 or 2 first.")

    else:
        log_to_file(f"[{timestamp}] START/STOP BUTTON PRESSED - Start Matching")
        start_scanning()


# ---------------------------------------------------------------------------
# GUI helpers
# ---------------------------------------------------------------------------

def update_log(message):
    if log_text and gui_root:
        gui_root.after(0, lambda m=message: _append_log(m))


def _append_log(message):
    if log_text:
        log_text.insert(tk.END, f"{message}\n")
        log_text.see(tk.END)


def update_status(message):
    if status_label and gui_root:
        gui_root.after(0, lambda: status_label.config(text=f"Status: {message}"))


def update_reference_display(barcodes):
    if reference_label:
        parts = [f"Ref{i+1}: {b}" for i, b in enumerate(barcodes) if b]
        if parts:
            reference_label.config(text="  •  ".join(parts), foreground="#06d6a0")
        else:
            reference_label.config(text="References: none set", foreground="#ef476f")


def update_button_states():
    """Update the 3 buttons' state/labels. Reference buttons show their stored
    barcode value once set; they are disabled while matching is active."""
    global ref1_btn, ref2_btn, start_stop_btn, current_state

    # If camera is offline, keep everything disabled
    if not camera_connected:
        _lock_buttons()
        return

    scanning = current_state == State.SCANNING
    active = [b for b in reference_barcodes if b]

    # ── Reference buttons (show the registered value on the button) ──────────
    for i, btn in enumerate((ref1_btn, ref2_btn)):
        if btn is None:
            continue
        code = reference_barcodes[i]
        if code:
            btn.config(text=f"Reference {i+1}  ✓\n{code}",
                       bg=ACCENT_GREEN, activebackground="#05b888")
        else:
            btn.config(text=f"Register\nReference {i+1}",
                       bg=ACCENT_BLUE, activebackground="#3ab4d9")
        btn.config(state='disabled' if scanning else 'normal')

    # ── Start / Stop button ──────────────────────────────────────────────────
    if start_stop_btn:
        if scanning:
            start_stop_btn.config(state='normal', text="■  Stop Matching",
                                  bg=ACCENT_ORANGE, activebackground="#d96e00")
        elif active:
            start_stop_btn.config(state='normal', text="▶  Start Matching",
                                  bg=ACCENT_GREEN, activebackground="#05b888")
        else:
            start_stop_btn.config(state='disabled', text="Start Matching",
                                  bg=BTN_DISABLED, activebackground=BTN_DISABLED)


# ---------------------------------------------------------------------------
# GUI creation
# ---------------------------------------------------------------------------

# ── Dark-theme colour palette ───────────────────────────────────────────
BG_DARK      = "#1a1a2e"   # window / root background
BG_PANEL     = "#16213e"   # panel / frame background
BG_LOG       = "#0d1117"   # log pane background
FG_TEXT      = "#e0e0e0"   # primary text
FG_MUTED     = "#8892b0"   # secondary / muted text
FG_LOG       = "#c9d1d9"   # log text
ACCENT_BLUE  = "#4cc9f0"   # register button
ACCENT_GREEN = "#06d6a0"   # start / connected
ACCENT_ORANGE= "#f77f00"   # stop / scanning
ACCENT_RED   = "#ef476f"   # error / disconnected
BTN_DISABLED = "#333333"   # disabled button face
SEP_COLOR    = "#0f3460"   # separator / border accent


def create_gui():
    global gui_root, status_label, reference_label, log_text
    global ref1_btn, ref2_btn, start_stop_btn, camera_status_label
    
    gui_root = tk.Tk()
    gui_root.title("Barcode Reader")
    gui_root.geometry("800x480")
    gui_root.resizable(True, True)
    gui_root.configure(bg=BG_DARK)
    
    # ── Main container ──────────────────────────────────────────────────────
    main_frame = tk.Frame(gui_root, bg=BG_DARK, padx=8, pady=6)
    main_frame.grid(row=0, column=0, sticky="nsew")
    gui_root.columnconfigure(0, weight=1)
    gui_root.rowconfigure(0, weight=1)
    
    # ── Title bar ───────────────────────────────────────────────────────────
    title_frame = tk.Frame(main_frame, bg=BG_PANEL, pady=4)
    title_frame.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 4))
    tk.Label(title_frame, text="⬡  BARCODE  READER",
             font=("Helvetica", 14, "bold"), fg=ACCENT_BLUE, bg=BG_PANEL
    ).pack()

    # ── Camera status banner ────────────────────────────────────────────────
    camera_status_label = tk.Label(
        main_frame,
        text="  ●  Camera: Disconnected — waiting...  ",
        font=("Helvetica", 10, "bold"),
        foreground="#ffffff",
        background=ACCENT_RED,
        pady=3
    )
    camera_status_label.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 4))

    # ── Status row ──────────────────────────────────────────────────────────
    status_frame = tk.Frame(main_frame, bg=BG_PANEL, padx=10, pady=6)
    status_frame.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(0, 4))
    status_frame.columnconfigure(1, weight=1)

    status_label = tk.Label(status_frame, text=f"State: {current_state.value}",
                            font=("Helvetica", 11, "bold"), fg=FG_TEXT, bg=BG_PANEL,
                            anchor="w")
    status_label.grid(row=0, column=0, sticky="w")

    tk.Label(status_frame, text="  │  ", font=("Helvetica", 11),
             fg=SEP_COLOR, bg=BG_PANEL).grid(row=0, column=1, sticky="w")

    reference_label = tk.Label(status_frame, text="Reference: Not set",
                               font=("Helvetica", 11), fg=ACCENT_RED, bg=BG_PANEL,
                               anchor="w")
    reference_label.grid(row=0, column=2, sticky="w")

    # ── Buttons (3): Reference 1 | Reference 2 | Start/Stop ──────────────────
    btn_frame = tk.Frame(main_frame, bg=BG_DARK)
    btn_frame.grid(row=3, column=0, columnspan=2, sticky="ew", pady=4)
    btn_frame.columnconfigure(0, weight=1)
    btn_frame.columnconfigure(1, weight=1)
    btn_frame.columnconfigure(2, weight=1)

    _btn_common = dict(
        font=("Helvetica", 12, "bold"),
        fg="#ffffff", activeforeground="#ffffff",
        disabledforeground="#cfd6e0",
        padx=8, pady=12,
        relief=tk.FLAT, bd=0, cursor="hand2",
        justify="center",
        state="disabled",
    )

    ref1_btn = tk.Button(
        btn_frame, text="Register\nReference 1",
        command=lambda: on_ref_button(0),
        bg=BTN_DISABLED, activebackground="#3ab4d9", **_btn_common)
    ref1_btn.grid(row=0, column=0, padx=(0, 3), sticky="ew")

    ref2_btn = tk.Button(
        btn_frame, text="Register\nReference 2",
        command=lambda: on_ref_button(1),
        bg=BTN_DISABLED, activebackground="#3ab4d9", **_btn_common)
    ref2_btn.grid(row=0, column=1, padx=3, sticky="ew")

    start_stop_btn = tk.Button(
        btn_frame, text="Start Matching",
        command=on_start_stop_button,
        bg=BTN_DISABLED, activebackground="#444444", **_btn_common)
    start_stop_btn.grid(row=0, column=2, padx=(3, 0), sticky="ew")

    # ── Activity log ────────────────────────────────────────────────────────
    log_header = tk.Frame(main_frame, bg=BG_PANEL)
    log_header.grid(row=4, column=0, columnspan=2, sticky="ew")
    tk.Label(log_header, text="  ACTIVITY LOG", font=("Helvetica", 9, "bold"),
             fg=FG_MUTED, bg=BG_PANEL, anchor="w", pady=2).pack(fill="x")

    log_frame = tk.Frame(main_frame, bg=BG_LOG, bd=0)
    log_frame.grid(row=5, column=0, columnspan=2, sticky="nsew", pady=(0, 2))
    main_frame.rowconfigure(5, weight=1)
    main_frame.columnconfigure(0, weight=1)

    log_text = scrolledtext.ScrolledText(
        log_frame,
        font=("Consolas", 9),
        bg=BG_LOG, fg=FG_LOG,
        insertbackground=FG_LOG,
        selectbackground=SEP_COLOR,
        relief=tk.FLAT, bd=0,
        wrap=tk.WORD,
        padx=6, pady=4
    )
    log_text.pack(fill="both", expand=True)

    update_reference_display([])

    # ── Close handler ───────────────────────────────────────────────────────
    def on_closing():
        if messagebox.askokcancel("Quit", "Do you want to quit?"):
            cleanup()
            gui_root.destroy()

    gui_root.protocol("WM_DELETE_WINDOW", on_closing)

    return gui_root


# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------

def cleanup():
    global running, current_state, camera_sock, buzzer_request, buzzer_chip, camera_connected
    global proximity_request, proximity_chip

    running = False
    current_state = State.IDLE
    camera_connected = False
    
    time.sleep(0.3)
    
    with camera_lock:
        if camera_sock:
            try:
                camera_sock.close()
            except Exception:
                pass
            camera_sock = None
    
    if buzzer_request:
        try:
            buzzer_request.set_value(BUZZER_PIN, gpiod.line.Value.INACTIVE)
            buzzer_request.release()
        except Exception:
            pass
        buzzer_request = None
    
    if buzzer_chip:
        try:
            buzzer_chip.close()
        except Exception:
            pass
        buzzer_chip = None

    if proximity_request:
        try:
            proximity_request.release()
        except Exception:
            pass
        proximity_request = None

    if proximity_chip:
        try:
            proximity_chip.close()
        except Exception:
            pass
        proximity_chip = None

    log_to_file("=" * 70)
    log_to_file(f"Session ended: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    log_to_file("=" * 70)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    global running, gui_root
    
    gui_root = create_gui()
    
    log_to_file("\n" + "=" * 70)
    log_to_file(f"Session started: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    log_to_file(f"Initial State: {current_state.value}")
    log_to_file("=" * 70)
    
    update_log("=" * 70)
    update_log("  BARCODE READER")
    update_log("=" * 70)
    update_log(f"\nCamera: {CAMERA_IP}:{CAMERA_PORT}")
    update_log(f"Output: {OUTPUT_FILE}")
    update_log(f"Reconnect interval: {RECONNECT_INTERVAL}s")
    update_log("=" * 70 + "\n")
    
    init_buzzer()
    init_proximity()

    # Start all background threads
    running = True

    watchdog = threading.Thread(target=camera_watchdog_thread, daemon=True)
    watchdog.start()

    scan_thread = threading.Thread(target=scanning_loop_thread, daemon=True)
    scan_thread.start()

    update_log("🔄 Waiting for camera to come online...")
    update_log("Buttons will unlock automatically once the camera connects.\n")
    
    try:
        gui_root.mainloop()
    except KeyboardInterrupt:
        update_log("\n\nShutting down...")
    finally:
        cleanup()


if __name__ == "__main__":
    main()
```
