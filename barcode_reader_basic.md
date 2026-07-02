# Barcode Reader — Basic

Raspberry Pi 5 GUI application that verifies barcodes on a production line against a single registered reference. **No proximity sensor.**

- **Title shown to user:** `BARCODE READER`
- **Source file on the Pi:** `~/Desktop/copies/barcode_reader_basic.py`
- **Camera:** `192.168.0.180:9100` (TCP, auto-trigger mode)
- **Read rate:** `SCAN_INTERVAL = 0.1` → 10 reads/sec (100 ms)
- **Buzzer:** GPIO6

## What it does
Two virtual buttons: **Register Reference** and **Start/Stop Matching**.

1. Register a reference barcode from the camera.
2. Start matching — every 100 ms it reads a barcode and compares it to the reference.

| Situation | Action |
|-----------|--------|
| Scanned barcode **matches** reference | ✓ OK (logged) |
| Scanned barcode is **wrong** | 🚨 ALARM (buzzer double-beep) |
| Camera returns **NO READ** | Ignored (not a barcode) |

## State machine
`IDLE` (no reference) → `REGISTERED` (reference set) → `SCANNING` (matching active).

## Extra behaviour
- **Auto-reconnect:** camera connection is monitored; buttons lock while offline and unlock on reconnect.
- **Logging:** all events written to `scan_results.txt` and the on-screen activity log.

## Run
```bash
cd ~/Desktop/copies
DISPLAY=:0 python3 barcode_reader_basic.py
```

