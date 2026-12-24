"""MYIR RK3576 bench UI. Keep display processing separate from sensor data."""
from __future__ import annotations

import json
import time
from pathlib import Path

import numpy as np
from PIL import Image
from PySide6.QtCore import Qt, QSettings, QTimer, Signal, QPointF
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import (QComboBox, QDoubleSpinBox, QFileDialog,
    QFrame, QGraphicsScene, QGraphicsView, QHBoxLayout, QLabel, QMainWindow,
    QMessageBox, QPushButton, QSizePolicy, QSpinBox, QVBoxLayout, QWidget)
from .rk_link import BOARD, Link, SENSORS, sony, band_stats, detrend

STYLE = """
QWidget { background: #12171e; color: #d7e1ec; font-size: 14px; }
QLabel#muted {color:#97acbf; font-size:13px;}
QLabel#section { color:#81d7cc; font-weight:bold; }
QLabel#name {font-size:19px; font-weight:bold;}
QFrame#panel {background:#1a222c; border:1px solid #2e3947; border-radius:8px;}
QFrame#panel QLabel { background:transparent; }
QPushButton, QComboBox, QLineEdit, QSpinBox, QDoubleSpinBox {
 background:#232e3c; border:1px solid #364659; border-radius:5px; padding:6px 9px; }
QPushButton:hover {background:#304258;}
QPushButton:checked, QPushButton#primary:enabled {background:#72dcc9;color:#092624;font-weight:bold;}
QPushButton:disabled {color:#657888;background:#1b2532;}
QGraphicsView {border:1px solid #283747; background:#080b10;}
QToolTip {color:#e3eaf2; background:#233446;}
"""


def label(text, style="muted"):
    w = QLabel(text)
    w.setObjectName(style)
    return w


def button(title, fn, key=""):
    w = QPushButton(title)
    w.clicked.connect(lambda: fn())
    if key:
        w.setShortcut(key)
    return w


def line(layout, *widgets):
    row = QHBoxLayout()
    row.setSpacing(7)
    for w in widgets:
        if isinstance(w, str):
            w = label(w)
        if w is None:
            row.addStretch()
        else:
            row.addWidget(w)
    layout.addLayout(row)
    return row


class Canvas(QGraphicsView):
    hover = Signal(int, int)

    def __init__(self):
        super().__init__()
        self.setScene(QGraphicsScene(self))
        self.setMouseTracking(True)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setMinimumSize(400, 240)
        self.fit = True
        self.item = self.scene().addPixmap(QPixmap())

    def show_pixels(self, pixels):
        h, w = pixels.shape
        img = QImage(pixels.data, w, h, pixels.strides[0], QImage.Format.Format_Grayscale8)
        changed = self.item.pixmap().size() != img.size()
        self.item.setPixmap(QPixmap.fromImage(img))
        if changed:
            self.setSceneRect(0, 0, w, h)
            self.fit_image()

    def fit_image(self):
        self.fit = True
        self.fitInView(self.item, Qt.AspectRatioMode.KeepAspectRatio)

    def one(self):
        self.fit = False
        self.resetTransform()
        scale = 1/self.devicePixelRatioF()
        self.scale(scale, scale)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if self.fit:
            self.fit_image()

    def wheelEvent(self, e):
        self.fit = False
        step = 1.25 if e.angleDelta().y() > 0 else .8
        if .04 <= self.transform().m11()*step <= 40:
            self.scale(step, step)
        e.accept()

    def mouseMoveEvent(self, e):
        p = self.mapToScene(e.position().toPoint())
        self.hover.emit(int(np.floor(p.x())), int(np.floor(p.y())))
        super().mouseMoveEvent(e)

    def mouseDoubleClickEvent(self, e):
        self.fit_image()


