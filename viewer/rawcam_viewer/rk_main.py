"""Adapter from the original Rawcam controls to the RK3576 TCP bridge."""
import json
import time
from .rk_overlay import DiagnosticsOverlay
from PySide6.QtCore import Qt, QObject, Signal, QTimer, QSignalBlocker
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout, QLabel, QLineEdit,
    QMenu, QPushButton,
)
from .app import MainWindow
from .protocol import FrameHeader, FramePacket, PixelFormat, FLAG_LOSSLESS, FLAG_PREVIEW
from .rk_link import BOARD, SENSORS, Link, sony


PRESETS = {"hevc4": (2160,12), "hevcHQ": (2160,30), "hevc2": (1080,5), "hevc1": (540,1.5)}


IMX462_RATES = {"best": 50, "balanced": 5}


def modes(cam):
    if not sony(cam):
        return [*IMX462_RATES, "raw8", "lossless"]
    return [key for key, (h, _) in PRESETS.items() if h <= SENSORS[cam][1]]+["h264","lossless"]


class Controller(QObject):
    sensor_received = Signal(dict)
    error_occurred = Signal(str)

    def __init__(self, window):
        super().__init__(window)
        self.ui = window
        self.connected = False
        self.link = Link(self)
        self.link.reply.connect(window.receive)
        self.link.lost.connect(window.failed)
        self.queue = []
        self.target = 43.7
        self.mode = "balanced"
        self.timer = QTimer(self, interval=10)
        self.timer.timeout.connect(self.pump)

    def close(self):
        self.connected = False
        self.timer.stop()
        self.queue.clear()
        self.link.close()

    def enqueue(self, msg, sync_inputs=False):
        w = self.ui
        c = w.cam
        op = msg["cmd"]
        if op in ("set_fps","set_sensor_control","get_sensor_controls") and not sony(c):
            return
        if op == "set_exposure":
            us = msg["exposure_us"]
            cmd = f"timing {us} {self.target}" if sony(c) else f"exposure {c} {us}"
        elif op == "set_fps":
            self.target = float(msg["target_fps"])
            cmd = f"timing {round(w.exp_ms_spin.value()*1000)} {self.target}"
        elif op == "set_gain":
            cmd = f'gain {c} {msg["gain_db"]:.1f}'
        elif op == "get_sensor_controls":
            cmd = "sensor"
        elif op == "set_sensor_control":
            cmd = f'set585 {msg["name"]} {msg["value"]}'
        elif op == "set_stream_mode":
            self.mode = msg["mode"]
            w.update_bitrate()
            return
        elif op == "reset_camera":
            cmd = f"restart {c}"
        else:
            return
        if op == "set_exposure" and not sony(c):
            self.queue[:] = [q for q in self.queue if not q.startswith(f"exposure {c} ")]
        if cmd.split()[0] in ("timing","set585","sensor"):
            cmd += f" {c}"
        self.queue.append(cmd)

    def pump(self):
        if not self.connected:
            return
        w = self.ui
        if not self.link.pending:
            if self.queue:
                self.link.ask(self.queue.pop(0))
            elif time.monotonic() >= w.poll_at:
                self.link.ask("status all")
        command = None
        if w.online and not (w._showing_still or w.taking):
            if self.mode in IMX462_RATES:
                command = f"hevc {w.cam} 1080 {IMX462_RATES[self.mode]*1000}"
            elif self.mode == "raw8":
                command = f"raw8 {w.cam}"
            elif self.mode in PRESETS:
                height = PRESETS[self.mode][0]
                command = f"hevc {w.cam} {height} {round(w.bitrate.value()*1000)}"
            elif self.mode == "lossless":
                command = f"raw {w.cam}"
            else:
                command = f"view {w.cam} 0-{(1 << SENSORS[w.cam][2])-1}"
        show = w.diagnostics.isChecked() and bool(command)
        w.overlay.setVisible(show)
        self.link.stream(command, show)