## Full source
```python
#!/usr/bin/env python3
"""
Hamza2 GUI Scanner - Virtual Button Control with State Machine
- Virtual Button 1: Register reference barcode
- Virtual Button 2: Start/Stop matching
- Camera: 192.168.0.180:9100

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
SCAN_INTERVAL = 0.1     # seconds between reads (0.1 = 10 reads per sec, 100 ms)
OUTPUT_FILE = "scan_results.txt"
BUZZER_PIN = 6          # GPIO pin for buzzer
RECONNECT_INTERVAL = 3  # Seconds between reconnection attempts

# State Machine
class State(Enum):
    IDLE = "IDLE"                  # No reference registered
    REGISTERED = "REGISTERED"      # Reference set, not scanning
    SCANNING = "SCANNING"          # Actively matching

# Global state
running = False
current_state = State.IDLE
reference_barcode = None
camera_sock = None
camera_connected = False          # Track camera connection status
gui_root = None
status_label = None
reference_label = None
log_text = None
register_btn = None
start_stop_btn = None
camera_status_label = None        # Dedicated camera connection indicator
buzzer_request = None
buzzer_chip = None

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
    """Disable action buttons while camera is offline."""
    if register_btn:
        register_btn.config(state='disabled')
    if start_stop_btn:
        start_stop_btn.config(state='disabled')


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


def register_reference_barcode():
    """Register the reference barcode to compare against"""
    global reference_barcode, camera_sock, current_state
    
    with camera_lock:
        sock = camera_sock
        connected = camera_connected

    if not connected or sock is None:
        msg = "✗ ERROR: Camera not connected!"
        update_log(msg)
        messagebox.showerror("Error", msg)
        return
    
    update_log("📸 Scanning reference barcode from camera...")
    update_status("Scanning reference...")
    
    register_btn.config(state='disabled')
    gui_root.update()
    
    with camera_lock:
        sock = camera_sock
    code = scan_code(sock) if sock else None
    
    register_btn.config(state='normal')

    # Do not accept NO READ as a reference barcode
    if is_no_read(code):
        msg = "✗ ERROR: Camera returned NO READ. Please try again."
        update_log(msg)
        update_status("Scan failed - NO READ")
        log_to_file("REFERENCE SCAN FAILED - NO READ")
        messagebox.showwarning("Scan Failed", "Camera returned NO READ.\nPlease present a barcode and try again.")
        return
    
    if code:
        reference_barcode = code
        current_state = State.REGISTERED
        
        msg = f"✓ Reference barcode registered: {reference_barcode}"
        update_log(msg)
        update_log(f"→ State: {current_state.value}")
        update_log(f"→ Now press 'Start Matching' to begin")
        log_to_file(f"REFERENCE REGISTERED: {reference_barcode}")
        log_to_file(f"STATE: {current_state.value}")
        
        update_status(f"Registered: {reference_barcode}")
        update_reference_display(reference_barcode)
        update_button_states()
        
        messagebox.showinfo("Success", f"Reference barcode registered:\n{reference_barcode}")
    else:
        msg = "✗ ERROR: No barcode detected. Try again."
        update_log(msg)
        update_status("Scan failed - No barcode detected")
        log_to_file("REFERENCE SCAN FAILED - No barcode detected")
        messagebox.showwarning("Scan Failed", "No barcode detected. Please try again.")


def start_scanning():
    global current_state, reference_barcode
    
    if not reference_barcode:
        return
    
    current_state = State.SCANNING
    
    update_log("=" * 60)
    update_log("▶ MATCHING STARTED (continuous mode)")
    update_log(f"Reference: {reference_barcode}")
    update_log(f"State: {current_state.value}")
    update_log(f"Matching every {SCAN_INTERVAL} second")
    update_log("Press 'Stop Matching' to stop")
    update_log("=" * 60)
    log_to_file("=" * 70)
    log_to_file(f"MATCHING STARTED - Reference: {reference_barcode}")
    log_to_file(f"STATE: {current_state.value}")
    log_to_file("=" * 70)
    
    update_status(f"SCANNING - Reference: {reference_barcode}")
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
    
    update_status(f"Stopped - Reference: {reference_barcode}")
    update_button_states()


def compare_and_log(scanned_code):
    """
    Compare scanned code against reference.
    NO READ messages from the camera are ignored entirely —
    they are not barcodes and should not trigger the buzzer or count as errors.
    """
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # ── NO READ guard ────────────────────────────────────────────────────────
    # Camera is in auto-trigger mode and sends "NO READ" when nothing is in view.
    # This is not a scannable barcode, so skip comparison and buzzer entirely.
    if is_no_read(scanned_code):
        update_log(f"[{timestamp}] ⚠ NO READ — skipped (not a barcode)")
        log_to_file(f"[{timestamp}] NO READ: skipped")
        return None  # None signals "not applicable" — neither match nor mismatch

    # ── Normal comparison ────────────────────────────────────────────────────
    if scanned_code == reference_barcode:
        result = "OK"
        update_log(f"[{timestamp}] ✓ MATCH - {scanned_code}")
    else:
        result = "ERROR"
        update_log(f"[{timestamp}] ✗ ERROR - {scanned_code} (expected: {reference_barcode})")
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
                if code:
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

def on_register_button():
    global current_state, reference_barcode
    
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    update_log(f"\n[{timestamp}] 🔘 REGISTER BUTTON PRESSED")
    
    if current_state == State.SCANNING:
        msg = "✗ ERROR: Must STOP scanning before re-registering!"
        update_log(msg)
        update_log("→ Press 'Stop Matching' to STOP first")
        log_to_file(f"[{timestamp}] ERROR: Cannot register while scanning")
        messagebox.showwarning("Error", "Cannot register while scanning!\nPlease stop matching first.")
        
    elif current_state == State.REGISTERED:
        update_log(f"⚠ WARNING: Overwriting existing reference: {reference_barcode}")
        log_to_file(f"[{timestamp}] WARNING: Re-registering (overwriting {reference_barcode})")
        
        if messagebox.askyesno("Overwrite Reference?", 
                              f"Overwrite existing reference?\nCurrent: {reference_barcode}"):
            register_reference_barcode()
    else:
        log_to_file(f"[{timestamp}] REGISTER BUTTON PRESSED - Register Reference")
        register_reference_barcode()


def on_start_stop_button():
    global current_state
    
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    update_log(f"\n[{timestamp}] 🔘 START/STOP BUTTON PRESSED")
    
    if current_state == State.IDLE:
        msg = "✗ ERROR: Must REGISTER reference barcode first!"
        update_log(msg)
        update_log("→ Press 'Register Reference' to REGISTER")
        log_to_file(f"[{timestamp}] ERROR: Cannot start - No reference registered")
        messagebox.showwarning("Error", "No reference barcode registered!\nPlease register a reference first.")
        
    elif current_state == State.REGISTERED:
        log_to_file(f"[{timestamp}] START/STOP BUTTON PRESSED - Start Matching")
        start_scanning()
        
    elif current_state == State.SCANNING:
        log_to_file(f"[{timestamp}] START/STOP BUTTON PRESSED - Stop Matching")
        stop_scanning()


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


def update_reference_display(barcode):
    if reference_label:
        if barcode:
            reference_label.config(text=f"Reference: {barcode}", foreground="#06d6a0")
        else:
            reference_label.config(text="Reference: Not set", foreground="#ef476f")


def update_button_states():
    """Update button states and text based on current state"""
    global register_btn, start_stop_btn, current_state
    
    # If camera is offline, keep everything disabled
    if not camera_connected:
        _lock_buttons()
        return

    if current_state == State.IDLE:
        register_btn.config(state='normal', bg="#4cc9f0", activebackground="#3ab4d9")
        start_stop_btn.config(state='normal', text="Start Matching",
                              bg="#555555", activebackground="#444444")
        
    elif current_state == State.REGISTERED:
        register_btn.config(state='normal', bg="#4cc9f0", activebackground="#3ab4d9")
        start_stop_btn.config(state='normal', text="▶  Start Matching",
                              bg="#06d6a0", activebackground="#05b888")
        
    elif current_state == State.SCANNING:
        register_btn.config(state='disabled', bg="#333333", activebackground="#333333")
        start_stop_btn.config(state='normal', text="■  Stop Matching",
                              bg="#f77f00", activebackground="#d96e00")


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
    global register_btn, start_stop_btn, camera_status_label
    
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

    # ── Buttons ─────────────────────────────────────────────────────────────
    btn_frame = tk.Frame(main_frame, bg=BG_DARK)
    btn_frame.grid(row=3, column=0, columnspan=2, sticky="ew", pady=4)
    btn_frame.columnconfigure(0, weight=1)
    btn_frame.columnconfigure(1, weight=1)

    register_btn = tk.Button(
        btn_frame, text="Register Reference",
        command=on_register_button,
        font=("Helvetica", 13, "bold"),
        bg=BTN_DISABLED, fg="#ffffff",
        activebackground="#3ab4d9", activeforeground="#ffffff",
        disabledforeground="#666666",
        padx=10, pady=12,
        relief=tk.FLAT, bd=0, cursor="hand2",
        state="disabled"
    )
    register_btn.grid(row=0, column=0, padx=(0, 4), sticky="ew")

    start_stop_btn = tk.Button(
        btn_frame, text="Start Matching",
        command=on_start_stop_button,
        font=("Helvetica", 13, "bold"),
        bg=BTN_DISABLED, fg="#ffffff",
        activebackground="#444444", activeforeground="#ffffff",
        disabledforeground="#666666",
        padx=10, pady=12,
        relief=tk.FLAT, bd=0, cursor="hand2",
        state="disabled"
    )
    start_stop_btn.grid(row=0, column=1, padx=(4, 0), sticky="ew")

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

    update_reference_display(None)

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