class Trace(QWidget):
    """Show consecutive samples without thinning short-period noise out of existence."""
    def __init__(self, title, unit, color):
        super().__init__()
        self.title, self.unit, self.color = title, unit, QColor(color)
        self.setMinimumHeight(106)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.values = None
        self.residual = True

    def data(self, values, residual):
        self.residual = residual
        self.values = values
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#18212c"))
        w, h = self.width(), self.height()
        p.setPen(self.color)
        p.drawText(12, 20, self.title)
        if self.values is None:
            p.end()
            return
        std, period, magnitude = band_stats(self.values)
        p.setPen(QColor("#cbd8e6"))
        p.drawText(120, 20, f"残差 σ {std:.3f} DN    主峰 {period:.2f} {self.unit}    幅值 {magnitude:.3f} DN")
        values = self.values
        if self.residual:
            start = len(values)//2 - 96
            values = detrend(values)[start:start+192]
            info = f"中心 192 {self.unit}"
        else:
            info = f"全部 {len(values)} {self.unit}"
        middle = (values.max()+values.min())/2
        scale = max(.1, (values.max()-values.min())*.55)
        p.setPen(QColor("#8094a7"))
        p.drawText(12, 43, f"{middle+scale:.2f}")
        p.drawText(12, h-9, f"{middle-scale:.2f}")
        p.drawText(w-117, h-9, info)
        p.setPen(QColor("#324354"))
        p.drawLine(69, h//2+12, w-125, h//2+12)
        p.setPen(QPen(self.color, 1.25))
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        xs = np.linspace(69, w-125, len(values))
        ys = (h+24)/2-(values-middle)/scale*(h-39)/2
        p.drawPolyline(QPolygonF([QPointF(x, y) for x,y in zip(xs,ys)]))
        p.end()


class RKWindow(QMainWindow):
    def __init__(self, connect=False):
        super().__init__()
        self.setWindowTitle("Rawcam Viewer   /   RK3576")
        self.setStyleSheet(STYLE)
        self.resize(1330, 870)
        self.settings = QSettings("Rawcam", "RK3576")
        self.link = Link(self)
        self.link.reply.connect(self.receive)
        self.link.lost.connect(self.disconnected)
        self.queue = []
        self.states = {}
        self.cam = "j6"
        self.live = False
        self.pixels = self.meta = self.profiles = None
        self.ranges = {}
        self.next_status = self.next_frame = 0
        self.rate_start = time.monotonic()
        self.count = 0
        self.make_ui()
        self.disconnected("使用 TCP 连接板子，默认选择 J6")
        self.timer = QTimer(self, interval=10)
        self.timer.timeout.connect(self.pump)
        self.timer.start()
        if connect:
            QTimer.singleShot(0, self.toggle)

    def make_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(16, 14, 16, 10)
        root.setSpacing(10)
        self.address = QComboBox()
        self.address.setEditable(True)
        self.address.setMinimumWidth(265)
        self.address.addItems(self.settings.value("hosts", [BOARD], type=list) or [BOARD])
        self.connect_btn = button("连接", self.toggle)
        self.link_label = label("未连接")
        line(root, label("Rawcam   /   RK3576", "name"), None, self.link_label,
             self.address, self.connect_btn)
        body = QHBoxLayout()
        body.setSpacing(14)
        root.addLayout(body, 1)
        main = QVBoxLayout()
        body.addLayout(main, 1)
        self.mode = label("—", "section")
        self.cursor = label("")
        self.canvas = Canvas()
        self.canvas.hover.connect(self.hover)
        line(main, self.mode, None, self.cursor, button("适应", self.canvas.fit_image, "F"),
             button("1 : 1", self.canvas.one, "1"))
        main.addWidget(self.canvas, 1)
        self.residual = QComboBox()
        self.residual.addItems(["中心局部 · 去缓变", "全幅 · 原始均值"])
        self.residual.currentIndexChanged.connect(self.plot)
        line(main, label("RAW 行列分析", "section"), "编码前计算  ·  不校正图像", None, self.residual)
        self.row = Trace("行均值 / 横纹", "行", "#73ddcc")
        self.col = Trace("列均值 / 竖纹", "列", "#91b6ff")
        main.addWidget(self.row)
        main.addWidget(self.col)
        panel = QFrame()
        panel.setObjectName("panel")
        panel.setFixedWidth(322)
        body.addWidget(panel)
        side = QVBoxLayout(panel)
        side.setContentsMargins(15, 15, 15, 15)
        side.setSpacing(9)
        self.cameras = {}
        for cam in SENSORS:
            btn = button(cam.upper(), lambda c=cam:self.select(c))
            btn.setCheckable(True)
            btn.setChecked(cam == self.cam)
            side.addWidget(btn)
            self.cameras[cam] = btn
        self.capture = label("等待相机")
        side.addWidget(self.capture)
        side.addWidget(label("传感器", "section"))
        self.exp = QDoubleSpinBox(decimals=3, minimum=.001, maximum=500, suffix=" ms")
        self.gain = QDoubleSpinBox(decimals=1, maximum=72, suffix=" dB")
        self.exp.setKeyboardTracking(False)
        self.gain.setKeyboardTracking(False)
        self.exp.setSingleStep(.1)
        self.gain.setSingleStep(.1)
        self.apply_exp = button("设置", lambda:self.control("exposure", self.exp.value()*1000))
        self.apply_gain = button("设置", lambda:self.control("gain", self.gain.value()))
        line(side, "曝光", self.exp, self.apply_exp)
        line(side, "增益", self.gain, self.apply_gain)
        self.readback = label("—")
        side.addWidget(self.readback)
        side.addWidget(label("显示范围 · DN", "section"))
        self.black = QSpinBox(maximum=1022)
        self.white = QSpinBox(maximum=1023, minimum=1, value=1023)
        line(side, "黑", self.black, "白", self.white)
        self.black.valueChanged.connect(self.range_changed)
        self.white.valueChanged.connect(self.range_changed)
        line(side, button("自动拉伸", self.stretch), button("全范围", self.full))
        self.freeze = button("抓取无损 RAW", self.snapshot)
        self.freeze.setObjectName("primary")
        self.freeze.setToolTip("抓取所选相机下一帧，传回全部原始像素并暂停实时预览")
        self.resume = button("回到实时", self.resume_live)
        self.save = button("保存 RAW…", self.export)
        side.addWidget(self.freeze)
        line(side, self.resume, self.save)
        side.addStretch()
        side.addWidget(label("板端显示 · XFCE", "section"))
        self.output = QComboBox()
        self.output.addItems(["HDMI-1","DSI-1"])
        self.layout_box = QComboBox()
        for name, key in [("当前相机","current"), ("三分屏","split"), ("双 462","pair"), ("关闭","off")]:
            self.layout_box.addItem(name, key)
        self.display_btn = button("应用", self.display)
        line(side, self.output, self.layout_box, self.display_btn)
        self.note = label("")
        self.note.setWordWrap(True)
        root.addWidget(self.note)

    def toggle(self):
        if self.link.proc:
            self.link.close()
            self.disconnected("已断开 TCP 连接")
            return
        self.address.setEnabled(False)
        self.connect_btn.setText("断开")
        self.link_label.setText("连接中…")
        self.note.setText("正在连接板上 rawcam 服务")
        self.link.open(self.address.currentText().strip())

    def disconnected(self, msg):
        self.address.setEnabled(True)
        self.readback.setText("暂无传感器读数")
        self.connect_btn.setText("连接")
        self.link_label.setText("未连接")
        self.live = False
        self.queue.clear()
        self.states.clear()
        self.note.setText(msg)
        self.capture.setText("未连接")
        if self.meta is None or self.meta["codec"] != "u16le":
            self.clear_image()
        self.controls()

    def controls(self):
        active = bool(self.states)
        sensor = self.states.get(self.cam, {})
        ready = active and sensor.get("ok", False) and sensor.get("frames", 0) > 0
        still = self.meta is not None and self.meta["codec"] == "u16le"
        for w in (self.apply_exp, self.apply_gain):
            w.setEnabled(ready and self.live)
        self.freeze.setEnabled(ready and not self.waiting_raw())
        self.resume.setEnabled(active and not self.live and not self.waiting_raw())
        self.save.setEnabled(still and not self.waiting_raw())
        self.display_btn.setEnabled(active)
        for btn in self.cameras.values():
            btn.setEnabled(not self.waiting_raw())

    def waiting_raw(self):
        return (self.link.pending or "").startswith("raw ") or any(q.startswith("raw ") for q in self.queue)

    def clear_image(self):
        self.meta = self.pixels = self.profiles = None
        self.cursor.clear()
        self.mode.setText("等待图像")
        self.canvas.item.setPixmap(QPixmap())
        self.plot()

    def select(self, cam, *, refresh=False):
        for key, btn in self.cameras.items():
            btn.setChecked(key == cam)
        if cam == self.cam and not refresh:
            return
        self.cam = cam
        self.clear_image()
        maximum = (1 << SENSORS[cam][2])-1
        saved = self.ranges.get(cam, (0, maximum))
        self.black.setMaximum(maximum-1)
        self.white.setMaximum(maximum)
        self.set_range(*saved)
        self.sync_controls()
        self.resume_live()

    def sync_controls(self):
        st = self.states.get(self.cam, {})
        self.exp.setRange(.021 if sony(self.cam) else .001, 500)
        self.gain.setSingleStep(.3 if sony(self.cam) else .1)
        if "exposure_us" in st:
            self.exp.setValue(st["exposure_us"]/1000)
            self.gain.setValue(st["gain_db"])
        self.refresh_status()

    def refresh_status(self):
        for c, btn in self.cameras.items():
            s = self.states.get(c, {})
            rate = f'{s["fps"]:.1f} fps' if s.get("ok") and "fps" in s else "离线"
            btn.setText(f'{c.upper()}   {s.get("model", "—")}    ·    {rate}')
        st = self.states.get(self.cam, {})
        self.capture.setText(f'{SENSORS[self.cam][0]} × {SENSORS[self.cam][1]}   ·   缺帧 {st.get("gaps","—")}   ·   异常 {st.get("invalid","—")}')
        self.readback.setText(f'回读   {st["exposure_us"]/1000:.3f} ms    {st["gain_db"]:.1f} dB'
                              if "exposure_us" in st else st.get("error") or "暂无传感器读数")
        self.controls()

    def control(self, key, value):
        if sony(self.cam) and key == "exposure":
            self.queue.append(f"timing {value:.3f} 43.7 {self.cam}")
        else:
            self.queue.append(f"{key} {self.cam} {value:.3f}")

    def display(self):
        mode = self.layout_box.currentData()
        self.queue.append(f"display {self.output.currentText()} {self.cam if mode=='current' else mode}")

    def snapshot(self):
        self.live = False
        self.queue.extend(["status all", "raw "+self.cam])
        self.note.setText("传输全分辨率无损 RAW，完成后停留在该帧")
        self.controls()

    def resume_live(self):
        self.live = bool(self.states)
        self.rate_start = time.monotonic()
        self.count = 0
        if self.live:
            self.link_label.setText("TCP 已连接")
            self.clear_image()
            self.note.setText("实时画面为 H.264 预览。检查像素请抓取无损 RAW。")
        self.controls()

    def pump(self):
        if not self.states:
            return
        if not self.link.pending:
            if self.queue:
                self.link.ask(self.queue.pop(0))
            elif time.monotonic() >= self.next_status:
                self.link.ask("status all")
        ready = self.live and self.states[self.cam].get("ok") and self.states[self.cam].get("frames")
        self.link.stream(f"view {self.cam} {self.black.value()}-{self.white.value()}" if ready else None)

    def receive(self, cmd, meta, frame):
        if not meta.get("ok"):
            self.note.setText(f'{cmd}  ·  {meta.get("error","请求失败")}')
            if cmd.startswith(("view ", "raw ")):
                self.live = False
            self.controls()
            return
        if cmd == "status all":
            first = not self.states
            self.states = {st["camera"]:st for st in meta["cameras"]}
            if set(self.states) != set(SENSORS):
                self.link.fail("板上服务的相机列表不完整")
                return
            self.next_status = time.monotonic()+1
            if first:
                port = self.cam if self.states[self.cam].get("ok") else next(
                    (p for p in SENSORS if self.states[p].get("ok")), self.cam)
                self.ranges.clear()
                self.select(port, refresh=True)
                host = self.address.currentText().strip()
                hosts = [host]+[self.address.itemText(i) for i in range(self.address.count())
                               if self.address.itemText(i)!=host]
                self.settings.setValue("hosts", hosts[:10])
                self.address.clear()
                self.address.addItems(hosts[:10])
                self.link_label.setText("TCP 已连接")
            self.refresh_status()
        elif frame is not None:
            if meta["camera"] != self.cam or (cmd.startswith("view ") and not self.live):
                return
            self.meta = meta
            self.pixels, *self.profiles = frame
            self.meta["sensor_status"] = self.states[self.cam].copy()
            self.meta["host"] = self.address.currentText()
            if self.cam not in self.ranges and self.live:
                self.ranges[self.cam] = (self.black.value(), self.white.value())
                if np.max(self.profiles[0]) < .2*self.white.value():
                    self.stretch()
                    self.note.setText("低亮度画面已自动拉伸。点击全范围可复原，RAW 数据不变。")
            self.draw()
            self.plot()
            if meta["codec"] == "u16le":
                self.mode.setText(f'{self.cam.upper()}   RAW{meta["bits"]}   ·   原始像素   #{meta["sequence"]}')
                self.link_label.setText("TCP   ·   已冻结")
                self.note.setText("已冻结无损帧。滚轮缩放，拖动平移，自动拉伸只改变显示。")
                self.controls()
            else:
                self.count += 1
                elapsed = time.monotonic()-self.rate_start
                if elapsed >= 1:
                    self.link_label.setText(f"TCP   ·   预览 {self.count/elapsed:.1f} fps")
                    self.count = 0
                    self.rate_start = time.monotonic()
                self.mode.setText(f'{self.cam.upper()}   MPP H.264   ·   960 × 540   #{meta["sequence"]}')
        else:
            self.next_status = 0
            self.note.setText(f"已应用   {cmd}   ·   实际值见回读")

    def draw(self):
        if self.pixels is None:
            return
        if self.pixels.dtype == np.uint8:
            self.canvas.show_pixels(self.pixels)
        else:
            low, high = self.black.value(), self.white.value()
            lut = np.clip((np.arange(4096)-low)*255/max(1,high-low),0,255).astype(np.uint8)
            self.canvas.show_pixels(lut[self.pixels])

    def hover(self, x, y):
        if self.pixels is None or not (0<=x<self.pixels.shape[1] and 0<=y<self.pixels.shape[0]):
            self.cursor.clear()
            return
        unit = "预览 Y" if self.pixels.dtype == np.uint8 else "DN"
        self.cursor.setText(f"({x}, {y})   {self.pixels[y,x]} {unit}")

    def plot(self):
        for i, graph in enumerate([self.row, self.col]):
            graph.data(None if self.profiles is None else self.profiles[i], self.residual.currentIndex()==0)

    def range_changed(self):
        lo, hi = self.black.value(), self.white.value()
        if lo >= hi:
            if self.sender() == self.white:
                self.black.setValue(hi-1)
            else:
                self.white.setValue(lo+1)
            return
        self.ranges[self.cam] = (lo,hi)
        if self.pixels is not None and self.pixels.dtype != np.uint8:
            self.draw()

    def set_range(self, lo, hi):
        self.black.blockSignals(True)
        self.white.blockSignals(True)
        self.black.setValue(int(lo))
        self.white.setValue(int(hi))
        self.black.blockSignals(False)
        self.white.blockSignals(False)
        self.range_changed()

    def full(self):
        self.set_range(0,(1 << SENSORS[self.cam][2])-1)

    def stretch(self):
        if self.pixels is None:
            return
        if self.pixels.dtype == np.uint8:
            lo,hi = np.percentile(np.concatenate(self.profiles),[.5,99.5])
            margin = max(4,(hi-lo)*.5)
        else:
            lo,hi = np.percentile(self.pixels[::3,::3],[.2,99.8])
            margin = 1
        self.set_range(max(0,np.floor(lo-margin)),np.ceil(hi+margin))

    def export(self):
        name = f'{self.cam}-{self.meta["timestamp_ns"]}.raw'
        path, _ = QFileDialog.getSaveFileName(self,"保存原始值",name,"RAW 16-bit LE (*.raw);;PNG 16-bit (*.png)")
        if path:
            try:
                self.write_files(Path(path))
                self.note.setText(f"已保存图像、参数和行列均值  ·  {path}")
            except Exception as exc:
                QMessageBox.warning(self, "保存失败", str(exc))

    def write_files(self, path):
        if self.meta["codec"] != "u16le":
            raise ValueError("请先抓取无损 RAW")
        if not path.suffix:
            path = path.with_suffix(".raw")
        if path.suffix.lower() not in (".raw", ".png"):
            raise ValueError("请使用 .raw 或 .png")
        meta_path = Path(str(path)+".json")
        csv_path = Path(str(path)+".csv")
        if meta_path.exists() or csv_path.exists():
            raise FileExistsError("该名称已有参数或曲线文件，请换一个文件名")
        if path.suffix.lower()==".png":
            Image.fromarray(self.pixels).save(path)
        else:
            path.write_bytes(self.pixels.tobytes())
        info = dict(self.meta, file_format=path.suffix,
                    row_residual_dn_period_amplitude=band_stats(self.profiles[0]),
                    column_residual_dn_period_amplitude=band_stats(self.profiles[1]))
        meta_path.write_text(json.dumps(info, indent=2))
        with csv_path.open("w") as f:
            f.write("axis,index,mean_dn,residual_dn\n")
            for axis, values in zip(("row","column"), self.profiles):
                for i, (v, residual) in enumerate(zip(values, detrend(values))):
                    f.write(f"{axis},{i},{v:.7f},{residual:.7f}\n")

    def closeEvent(self, event):
        self.timer.stop()
        self.link.close()
        super().closeEvent(event)
