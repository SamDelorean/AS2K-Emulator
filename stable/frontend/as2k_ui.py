#!/usr/bin/env python3
"""AS2K Emulator GTK3 front-end shell.

This module intentionally keeps hardware semantics in the emulator core.
It provides the stable application identity, menus, LCD presentation,
virtual special keys, capture helpers, and the workbench-only payload selector.
The core bridge is intentionally narrow: commands and events use small
append-only runtime queue files, and the LCD is mirrored from an 8-bit 240x36
frame file.  Paths are supplied through AS2K_UI_CONTROL_FILE,
AS2K_UI_EVENT_FILE and AS2K_UI_FRAME_FILE.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk  # noqa: E402

LCD_WIDTH = 240
LCD_HEIGHT = 36
LCD_BG = (138, 146, 148)
LCD_FG = (92, 83, 88)
VIDEO_FPS = 25
VIDEO_SCALE = 4
IR_VISIBLE_BYTES = 64


def xdg_runtime_dir() -> Path:
    value = os.environ.get("XDG_RUNTIME_DIR")
    if value:
        return Path(value) / "as2k"
    return Path(tempfile.gettempdir()) / f"as2k-{os.getuid()}"


class AS2KWindow(Gtk.ApplicationWindow):
    def __init__(self, app: Gtk.Application) -> None:
        super().__init__(application=app)
        self.set_title("AS2K Emulator")
        self.set_border_width(0)
        self.connect("delete-event", self._on_delete_event)
        self.connect("key-press-event", self._on_host_key_press)
        self.connect("key-release-event", self._on_host_key_release)

        self.pc_connected = False
        self.printer_connected = False
        self.ir_enabled = False
        self.recording = False
        self.workbench = os.environ.get("AS2K_WORKBENCH", "0") == "1"
        self.payload_name = "STOCK"
        self.payload_path: Optional[Path] = None
        self.pending_payload_path: Optional[Path] = None
        self.pending_boot_clear = False
        self.boot_request_number = 0
        self.pending_boot_request: Optional[str] = None
        self.firmware_path: Optional[Path] = None
        self.dictrom_path: Optional[Path] = None
        self.send_capture = bytearray()
        self.ir_tail = bytearray()
        self.ir_total = 0
        self.ir_mode = ""

        runtime = xdg_runtime_dir()
        runtime.mkdir(parents=True, exist_ok=True)
        self.control_file = Path(os.environ.get("AS2K_UI_CONTROL_FILE", runtime / "control.queue"))
        self.event_file = Path(os.environ.get("AS2K_UI_EVENT_FILE", runtime / "events.queue"))
        self.frame_file = Path(os.environ.get("AS2K_UI_FRAME_FILE", runtime / "lcd.bin"))
        self.frame_mtime_ns = -1
        self.event_offset = 0
        self.control_file.touch(exist_ok=True)
        self.event_file.touch(exist_ok=True)

        self.video_process: Optional[subprocess.Popen] = None
        self.video_tmp: Optional[Path] = None
        self.video_timer: int = 0

        self.lcd_pixbuf = GdkPixbuf.Pixbuf.new(
            GdkPixbuf.Colorspace.RGB, False, 8, LCD_WIDTH, LCD_HEIGHT
        )
        self._clear_lcd()

        # A chosen LCD zoom is independent of the window's extra space.
        # Fullscreen alone fits the display area dynamically.
        self._lcd_fullscreen = False
        self._build_ui()
        self._update_header()
        self._update_ir_line("IR: OFF")
        GLib.timeout_add(20, self._poll_frame_file)
        GLib.timeout_add(50, self._poll_events)

    @staticmethod
    def _host_key_name(event) -> Optional[str]:
        name = Gdk.keyval_name(event.keyval) or ""
        aliases = {
            "Escape": "ESC", "BackSpace": "BACKSPACE", "Tab": "TAB",
            "Return": "RETURN", "KP_Enter": "ENTER", "space": "SPACE",
            "Home": "HOME", "End": "END", "Left": "LEFT", "Right": "RIGHT",
            "Up": "UP", "Down": "DOWN", "Caps_Lock": "CAPSLOCK",
            "Shift_L": "LSHIFT", "Shift_R": "RSHIFT", "Control_L": "LCTRL",
            "Alt_L": "LALT", "Alt_R": "RALT", "ISO_Level3_Shift": "RALT",
            "Super_L": "COMMAND", "Meta_L": "COMMAND", "Page_Up": "COMMAND",
            "F9": "PRINT", "F10": "SPELL", "F11": "FIND", "F12": "SEND",
            "grave": "GRAVE", "asciitilde": "GRAVE",
            "minus": "MINUS", "underscore": "MINUS",
            "equal": "EQUALS", "plus": "EQUALS",
            "bracketleft": "LBRACKET", "braceleft": "LBRACKET",
            "bracketright": "RBRACKET", "braceright": "RBRACKET",
            "backslash": "BACKSLASH", "bar": "BACKSLASH",
            "semicolon": "SEMICOLON", "colon": "SEMICOLON",
            "apostrophe": "QUOTE", "quotedbl": "QUOTE",
            "comma": "COMMA", "less": "COMMA",
            "period": "PERIOD", "greater": "PERIOD",
            "slash": "SLASH", "question": "SLASH",
            "parenright": "0", "exclam": "1", "at": "2", "numbersign": "3",
            "dollar": "4", "percent": "5", "asciicircum": "6",
            "ampersand": "7", "asterisk": "8", "parenleft": "9",
        }
        if name in aliases:
            return aliases[name]
        if name.startswith("F") and name[1:].isdigit() and 1 <= int(name[1:]) <= 8:
            return name
        if len(name) == 1:
            ch = name.upper()
            if "A" <= ch <= "Z" or "0" <= ch <= "9":
                return ch
        return None

    def _on_host_key_press(self, _widget, event) -> bool:
        key = self._host_key_name(event)
        if key:
            self._send_control(f"KEYDOWN {key}")
        return False

    def _on_host_key_release(self, _widget, event) -> bool:
        key = self._host_key_name(event)
        if key:
            self._send_control(f"KEYUP {key}")
        return False

    def _build_ui(self) -> None:
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.add(root)

        self.header = Gtk.Label()
        self.header.set_xalign(0.0)
        self.header.set_margin_start(10)
        self.header.set_margin_end(10)
        self.header.set_margin_top(6)
        self.header.set_margin_bottom(6)
        root.pack_start(self.header, False, False, 0)

        root.pack_start(self._build_menu_bar(), False, False, 0)

        lcd_frame = Gtk.Frame()
        lcd_frame.set_shadow_type(Gtk.ShadowType.IN)
        lcd_frame.set_margin_start(12)
        lcd_frame.set_margin_end(12)
        lcd_frame.set_margin_top(12)
        lcd_frame.set_margin_bottom(8)
        self.lcd_area = Gtk.DrawingArea()
        self.lcd_area.connect("draw", self._draw_lcd)
        lcd_frame.add(self.lcd_area)
        root.pack_start(lcd_frame, True, True, 0)

        self.ir_label = Gtk.Label()
        self.ir_label.set_xalign(0.0)
        self.ir_label.set_selectable(True)
        self.ir_label.set_margin_start(12)
        self.ir_label.set_margin_end(12)
        self.ir_label.set_margin_bottom(6)
        root.pack_start(self.ir_label, False, False, 0)

        key_scroller = Gtk.ScrolledWindow()
        key_scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        key_scroller.set_shadow_type(Gtk.ShadowType.NONE)
        key_scroller.set_margin_start(8)
        key_scroller.set_margin_end(8)
        key_scroller.set_margin_bottom(8)
        key_rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        key_rows.set_halign(Gtk.Align.CENTER)
        key_scroller.add(key_rows)
        # One common natural/minimum size for all 16 keys; five-letter labels
        # in the lower row determine the minimum readable width.
        self._virtual_key_size_group = Gtk.SizeGroup.new(Gtk.SizeGroupMode.HORIZONTAL)
        key_commands = self._virtual_keys()
        for row_keys in (key_commands[:8], key_commands[8:]):
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            row.set_halign(Gtk.Align.CENTER)
            key_rows.pack_start(row, False, False, 0)
            for label, command in row_keys:
                button = Gtk.Button(label=label)
                button.set_size_request(72, 34)
                self._virtual_key_size_group.add_widget(button)
                button.set_can_focus(False)
                button.connect("clicked", self._on_virtual_key, command)
                row.pack_start(button, False, False, 0)
        root.pack_start(key_scroller, False, False, 0)

        self.status = Gtk.Label(label="Frontend ready; emulator bridge not yet connected")
        self.status.set_xalign(0.0)
        self.status.set_margin_start(10)
        self.status.set_margin_end(10)
        self.status.set_margin_bottom(6)
        root.pack_start(self.status, False, False, 0)

        self._set_scale(1.0)

    def _build_menu_bar(self) -> Gtk.MenuBar:
        bar = Gtk.MenuBar()

        file_menu = Gtk.Menu()
        file_root = Gtk.MenuItem(label="Archivo")
        file_root.set_submenu(file_menu)
        bar.append(file_root)
        self._menu_item(file_menu, "Abrir ROM…", self._choose_firmware)
        self._menu_item(file_menu, "Abrir DictROM…", self._choose_dictrom)
        file_menu.append(Gtk.SeparatorMenuItem())
        bootstrap_menu = Gtk.Menu()
        bootstrap_root = Gtk.MenuItem(label="Bootstrap")
        bootstrap_root.set_submenu(bootstrap_menu)
        file_menu.append(bootstrap_root)
        self._menu_item(bootstrap_menu, "Abrir ROM payload…", self._choose_bootstrap)
        self._menu_item(bootstrap_menu, "Ninguno (arranque normal)", self._clear_bootstrap)
        file_menu.append(Gtk.SeparatorMenuItem())
        self._menu_item(file_menu, "Captura de pantalla…", self._save_screenshot)
        self.record_start_item = self._menu_item(file_menu, "Iniciar grabación", self._start_recording)
        self.record_stop_item = self._menu_item(file_menu, "Detener y guardar…", self._stop_recording)
        self.record_stop_item.set_sensitive(False)
        file_menu.append(Gtk.SeparatorMenuItem())
        self._menu_item(file_menu, "Salir", lambda *_: self.close())

        machine_menu = Gtk.Menu()
        machine_root = Gtk.MenuItem(label="Máquina")
        machine_root.set_submenu(machine_menu)
        bar.append(machine_root)
        self._menu_item(machine_menu, "Reiniciar AlphaSmart", self._reset_machine)
        machine_menu.append(Gtk.SeparatorMenuItem())
        self.pc_item = self._check_item(machine_menu, "PC conectado", self._toggle_pc)
        self.printer_item = self._check_item(machine_menu, "Impresora conectada", self._toggle_printer)
        self.ir_item = self._check_item(machine_menu, "Infrarrojo activo", self._toggle_ir)

        view_menu = Gtk.Menu()
        view_root = Gtk.MenuItem(label="Ver")
        view_root.set_submenu(view_menu)
        bar.append(view_root)
        scale_group = None
        self._scale_menu_items = {}
        for label, scale in (("100 %", 1.0), ("200 %", 2.0), ("300 %", 3.0)):
            item = Gtk.RadioMenuItem.new_with_label(scale_group, label)
            scale_group = item.get_group()
            item.connect("toggled", self._on_scale_selected, scale)
            self._scale_menu_items[scale] = item
            if scale == 1.0:
                item.set_active(True)
            view_menu.append(item)
        view_menu.append(Gtk.SeparatorMenuItem())
        full = Gtk.CheckMenuItem(label="Pantalla completa")
        full.connect("toggled", self._toggle_fullscreen)
        view_menu.append(full)

        config_menu = Gtk.Menu()
        config_root = Gtk.MenuItem(label="Configuración")
        config_root.set_submenu(config_menu)
        bar.append(config_root)
        self._menu_item(config_menu, "Mostrar rutas de trabajo", self._show_paths)

        help_menu = Gtk.Menu()
        help_root = Gtk.MenuItem(label="Ayuda")
        help_root.set_submenu(help_menu)
        bar.append(help_root)
        self._menu_item(help_menu, "Atajos de teclado…", self._show_shortcuts)
        help_menu.append(Gtk.SeparatorMenuItem())
        self._menu_item(help_menu, "About AS2K Emulator", self._show_about)

        return bar

    @staticmethod
    def _virtual_keys():
        return [
            *[(f"F{i}", f"KEY F{i}") for i in range(1, 9)],
            ("Print", "KEY PRINT"), ("Spell", "KEY SPELL"),
            ("Find", "KEY FIND"), ("Clear", "KEY CLEAR"),
            ("Home", "KEY HOME"), ("End", "KEY END"),
            ("Enter", "KEY ENTER"), ("Send", "KEY SEND"),
        ]

    @staticmethod
    def _menu_item(menu: Gtk.Menu, label: str, callback):
        item = Gtk.MenuItem(label=label)
        item.connect("activate", callback)
        menu.append(item)
        return item

    @staticmethod
    def _check_item(menu: Gtk.Menu, label: str, callback):
        item = Gtk.CheckMenuItem(label=label)
        item.connect("toggled", callback)
        menu.append(item)
        return item

    def _clear_lcd(self) -> None:
        r, g, b = LCD_BG
        self.lcd_pixbuf.fill((r << 24) | (g << 16) | (b << 8) | 0xFF)

    def _draw_lcd(self, widget: Gtk.DrawingArea, cr) -> bool:
        alloc = widget.get_allocation()
        # Window/GTK layout expands Gtk.DrawingArea independently of the
        # set_size_request minimum. Never derive normal zoom from allocation:
        # that made all three radio-menu percentages render identically.
        available = min(alloc.width / LCD_WIDTH, alloc.height / LCD_HEIGHT)
        target = available if self._lcd_fullscreen else self.ui_scale
        scale = max(0.01, min(target, available))
        width = LCD_WIDTH * scale
        height = LCD_HEIGHT * scale
        x = (alloc.width - width) / 2.0
        y = (alloc.height - height) / 2.0

        cr.save()
        cr.translate(x, y)
        cr.scale(scale, scale)
        Gdk.cairo_set_source_pixbuf(cr, self.lcd_pixbuf, 0, 0)
        cr.get_source().set_filter(0)
        cr.paint()
        cr.restore()
        return False

    def _set_scale(self, scale: float) -> None:
        if scale not in (1.0, 2.0, 3.0):
            raise ValueError("Escala LCD no admitida")
        self.ui_scale = scale
        self.lcd_area.set_size_request(int(LCD_WIDTH * scale), int(LCD_HEIGHT * scale))
        self.lcd_area.queue_draw()
        self.queue_resize()

    def _on_scale_selected(self, item: Gtk.RadioMenuItem, scale: float) -> None:
        # Gtk.RadioMenuItem may emit toggled while the menu is constructed,
        # before the DrawingArea is attached to the window.
        if item.get_active() and hasattr(self, "lcd_area"):
            self._set_scale(scale)

    def _toggle_fullscreen(self, item: Gtk.CheckMenuItem) -> None:
        self._lcd_fullscreen = item.get_active()
        if self._lcd_fullscreen:
            self.fullscreen()
        else:
            self.unfullscreen()
        self.lcd_area.queue_draw()

    def _update_header(self) -> None:
        prefix = "AS2K Emulator"
        if self.workbench:
            prefix += f" [WORKBENCH] — {self.payload_name}"
        states = (
            f"PC: {'ON' if self.pc_connected else 'OFF'}",
            f"IR: {'TX' if self.ir_mode else ('ON' if self.ir_enabled else 'OFF')}",
            f"PRN: {'ON' if self.printer_connected else 'OFF'}",
        )
        rec = " | REC" if self.recording else ""
        self.header.set_text(prefix + " — " + " | ".join(states) + rec)

    def _update_ir_line(self, text: str) -> None:
        self.ir_label.set_text(text)

    def _send_control(self, command: str) -> bool:
        try:
            with self.control_file.open("a", encoding="utf-8") as stream:
                stream.write(command + "\n")
            self.status.set_text(command)
            return True
        except OSError as exc:
            self.status.set_text(f"No se pudo enviar al backend: {exc}")
            return False

    def _poll_events(self) -> bool:
        try:
            size = self.event_file.stat().st_size
            if size < self.event_offset:
                self.event_offset = 0
            if size == self.event_offset:
                return True
            with self.event_file.open("r", encoding="utf-8", errors="replace") as stream:
                stream.seek(self.event_offset)
                chunk = stream.read()
                self.event_offset = stream.tell()
        except OSError:
            return True

        for line in chunk.splitlines():
            self._handle_event(line)
        return True

    def _handle_event(self, line: str) -> None:
        if not line:
            return
        parts = line.split("\t")
        kind = parts[0]
        if kind == "STATUS" and len(parts) >= 2:
            message = parts[1]
            self.status.set_text(message)
            return
        if kind == "BOOT_ACK" and len(parts) == 3:
            request, result = parts[1], parts[2]
            if request != self.pending_boot_request:
                return
            if result == "ACTIVE" and self.pending_payload_path is not None:
                self.payload_path = self.pending_payload_path
                self.payload_name = "EXTERNAL"
            elif result == "STOCK" and self.pending_boot_clear:
                self.payload_name = "STOCK"
                self.payload_path = None
            elif result != "INVALID":
                return
            self.pending_payload_path = None
            self.pending_boot_clear = False
            self.pending_boot_request = None
            self._update_header()
            return
        if kind == "SEND_READY" and len(parts) >= 2:
            path = Path(parts[1])
            try:
                data = path.read_bytes()
                path.unlink(missing_ok=True)
            except OSError as exc:
                self._error("No se pudo leer la captura Send", str(exc))
                return
            if data:
                self.send_capture[:] = data
                self._save_send_capture()
            return
        if kind == "PRINT_READY" and len(parts) >= 2:
            self._save_print_capture(Path(parts[1]))
            return
        if kind == "IR_BYTES" and len(parts) >= 3:
            try:
                data = bytes.fromhex(parts[2])
            except ValueError:
                return
            self.receive_ir_bytes(data, parts[1])
            return
        if kind == "IR_DONE":
            self.finish_ir_transfer()
            return

    def _poll_frame_file(self) -> bool:
        try:
            st = self.frame_file.stat()
            if st.st_mtime_ns == self.frame_mtime_ns or st.st_size != LCD_WIDTH * LCD_HEIGHT:
                return True
            raw = self.frame_file.read_bytes()
        except OSError:
            return True

        self.frame_mtime_ns = st.st_mtime_ns
        pixels = self.lcd_pixbuf.get_pixels()
        stride = self.lcd_pixbuf.get_rowstride()
        bg = LCD_BG
        fg = LCD_FG
        try:
            for y in range(LCD_HEIGHT):
                dst = y * stride
                src = y * LCD_WIDTH
                for x in range(LCD_WIDTH):
                    color = fg if raw[src + x] else bg
                    p = dst + 3 * x
                    pixels[p] = color[0]
                    pixels[p + 1] = color[1]
                    pixels[p + 2] = color[2]
        except TypeError:
            data = bytearray(stride * LCD_HEIGHT)
            for y in range(LCD_HEIGHT):
                dst = y * stride
                src = y * LCD_WIDTH
                for x in range(LCD_WIDTH):
                    color = fg if raw[src + x] else bg
                    p = dst + 3 * x
                    data[p:p + 3] = bytes(color)
            self.lcd_pixbuf = GdkPixbuf.Pixbuf.new_from_bytes(
                GLib.Bytes.new(bytes(data)), GdkPixbuf.Colorspace.RGB,
                False, 8, LCD_WIDTH, LCD_HEIGHT, stride
            )
        self.lcd_area.queue_draw()
        return True

    def receive_send_text(self, data: bytes) -> None:
        self.send_capture.extend(data)

    def receive_ir_bytes(self, data: bytes, mode: str = "TX") -> None:
        if not data:
            return
        self.ir_mode = mode.upper()
        self.ir_total += len(data)
        self.ir_tail.extend(data)
        if len(self.ir_tail) > IR_VISIBLE_BYTES:
            del self.ir_tail[:-IR_VISIBLE_BYTES]
        hex_tail = " ".join(f"{b:02X}" for b in self.ir_tail)
        self._update_ir_line(f"IR {self.ir_mode}: … {hex_tail} — {self.ir_total} bytes")
        self._update_header()

    def finish_ir_transfer(self) -> None:
        mode = self.ir_mode or "TX"
        self._update_ir_line(f"IR: Transmission complete — {mode} — {self.ir_total} bytes")
        self.ir_mode = ""
        self._update_header()

    def _on_virtual_key(self, _button: Gtk.Button, command: str) -> None:
        self._send_control(command)

    def _reset_machine(self, *_args) -> None:
        self._send_control("MACHINE RESET")

    def _toggle_pc(self, item: Gtk.CheckMenuItem) -> None:
        self.pc_connected = item.get_active()
        if self.pc_connected and self.printer_connected:
            self.printer_item.set_active(False)
        self._send_control(f"PC {'ON' if self.pc_connected else 'OFF'}")
        self._update_header()
        # A completed capture is published asynchronously by the core as
        # SEND_READY after the physical-port decoder closes the PC session.

    def _toggle_printer(self, item: Gtk.CheckMenuItem) -> None:
        self.printer_connected = item.get_active()
        if self.printer_connected and self.pc_connected:
            self.pc_item.set_active(False)
        self._send_control(f"PRINTER {'ON' if self.printer_connected else 'OFF'}")
        self._update_header()

    def _toggle_ir(self, item: Gtk.CheckMenuItem) -> None:
        self.ir_enabled = item.get_active()
        self._send_control(f"IR {'ON' if self.ir_enabled else 'OFF'}")
        if self.ir_enabled:
            self._update_ir_line("IR: Ready")
        else:
            self.ir_mode = ""
            self.ir_total = 0
            self.ir_tail.clear()
            self._update_ir_line("IR: OFF")
        self._update_header()

    def _choose_file(self, title: str) -> Optional[Path]:
        dialog = Gtk.FileChooserDialog(
            title=title, transient_for=self, action=Gtk.FileChooserAction.OPEN
        )
        dialog.add_buttons(
            Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL,
            Gtk.STOCK_OPEN, Gtk.ResponseType.OK,
        )
        result = None
        if dialog.run() == Gtk.ResponseType.OK:
            result = Path(dialog.get_filename())
        dialog.destroy()
        return result

    def _choose_firmware(self, *_args) -> None:
        path = self._choose_file("Seleccionar ROM de AlphaSmart 2000")
        if not path:
            return
        if self.pending_payload_path is not None or self.pending_boot_clear:
            self._error("Cambio en curso", "Espere la confirmación del núcleo")
            return
        if self._send_control(f"FIRMWARE {path}"):
            self.firmware_path = path
            self._clear_bootstrap()

    def _choose_dictrom(self, *_args) -> None:
        path = self._choose_file("Seleccionar DictROM")
        if path:
            self.dictrom_path = path
            self._send_control(f"DICTROM {path}")
            self.status.set_text("DictROM seleccionada; use Máquina → Reiniciar AlphaSmart")

    def _choose_bootstrap(self, *_args) -> None:
        path = self._choose_file("Seleccionar ROM payload (bootstrap)")
        if not path:
            return
        try:
            size = path.stat().st_size
            if not 1 <= size <= 192 or not path.is_file():
                raise ValueError("El bootstrap inicial debe contener entre 1 y 192 bytes")
            with path.open("rb") as stream:
                if len(stream.read(193)) != size:
                    raise ValueError("No se pudo leer el bootstrap completo")
        except (OSError, ValueError) as exc:
            self._error("ROM payload no válida", str(exc))
            return
        if self.pending_payload_path is not None or self.pending_boot_clear:
            self._error("Carga en curso", "Espere la respuesta del núcleo antes de seleccionar otro payload")
            return
        self.boot_request_number += 1
        request = str(self.boot_request_number)
        if self._send_control(f"BOOTSTRAP_FILE REQ:{request} {path}"):
            self.pending_boot_request = request
            self.pending_payload_path = path
            self.status.set_text("ROM payload enviada; esperando confirmación del núcleo")

    def _clear_bootstrap(self, *_args) -> None:
        if self.pending_payload_path is not None or self.pending_boot_clear:
            self._error("Cambio en curso", "Espere la confirmación del núcleo")
            return
        self.boot_request_number += 1
        request = str(self.boot_request_number)
        if self._send_control(f"BOOTSTRAP CLEAR {request}"):
            self.pending_boot_request = request
            self.pending_boot_clear = True
            self.status.set_text("Arranque normal solicitado; esperando confirmación del núcleo")

    def _save_dialog(self, title: str, default_name: str) -> Optional[Path]:
        dialog = Gtk.FileChooserDialog(
            title=title, transient_for=self, action=Gtk.FileChooserAction.SAVE
        )
        dialog.set_do_overwrite_confirmation(True)
        dialog.set_current_name(default_name)
        dialog.add_buttons(
            Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL,
            Gtk.STOCK_SAVE, Gtk.ResponseType.OK,
        )
        result = None
        if dialog.run() == Gtk.ResponseType.OK:
            result = Path(dialog.get_filename())
        dialog.destroy()
        return result

    def _save_screenshot(self, *_args) -> None:
        path = self._save_dialog("Guardar captura de pantalla", "as2k-screen.png")
        if not path:
            return
        if path.suffix.lower() != ".png":
            path = path.with_suffix(".png")
        try:
            self.lcd_pixbuf.savev(str(path), "png", [], [])
            self.status.set_text(f"Captura guardada: {path}")
        except GLib.Error as exc:
            self._error("No se pudo guardar la captura", str(exc))

    def _rgb_bytes(self) -> bytes:
        raw = bytes(self.lcd_pixbuf.get_pixels())
        stride = self.lcd_pixbuf.get_rowstride()
        row = LCD_WIDTH * 3
        if stride == row:
            return raw[:row * LCD_HEIGHT]
        return b"".join(raw[y * stride:y * stride + row] for y in range(LCD_HEIGHT))

    def _start_recording(self, *_args) -> None:
        if self.recording:
            return
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            self._error("FFmpeg no está disponible", "Instale FFmpeg para grabar MP4/H.264.")
            return

        fd, tmp_name = tempfile.mkstemp(prefix="as2k-record-", suffix=".mp4")
        os.close(fd)
        self.video_tmp = Path(tmp_name)
        command = [
            ffmpeg, "-loglevel", "error", "-y",
            "-f", "rawvideo", "-pixel_format", "rgb24",
            "-video_size", f"{LCD_WIDTH}x{LCD_HEIGHT}",
            "-framerate", str(VIDEO_FPS), "-i", "-",
            "-an", "-vf", f"scale={LCD_WIDTH * VIDEO_SCALE}:{LCD_HEIGHT * VIDEO_SCALE}:flags=neighbor",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            str(self.video_tmp),
        ]
        try:
            self.video_process = subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE
            )
        except OSError as exc:
            self._error("No se pudo iniciar FFmpeg", str(exc))
            self.video_process = None
            self.video_tmp.unlink(missing_ok=True)
            self.video_tmp = None
            return

        self.recording = True
        self.record_start_item.set_sensitive(False)
        self.record_stop_item.set_sensitive(True)
        self.video_timer = GLib.timeout_add(int(1000 / VIDEO_FPS), self._write_video_frame)
        self._update_header()
        self.status.set_text("Grabación MP4 iniciada")

    def _write_video_frame(self) -> bool:
        if not self.recording or not self.video_process or not self.video_process.stdin:
            return False
        try:
            self.video_process.stdin.write(self._rgb_bytes())
            self.video_process.stdin.flush()
            return True
        except (BrokenPipeError, OSError):
            self.status.set_text("FFmpeg terminó inesperadamente")
            return False

    def _finalize_recording(self) -> bool:
        if not self.recording:
            return False
        if self.video_timer:
            GLib.source_remove(self.video_timer)
            self.video_timer = 0
        self.recording = False
        self.record_start_item.set_sensitive(True)
        self.record_stop_item.set_sensitive(False)
        self._update_header()

        proc = self.video_process
        self.video_process = None
        if proc and proc.stdin:
            try:
                proc.stdin.close()
            except OSError:
                pass
        if proc:
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.terminate()
                proc.wait(timeout=2)
            if proc.returncode:
                err = b""
                if proc.stderr:
                    err = proc.stderr.read()[-2000:]
                self._error("FFmpeg no pudo finalizar el video", err.decode("utf-8", "replace"))
                return False
        return True

    def _stop_recording(self, *_args) -> None:
        if not self.recording:
            return
        if not self._finalize_recording() or not self.video_tmp:
            return
        path = self._save_dialog("Guardar video", "as2k-lcd.mp4")
        if not path:
            self.video_tmp.unlink(missing_ok=True)
            self.video_tmp = None
            self.status.set_text("Grabación descartada")
            return
        if path.suffix.lower() != ".mp4":
            path = path.with_suffix(".mp4")
        try:
            shutil.move(str(self.video_tmp), str(path))
            self.status.set_text(f"Video guardado: {path}")
        except OSError as exc:
            self._error("No se pudo guardar el video", str(exc))
        finally:
            if self.video_tmp and self.video_tmp.exists():
                self.video_tmp.unlink(missing_ok=True)
            self.video_tmp = None

    def _save_print_capture(self, raw_path: Path) -> None:
        if not raw_path.is_file():
            self._error("No se pudo leer el trabajo de impresión", str(raw_path))
            return

        path = self._save_dialog("Guardar impresión", "alphasmart-print.pdf")
        if not path:
            raw_path.unlink(missing_ok=True)
            self.status.set_text("Impresión descartada")
            return
        if path.suffix.lower() != ".pdf":
            path = path.with_suffix(".pdf")

        helper = Path(__file__).with_name("as2k_pcl_to_pdf.py")
        try:
            result = subprocess.run(
                [sys.executable, str(helper), str(raw_path), str(path)],
                capture_output=True, text=True, timeout=25, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self._error("No se pudo convertir la impresión a PDF", str(exc))
            return

        if result.returncode:
            detail = (result.stderr or result.stdout or "Conversión CUPS rechazada").strip()
            self._error("No se pudo convertir la impresión a PDF", detail[-1600:])
            self.status.set_text(f"PCL conservado para diagnóstico: {raw_path}")
            return

        raw_path.unlink(missing_ok=True)
        self.status.set_text(f"PDF guardado: {path}")

    def _save_send_capture(self) -> None:
        path = self._save_dialog("Guardar captura Send", "alphasmart-send.txt")
        if path:
            if path.suffix.lower() != ".txt":
                path = path.with_suffix(".txt")
            try:
                path.write_bytes(bytes(self.send_capture))
                self.status.set_text(f"Send guardado: {path}")
            except OSError as exc:
                self._error("No se pudo guardar Send", str(exc))
        self.send_capture.clear()

    def _show_paths(self, *_args) -> None:
        message = (
            f"Control queue:\n{self.control_file}\n\n"
            f"Event queue:\n{self.event_file}\n\n"
            f"LCD frame:\n{self.frame_file}\n\n"
            "Framebuffer esperado: 240×36 bytes, un byte por píxel (0/1)."
        )
        dialog = Gtk.MessageDialog(
            transient_for=self, modal=True, message_type=Gtk.MessageType.INFO,
            buttons=Gtk.ButtonsType.OK, text="Rutas de AS2K Emulator"
        )
        dialog.format_secondary_text(message)
        dialog.run()
        dialog.destroy()

    def _show_shortcuts(self, *_args) -> None:
        shortcuts_path = Path(__file__).with_name("alphasmart_2000_shortcuts.txt")
        try:
            text = shortcuts_path.read_text(encoding="utf-8")
        except OSError as exc:
            self._error("No se pudo abrir la ayuda de atajos", str(exc))
            return

        window = Gtk.Window(title="AS2K Emulator — Atajos de teclado")
        window.set_transient_for(self)
        window.set_default_size(720, 560)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_border_width(10)
        window.add(box)

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        view = Gtk.TextView()
        view.set_editable(False)
        view.set_cursor_visible(False)
        view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        view.set_monospace(True)
        view.get_buffer().set_text(text)
        scroller.add(view)
        box.pack_start(scroller, True, True, 0)

        close = Gtk.Button(label="Cerrar")
        close.connect("clicked", lambda *_: window.destroy())
        box.pack_start(close, False, False, 0)
        window.show_all()

    def _show_about(self, *_args) -> None:
        dialog = Gtk.AboutDialog(transient_for=self, modal=True)
        dialog.set_program_name("AS2K Emulator")
        dialog.set_version("1.0")
        dialog.set_comments("An emulator of the AlphaSmart 2000, built on MAME with a GTK window and menus.\n"
                            "ROMs and firmware are not included and must be supplied by the user.\n"
                            "AlphaSmart is a trademark of its owner. This project is not affiliated with or "
                            "endorsed by them.")
        dialog.set_copyright("Copyright (C) 2026 Samuel Corona")
        dialog.set_license_type(Gtk.License.GPL_2_0)
        dialog.set_website("https://samuelcorona.ing")
        dialog.set_website_label("samuelcorona.ing")
        dialog.set_authors(["Samuel Corona"])
        dialog.run()
        dialog.destroy()

    def _error(self, title: str, detail: str) -> None:
        dialog = Gtk.MessageDialog(
            transient_for=self, modal=True, message_type=Gtk.MessageType.ERROR,
            buttons=Gtk.ButtonsType.OK, text=title,
        )
        if detail:
            dialog.format_secondary_text(detail)
        dialog.run()
        dialog.destroy()

    def _on_delete_event(self, *_args) -> bool:
        if not self.recording:
            return False
        dialog = Gtk.MessageDialog(
            transient_for=self, modal=True, message_type=Gtk.MessageType.QUESTION,
            buttons=Gtk.ButtonsType.NONE,
            text="Hay una grabación en curso",
        )
        dialog.add_button("Cancelar salida", Gtk.ResponseType.CANCEL)
        dialog.add_button("Descartar", Gtk.ResponseType.REJECT)
        dialog.add_button("Guardar…", Gtk.ResponseType.ACCEPT)
        response = dialog.run()
        dialog.destroy()
        if response == Gtk.ResponseType.CANCEL:
            return True
        if response == Gtk.ResponseType.ACCEPT:
            self._stop_recording()
            return self.recording
        self._finalize_recording()
        if self.video_tmp:
            self.video_tmp.unlink(missing_ok=True)
            self.video_tmp = None
        return False


class AS2KApplication(Gtk.Application):
    def __init__(self) -> None:
        super().__init__(application_id="com.customretrostuff.as2k")

    def do_activate(self) -> None:
        window = self.props.active_window
        if not window:
            window = AS2KWindow(self)
        window.show_all()
        window.present()


def main(argv=None) -> int:
    app = AS2KApplication()
    return app.run(argv or sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())