class RKMain(MainWindow):
    def __init__(self, connect=False):
        super().__init__()
        self.overlay = DiagnosticsOverlay(self.canvas)
        self.diagnostics.toggled.connect(self.reset_overlay)
        self.cam = "csi0"
        self.rk = self._ctrl = Controller(self)
        self.rk.sensor_received.connect(self._on_sensor_controls_received)
        self.host_edit.setText(self._settings.value("rk3576/address", BOARD).rsplit("@",1)[-1])
        for spin in [self.ctrl_port_spin,self.stream_port_spin]:
            spin.hide()
        for i in range(self.connection_bar.count()):
            w = self.connection_bar.itemAt(i).widget()
            if w and hasattr(w,"text") and w.text() in ("Ctrl:", "Stream:"):
                w.hide()
        self.online_ports = set()
        self.port_names = {}
        self.port_models = {}
        self.selector = QComboBox()
        self.selector.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.selector.setMinimumContentsLength(12)
        self.selector.addItems([port.upper() for port in SENSORS])
        self.selector.setCurrentIndex(0)
        self.selector.currentIndexChanged.connect(self.switch)
        self.connection_bar.insertWidget(2,self.selector)
        self.dark_btn.setToolTip("Server dark-map capture is unavailable on this backend")
        self.save_btn.setToolTip("Fetch and save lossless RAW via TCP")
        self.bitrate = QDoubleSpinBox(decimals=1, minimum=.5, maximum=50, suffix=" Mbps")
        self.bitrate.setKeyboardTracking(False)
        self.bitrate.setToolTip("H.265 target video bitrate. Preview only.")
        self.connection_bar.insertWidget(3,self.bitrate)
        self.remote_display = QPushButton("远程显示")
        self.remote_display.clicked.connect(self.query_displays)
        self.connection_bar.insertWidget(4,self.remote_display)
        from .record_dialog import RecordDialog
        self.record_btn = QPushButton("RAW 录制")
        self.recorder = RecordDialog(self)
        self.record_btn.clicked.connect(self.recorder.present)
        self.connection_bar.insertWidget(5,self.record_btn)
        self.names_btn = QPushButton("通道昵称")
        self.names_btn.clicked.connect(self.query_port_names)
        self.connection_bar.insertWidget(6, self.names_btn)
        self._populate_stream_modes(modes(self.cam),self.rk.mode)
        self.stream_mode_combo.currentIndexChanged.connect(self.choose_profile)
        self.update_bitrate()
        for widget in (self.apply_fmt_btn,self.bit_depth_combo,self.roi_preset_combo,
                       self.roi_x_spin,self.roi_y_spin,self.roi_w_spin,self.roi_h_spin):
            widget.setEnabled(False)
            widget.setToolTip("RK3576 fixed capture format")
        self.exp_ms_spin.setKeyboardTracking(False)
        self.exp_slider.sliderReleased.connect(self.finish_exposure_drag)
        self.gain_spin.setKeyboardTracking(False)
        self.fps_spin.setKeyboardTracking(False)
        self.capture_fps_lbl = QLabel()
        self.fps_form.addRow("实测采集帧率", self.capture_fps_lbl)
        self.reset_session()
        if connect:
            QTimer.singleShot(0,self._connect)

    def _send_exposure(self):
        # Avoid repeated stream restarts during a single VEYE slider drag.
        if not sony(self.cam) and self.exp_slider.isSliderDown():
            return
        super()._send_exposure()

    def finish_exposure_drag(self):
        if not sony(self.cam):
            self._exp_timer.start()

    def reset_overlay(self):
        self.overlay.hide()
        self.overlay.reset()
        self.profile_due = 0

    def port_label(self, port):
        name = self.port_names.get(port)
        return f"{port.upper()} · {name}" if name else port.upper()

    def update_port_names(self, names):
        self.port_names = names
        for i, port in enumerate(SENSORS):
            model = self.port_models.get(port) or "离线"
            label = self.port_label(port)
            self.selector.setItemText(i, label if port in names else f"{label} {model}")
            self.selector.setItemData(i, f"{label} · {model}", Qt.ItemDataRole.ToolTipRole)
        current = self.selector.currentIndex()
        self.selector.setToolTip(self.selector.itemData(current, Qt.ItemDataRole.ToolTipRole) or "")
        self.recorder.update_port_labels()

    def query_port_names(self):
        if self.rk.connected:
            if "port names" not in self.rk.queue:
                self.rk.queue.append("port names")
        else:
            self.status_lbl.setText("请先连接 RK3576")

    def edit_port_names(self, names):
        dialog = QDialog(self)
        dialog.setWindowTitle("通道昵称")
        layout = QFormLayout(dialog)
        fields = {}
        for port in SENSORS:
            field = QLineEdit(names.get(port, ""))
            field.setMaxLength(32)
            field.setMinimumWidth(240)
            field.setPlaceholderText("留空使用接口编号")
            layout.addRow(port.upper(), field)
            fields[port] = field
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("保存到板端")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addRow(buttons)
        if dialog.exec() and self.rk.connected:
            changes = {
                port: field.text().strip()
                for port, field in fields.items()
                if field.text().strip() != names.get(port, "")
            }
            if changes:
                self.rk.queue.append("port names " + json.dumps(changes, ensure_ascii=False))

    def query_displays(self):
        if self.rk.connected:
            if "display outputs" not in self.rk.queue:
                self.rk.queue.append("display outputs")
        else:
            self.status_lbl.setText("请先连接 RK3576")

    def display_menu(self, outputs):
        menu = QMenu(self)
        if not outputs:
            menu.addAction("没有已启用的屏幕").setEnabled(False)
        for output in outputs:
            sub = menu.addMenu(output)
            for name, layout in (("当前相机", self.cam), ("三分屏", "split"),
                                 ("双 462", "pair"), ("关闭", "off")):
                action = sub.addAction(name)
                action.setEnabled(self.rk.connected)
                action.setData(f"display {output} {layout}")
        choice = menu.exec(self.remote_display.mapToGlobal(self.remote_display.rect().bottomLeft()))
        if choice and choice.data():
            self.rk.queue.append(choice.data())

    def choose_profile(self):
        mode = self.stream_mode_combo.currentData()
        if not self._updating_ui and mode in modes(self.cam) and self.rk.mode!=mode:
            self.rk.mode = mode
            self.update_bitrate()

    def update_bitrate(self):
        self.bitrate.setVisible(sony(self.cam))
        self.bitrate.setEnabled(self.rk.mode in PRESETS)
        self.stream_mode_combo.setToolTip(
            "" if sony(self.cam) else
            "H.265 硬编码 · Best 50 Mbps / Balanced 5 Mbps（固定目标码率）\n"
            "8-bit 直传高 8 位，舍弃最低 2 位。10-bit 直传完整 RAW10。"
        )
        self.bitrate.setValue(PRESETS.get(self.rk.mode,(0,1.4))[1])

    def reset_session(self):
        self.reset_overlay()
        adjustable_fps = sony(self.cam)
        self.fps_form.setRowVisible(self.fps_row, adjustable_fps)
        self.fps_form.setRowVisible(self.fps_slider, adjustable_fps)
        self.fps_form.setRowVisible(self.capture_fps_lbl, not adjustable_fps)
        self.fps_clamp_lbl.hide()
        self.capture_fps_lbl.setText("—")
        self.fps_spin.setEnabled(False)
        self.fps_slider.setEnabled(False)
        self.poll_at = 0
        self.sync = True
        self.online = self.saving = self.taking = False
        self.sensor = {}
        self._sensor_caps_sig = None
        self._resume_live_view()
        self.long_shot_btn.setEnabled(False)
        self.save_btn.setEnabled(False)
        self._latest_frame = self._spot_job = None
        for timer in (self._exp_timer,self._gain_timer,self._fps_timer):
            timer.stop()

    def switch(self,index):
        self.cam = list(SENSORS)[index]
        self.selector.setToolTip(self.selector.itemData(index, Qt.ItemDataRole.ToolTipRole) or "")
        if self.rk.mode not in modes(self.cam):
            self.rk.mode = "hevc2" if sony(self.cam) else "balanced"
        self.update_bitrate()
        self._populate_stream_modes(modes(self.cam),self.rk.mode)
        self.reset_session()
        self.rk.queue.clear()
        self._clear_bad_pixel_map()
        if sony(self.cam) and self.rk.connected and self.cam in self.online_ports:
            self.rk.queue.append(f"sensor {self.cam}")

    def _connect(self, **kwargs):
        self.reset_session()
        self.host_combo.setEnabled(False)
        self.status_lbl.setText("Connecting via TCP…")
        self.connect_btn.setText("Disconnect")
        self.rk.link.open(self.host_edit.text().strip())

    def _toggle_connect(self):
        if self.rk.link.proc:
            self._disconnect()
        else:
            self._connect()

    def _disconnect(self):
        self._ctrl_worker = None
        super()._disconnect()
        self.selector.setEnabled(True)
        self.reset_session()
        self.status_lbl.setText("Disconnected")

    def failed(self,msg):
        self._disconnect()
        self.status_lbl.setText(msg)

    def _trigger_long_shot(self):
        if not self.online or self.saving or self.taking:
            return
        self.taking = True
        self.save_btn.setEnabled(False)
        self.selector.setEnabled(False)
        self.long_shot_btn.setEnabled(False)
        self.long_shot_lbl.setText("Integrating…")
        self.rk.queue.append(f"shot {round(self.long_exp_spin.value()*1000)} {self.long_gain_spin.value():.1f} {self.cam}")

    def _save_current_frame(self, **kwargs):
        if self._showing_still:
            return super()._save_current_frame()
        if self.online and not self.saving and not self.taking:
            self.saving = True
            self.selector.setEnabled(False)
            self.save_btn.setEnabled(False)
            self.rk.queue.extend(["status all",f"raw {self.cam}"])

    def status(self, rows):
        c = self.cam
        row = next(r for r in rows if r["camera"]==c)
        self.poll_at = time.monotonic()+1
        self.online = row.get("ok") and bool(row.get("frames"))
        if not self.online:
            self.capture_fps_lbl.setText("—")
            self.status_lbl.setText(row.get("error") or "Waiting for frames")
            return
        is_585 = sony(c)
        width,height,bits = SENSORS[c]
        actual = row.get("exposure_us",0)
        gain = row.get("gain_db",0)
        maximum = 43.65 if is_585 else 120
        fps = self.rk.target if is_585 else maximum
        st = dict(row, platform="rk3576", camera_model="IMX585" if is_585 else "IMX462",
                  width=width, height=height, sensor_width=width,sensor_height=height,
                  bit_depth=bits,available_bit_depths=[bits],sensor_type="mono",
                  target_exposure_us=row.get("target_exposure_us",actual), actual_exposure_us=actual,
                  target_gain_db=gain, actual_gain_db=gain,target_fps=fps,
                  sensor_max_fps=maximum, effective_fps=row.get("effective_fps",min(fps,1e6/max(1,actual))),
                  measured_fps=row["fps"], min_exposure_us=21 if is_585 else 1,
                  max_exposure_us=2000000 if is_585 else 7600000, max_gain_db=72,
                  min_gain_db=self.sensor.get("gain_code",{}).get("min",0)*.3,
                  fps_clamped_by_exposure=is_585 and (row.get("effective_fps",fps)<fps or actual*fps>1001000),
                  stream_mode=self.rk.mode,available_stream_modes=modes(c),
                  camera_recovery="ok")
        with QSignalBlocker(self.fps_spin):
            self.fps_spin.setMaximum(43.7 if is_585 else 120)
        self._apply_status_to_ui(st,self.sync)
        if not is_585:
            measured = row["fps"]
            self.capture_fps_lbl.setText(f"{measured:.1f} fps" if measured > 0 else "—")
        self.sync = False
        self.fps_spin.setEnabled(is_585)
        self.fps_slider.setEnabled(is_585)
        self.long_shot_btn.setText(f"Single Shot ({bits}-bit)")
        self.long_shot_btn.setEnabled(not self.taking and not self.saving)
        self.save_btn.setEnabled(not self.saving and not self.taking)
        self.bad_pixels_btn.setEnabled(True)

    def receive(self,cmd,meta,frame):
        if cmd == "port names" or cmd.startswith("port names "):
            if not meta.get("ok"):
                self.status_lbl.setText(meta.get("error", "无法读取或保存通道昵称"))
                return
            names = meta["port_names"]
            self.update_port_names(names)
            if cmd == "port names":
                self.edit_port_names(names)
            else:
                self.status_lbl.setText("通道昵称已保存到板端")
            return
        if cmd == "display outputs":
            if meta["ok"]:
                self.display_menu(meta["outputs"])
            else:
                self.status_lbl.setText(meta.get("error", "无法读取屏幕列表"))
            return
        if not meta["ok"]:
            error = meta.get("error","Control failed")
            self.status_lbl.setText(error)
            self.rk.error_occurred.emit(error)
            if self.taking:
                self._on_long_shot_failed(error)
            self.saving = self.taking = False
            self.selector.setEnabled(True)
            self.sync = True
            self.long_shot_btn.setEnabled(self.online)
            self.save_btn.setEnabled(True)
            self.poll_at = 0
            return
        if cmd=="status all":
            rows = {r["camera"]:r for r in meta["cameras"]}
            self.online_ports = {p for p, r in rows.items() if r.get("ok") and r.get("frames")}
            self.port_models = {port: row.get("model") for port, row in rows.items() if row.get("ok")}
            self.update_port_names(meta.get("port_names", {}))
            if not self.rk.connected:
                first = next((i for i,p in enumerate(SENSORS) if rows[p].get("ok")),0)
                if not rows[self.cam].get("ok"):
                    with QSignalBlocker(self.selector):
                        self.selector.setCurrentIndex(first)
                self.switch(self.selector.currentIndex())
                self._ctrl_worker = self.rk
                self._remember_host(self.host_edit.text())
                self.rk.connected = True
                self.rk.timer.start()
                self._settings.setValue("rk3576/address",self.host_edit.text())
                if sony(self.cam) and rows[self.cam].get("ok"):
                    self.rk.queue.append(f"sensor {self.cam}")
                self.status_lbl.setText("RK3576 · TCP connected")
            self.status(meta["cameras"])
            return
        if frame is None:
            if "sensor" in meta and sony(self.cam) and meta.get("camera")==self.cam:
                self.sensor = meta["sensor"]
                self.rk.sensor_received.emit(self.sensor)
                if cmd.startswith("set585 vblank ") or cmd.startswith("set585 hblank "):
                    self.rk.target = min(43.7,1e6/((2180+self.sensor["vblank"]["value"])*self.sensor["line_us"]))
            self.sync = self.sync or cmd.startswith(("set585","restart"))
            self.poll_at = 0
            return
        if meta["camera"]!=self.cam:
            return
        raw = meta["codec"]=="u16le"
        pixels = frame[0]
        height,width = pixels.shape
        st = self._last_status
        payload = pixels.tobytes()
        fmt = (PixelFormat.Y12 if meta["bits"]==12 else PixelFormat.Y10) if raw else PixelFormat.Y8_PREVIEW
        header = FrameHeader(b"RAWC",1,fmt,FLAG_LOSSLESS if raw else FLAG_PREVIEW,
            width,height,width*(2 if raw else 1),len(payload),
            round(meta.get("shot_us",st.get("actual_exposure_us",0))),meta["sequence"],meta["timestamp_ns"],
            round(meta.get("shot_gain",st.get("actual_gain_db",0))*10),round(st.get("fps",0)*100),
            meta["bits"] if raw else 8,0,0,0)
        packet = FramePacket(header,payload)
        if cmd.startswith("shot "):
            self.taking = False
            self.selector.setEnabled(True)
            self.save_btn.setEnabled(True)
            self._on_long_shot_done(packet)
        elif self.saving and cmd.startswith("raw ") and "status all" not in self.rk.queue:
            self.selector.setEnabled(True)
            self.saving = False
            self.save_btn.setEnabled(True)
            self._showing_still,self._still_frame = True,packet
            try:
                super()._save_current_frame()
            finally:
                self._showing_still,self._still_frame = False,None
        elif not self._showing_still:
            if self.diagnostics.isChecked() and frame[1] is not None and time.monotonic() >= self.profile_due:
                self.overlay.refresh(meta, st, frame[1:])
                self.profile_due = time.monotonic()+.4
            self._latest_frame = packet
            self._sync_display_range(header.max_value)
            self._display_frame(packet)
            if self._spot_job:
                self._step_spot_auto(packet)
            self._on_stats_updated(meta["rx_fps"],meta["mb_s"],st.get("gaps",0),
                                   self.cam.upper()+(" RAW" if raw else " Y8" if meta["codec"]=="y8" else " MPP H.265" if meta["codec"]=="h265" else " MPP H.264"))
