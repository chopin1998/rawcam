import json
import logging
import threading
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

from .ports import PORTS, display_port
from .record_io import Recorder, integrity


READ_COMMANDS = ("record status", "record list")
ICONS = Path(__file__).parent.as_posix()
RECORDER_STYLE = """
QDialog#rawRecorder { background-color: #16181d; }
QDialog#rawRecorder QGroupBox {
    background-color: #1c2028;
    border: 1px solid #3b4556;
    border-radius: 7px;
    margin-top: 13px;
    padding-top: 7px;
}
QDialog#rawRecorder QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 5px;
    color: #e1eaf7;
    font-weight: 600;
}
QDialog#rawRecorder QGroupBox QLabel, QDialog#rawRecorder QCheckBox {
    background-color: transparent;
    color: #e4eaf4;
}
QDialog#rawRecorder QCheckBox { spacing: 8px; padding: 3px 0; }
QDialog#rawRecorder QCheckBox::indicator {
    width: 16px;
    height: 16px;
    border: 1px solid #8391a6;
    border-radius: 4px;
    background-color: #141820;
}
QDialog#rawRecorder QCheckBox::indicator:checked {
    background-color: #266eb7;
    border-color: #9cccff;
    image: url("__CHECKMARK__");
}
QDialog#rawRecorder QCheckBox::indicator:hover,
QDialog#rawRecorder QCheckBox::indicator:focus { border: 2px solid #c4e1ff; width: 14px; height: 14px; }
QDialog#rawRecorder QCheckBox:disabled { color: #9aa8bb; }
QDialog#rawRecorder QCheckBox::indicator:disabled { border: 1px solid #637187; background-color: #252c37; }
QDialog#rawRecorder QCheckBox::indicator:checked:disabled { background-color: #395671; }

QDialog#rawRecorder QTreeWidget {
    background-color: #181c24;
    alternate-background-color: #262d39;
    color: #f1f5fb;
    border: 1px solid #3b4556;
}
QDialog#rawRecorder QTreeWidget::item {
    padding: 4px 5px;
}
QDialog#rawRecorder QTreeWidget::item:selected {
    background-color: #24568c;
    color: #ffffff;
}
QDialog#rawRecorder QTreeWidget::item:selected:active {
    background-color: #286eb4;
}
QDialog#rawRecorder QHeaderView::section {
    background-color: #303949;
    color: #eaf1fc;
    border: none;
    border-right: 1px solid #434e60;
    border-bottom: 1px solid #111720;
    padding: 5px 6px;
}
QDialog#rawRecorder QComboBox QAbstractItemView {
    background-color: #232b38;
    color: #f1f5fb;
    selection-background-color: #286eb4;
    selection-color: #ffffff;
}
QDialog#rawRecorder QComboBox::drop-down,
QDialog#rawRecorder QSpinBox::up-button,
QDialog#rawRecorder QSpinBox::down-button {
    width: 19px;
    background-color: #303949;
    border-left: 1px solid #49566b;
}
QDialog#rawRecorder QComboBox::drop-down:hover,
QDialog#rawRecorder QSpinBox::up-button:hover,
QDialog#rawRecorder QSpinBox::down-button:hover { background-color: #40516a; }
QDialog#rawRecorder QComboBox::down-arrow,
QDialog#rawRecorder QSpinBox::down-arrow { image: url("__ICONS__/recorder-down.png"); width: 9px; height: 6px; }
QDialog#rawRecorder QSpinBox::up-arrow { image: url("__ICONS__/recorder-up.png"); width: 9px; height: 6px; }
QDialog#rawRecorder QSpinBox::up-arrow:off,
QDialog#rawRecorder QSpinBox::down-arrow:off { image: none; }
QDialog#rawRecorder QGroupBox QPushButton:disabled,
QDialog#rawRecorder QGroupBox QAbstractSpinBox:disabled {
    background-color: #212630;
    border-color: #3b4556;
    color: #9aa8bb;
}
QDialog#rawRecorder QPushButton:focus,
QDialog#rawRecorder QComboBox:focus,
QDialog#rawRecorder QAbstractSpinBox:focus { border-color: #8bc2ff; }
QDialog#rawRecorder QPushButton#startRecording:enabled {
    background-color: #265f9a;
    border-color: #528ac2;
    color: #fff;
    font-weight: 600;
}
QDialog#rawRecorder QPushButton#startRecording:hover { background-color: #2c6eaf; }
QDialog#rawRecorder QPushButton#startRecording:pressed { background-color: #204e7b; }
""".replace("__CHECKMARK__", ICONS + "/recorder-check.png").replace("__ICONS__", ICONS)


def row(parent, *items):
    layout = QHBoxLayout()
    for item in items:
        layout.addWidget(QLabel(item) if isinstance(item, str) else item)
    parent.addLayout(layout)


class RecordDialog(QDialog):
    response = Signal(str, object)
    transfer = Signal(str, bool)

    def __init__(self, owner):
        super().__init__(owner)
        self.setObjectName("rawRecorder")
        self.setStyleSheet(RECORDER_STYLE)
        self.setWindowTitle("RAW Recorder")
        self.setMinimumWidth(730)
        self.downloading = False
        self.request = None
        self.pending = None
        self.board_state = None
        self.hot = False
        self.active = False
        self.previous = None
        self.host = ""
        self.last = None
        self.cancel = threading.Event()
        layout = QVBoxLayout(self)
        self.info = QLabel()
        layout.addWidget(self.info)
        group = QGroupBox("板端 SSD 录制")
        layout.addWidget(group)
        controls = QVBoxLayout(group)
        self.ports = [QCheckBox(port.upper()) for port in PORTS]
        row(controls, *self.ports)
        self.mode = QComboBox()
        self.mode.addItems(
            ["无损压缩 · 自动测速", "持续录制 · 原始 RAW", "Burst · 满速短录"]
        )
        self.fps = QSpinBox(minimum=0, maximum=120, suffix=" fps")
        self.fps.setSpecialValueText("自动")
        self.seconds = QSpinBox(minimum=0, maximum=86400, suffix=" 秒")
        self.seconds.setSpecialValueText("手动停止")
        self.mode.currentIndexChanged.connect(self.update_mode)
        row(controls, self.mode, "每路上限", self.fps, "时长", self.seconds)
        self.note = QLabel()
        controls.addWidget(self.note)
        self.status = QLabel("正在读取状态…")
        self.status.setWordWrap(True)
        controls.addWidget(self.status)
        self.start = QPushButton("开始录制")
        self.start.setObjectName("startRecording")
        self.stop = QPushButton("停止并保存")
        self.start.setEnabled(False)
        self.stop.setEnabled(False)
        self.probe = QPushButton("试压缩")
        self.forecast = QLabel()
        self.forecast.setWordWrap(True)
        controls.addWidget(self.forecast)
        for box in self.ports:
            box.toggled.connect(self.forecast.clear)
        self.fps.valueChanged.connect(self.forecast.clear)
        self.mode.currentIndexChanged.connect(self.forecast.clear)
        self.probe.clicked.connect(lambda: self.begin(True))
        self.start.clicked.connect(lambda: self.begin(False))
        self.stop.clicked.connect(lambda: self.ask("record stop"))
        row(controls, self.probe, self.start, self.stop)
        files = QGroupBox("板上录像")
        layout.addWidget(files)
        archive = QVBoxLayout(files)
        self.sessions = QTreeWidget()
        self.sessions.setHeaderLabels(
            ["录制时间", "通道", "模式", "时长", "帧数", "大小", "状态"]
        )
        self.sessions.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.sessions.setRootIsDecorated(False)
        self.sessions.setAlternatingRowColors(True)
        self.sessions.setMinimumHeight(145)
        self.sessions.header().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.sessions.itemSelectionChanged.connect(self.selected_changed)
        self.sessions.setToolTip("按住 Ctrl 多选，Shift 连选。")
        self.refresh = QPushButton("刷新")
        self.refresh.clicked.connect(lambda: self.ask("record list"))
        select = QPushButton("全选")
        select.clicked.connect(self.sessions.selectAll)
        clear = QPushButton("取消选择")
        clear.clicked.connect(self.sessions.clearSelection)
        self.selection = QLabel("未选择")
        row(archive, self.selection, select, clear, self.refresh)
        archive.itemAt(0).layout().setStretch(0, 1)
        archive.addWidget(self.sessions)
        self.get_original = QPushButton("下载为原始档")
        self.get_original.setToolTip("保留板端录像文件和帧索引")
        self.get_original.clicked.connect(lambda: self.download(czi=False))
        self.get_czi = QPushButton("下载为 CZI")
        self.get_czi.setToolTip("下载后由 Viewer 生成 CZI")
        self.get_czi.clicked.connect(lambda: self.download(czi=True))
        self.get_zarr = QPushButton("下载为 OME-Zarr")
        self.get_zarr.setToolTip("按相机保存无损时间序列和逐帧参数，每组录像一个目录")
        self.get_zarr.clicked.connect(lambda: self.download(czi=False, zarr=True))
        self.package_zarr = QCheckBox("Zarr 打包为 ZIP")
        self.package_zarr.setToolTip("下载完成后自动生成一个 .ome.zarr.zip 文件")
        self.pause = QPushButton("暂停")
        self.pause.clicked.connect(self.cancel.set)
        self.remove = QPushButton("删除板端录像…")
        self.remove.setStyleSheet("QPushButton:enabled {color:#ef7264}")
        self.remove.clicked.connect(self.delete)
        row(
            archive,
            self.get_original,
            self.get_czi,
            self.get_zarr,
            self.package_zarr,
            self.pause,
            self.remove,
        )
        self.selected_changed()
        self.message = QLabel()
        self.message.setWordWrap(True)
        archive.addWidget(self.message)
        self.warning = QLabel()
        self.warning.setWordWrap(True)
        layout.addWidget(self.warning)
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)
        self.response.connect(self.receive)
        self.transfer.connect(self.progress)
        self.timer = QTimer(self, interval=800)
        self.timer.timeout.connect(self.poll)
        self.update_mode()

    def present(self):
        owner = self.parent()
        host = owner.host_edit.text().strip().rsplit("@", 1)[-1]
        if self.host != host:
            if self.downloading or self.request:
                self.warning.setText("请等待原主机任务结束")
                self.show()
                return
            self.host = host
            self.board_state = None
            self.last = None
            self.update_actions()
            self.sessions.clear()
        self.update_port_labels()
        for cam, box in zip(PORTS, self.ports):
            box.setChecked(cam == owner.cam)
            box.setEnabled(not self.active and cam in owner.online_ports)
        self.show()
        self.raise_()
        self.timer.start()
        self.poll()

    def update_port_labels(self):
        names = getattr(self.parent(), "port_names", {})
        for port, box in zip(PORTS, self.ports):
            name = names.get(port)
            label = f"{port.upper()} · {name}" if name else port.upper()
            box.setText(label.replace("&", "&&"))

    def update_mode(self):
        self.probe.setVisible(self.mode.currentIndex() == 0)
        self.update_actions()
        burst = self.mode.currentIndex() == 2
        self.seconds.setSpecialValueText("自动时长" if burst else "手动停止")
        self.fps.setEnabled(not self.active and not burst)
        self.note.setText(
            "最多 1.5 GiB 内存，按可用空间自动缩短时长。"
            if burst
            else "启动时试压缩，自动限制总码率。原始档保留板端录像格式。"
            if self.mode.currentIndex() == 0
            else "总预算 320 MB/s，双 462 默认每路最多 60 fps。曝光保持不变。"
        )

    def update_actions(self):
        command = self.pending or self.request
        operating = command is not None and command not in READ_COMMANDS
        can_start = self.board_state is not None and not self.active and not self.hot
        self.start.setEnabled(can_start and not operating)
        self.probe.setEnabled(can_start and not operating)
        self.stop.setEnabled(self.board_state == "recording" and not operating)
        self.refresh.setEnabled(not operating)

    def begin(self, probe=False):
        mask = sum(
            1 << i for i, b in enumerate(self.ports) if b.isEnabled() and b.isChecked()
        )
        if not mask:
            self.warning.setText("请选择在线相机")
            return
        op = (
            "probe"
            if probe
            else ("lossless", "start", "burst")[self.mode.currentIndex()]
        )
        self.ask(f"record {op} {mask} {self.seconds.value()} {self.fps.value()}")

    def poll(self):
        if not self.isVisible() and not self.active:
            self.timer.stop()
            return
        if not self.request:
            self.ask("record status")

    def ask(self, cmd):
        if self.request:
            # Preserve a click made while the background read is in flight.
            replace_refresh = self.pending == "record list" and cmd not in READ_COMMANDS
            if (
                self.request in READ_COMMANDS
                and cmd != self.request
                and (self.pending is None or replace_refresh)
            ):
                self.pending = cmd
                self.update_actions()
            return
        self.request = cmd
        self.update_actions()
        if cmd.startswith(("record lossless ", "record probe ")):
            self.forecast.setText("正在抽样试压缩…")
        if cmd not in READ_COMMANDS:
            self.warning.clear()
        link = Recorder(self.host)

        def run():
            try:
                meta, data = link.command(cmd)
                result = json.loads(data) if cmd == "record list" else meta
            except Exception as exc:
                logging.getLogger(__name__).exception("RAW Recorder")
                result = str(exc)
            finally:
                link.close()
            self.response.emit(cmd, result)

        threading.Thread(target=run, daemon=True).start()

    def receive(self, cmd, result):
        self.request = None
        self.apply_reply(cmd, result)
        if self.pending:
            pending, self.pending = self.pending, None
            self.ask(pending)
        self.update_actions()

    def apply_reply(self, cmd, result):
        if cmd.startswith(("record lossless ", "record probe ")):
            self.forecast.clear()
        if isinstance(result, str):
            self.warning.setText(result)
            if cmd == "record status":
                self.info.setText("连接失败 · 录制状态未知")
            return
        if cmd.startswith("record probe "):
            rates = "、".join(
                f"{t['camera'].upper()} ≤{t['fps_limit']} fps" for t in result["tracks"]
            )
            self.forecast.setText(
                f"{rates}    预计 {result['estimated_mbps']:.1f} MB/s    可录约 {result['seconds_free']/60:.1f} 分钟（按剩余空间）"
            )
            return
        if cmd == "record list":
            with QSignalBlocker(self.sessions):
                self.populate_sessions(result)
            self.selected_changed()
            return
        self.show_status(result)

    def populate_sessions(self, result):
        selected = set(self.chosen())
        self.sessions.clear()
        for item in result:
            sid = item["id"]
            stamp = datetime.fromtimestamp(int(sid.split("-")[0]))
            cams = " + ".join(display_port(t["camera"]) for t in item["tracks"])
            frames = " / ".join(str(t["written"]) for t in item["tracks"])
            size = sum(
                t.get("stored_bytes", t["written"] * t["frame_bytes"])
                for t in item["tracks"]
            )
            gaps = [integrity(t) for t in item["tracks"] if integrity(t)]
            entry = QTreeWidgetItem(
                [
                    stamp.strftime("%Y-%m-%d %H:%M:%S"),
                    cams,
                    "Burst"
                    if item["burst"]
                    else "无损"
                    if item.get("storage") == "rhc1"
                    else "持续",
                    f"{item['elapsed']:.1f} s",
                    frames,
                    self.size_text(size),
                    "⚠ 缺帧/中断"
                    if gaps
                    else "完成"
                    if item["state"] == "ready"
                    else "未完整",
                ]
            )
            entry.setData(0, Qt.UserRole, sid)
            entry.setData(1, Qt.UserRole, size)
            entry.setToolTip(0, sid)
            entry.setToolTip(6, "\n".join(gaps + [item.get("error", "")]))
            self.sessions.addTopLevelItem(entry)
            entry.setSelected(sid in selected)

    def show_status(self, s):
        state = s["state"]
        self.board_state = state
        self.active = state in ("recording", "saving")
        self.hot = s["hot"] >= 75 or s["composite"] >= 70
        if self.active:
            if self.previous is None:
                self.previous = (
                    self.mode.currentIndex(),
                    self.seconds.value(),
                    self.fps.value(),
                )
            self.mode.setCurrentIndex(
                2 if s["burst"] else 0 if s.get("storage") == "rhc1" else 1
            )
            self.seconds.setValue(s["seconds"])
            self.fps.setValue(max(t["fps_limit"] for t in s["tracks"]))
            for port, box in zip(PORTS, self.ports):
                box.setChecked(any(t["camera"] == port for t in s["tracks"]))
        elif self.previous is not None:
            mode, seconds, fps = self.previous
            self.previous = None
            self.mode.setCurrentIndex(mode)
            self.seconds.setValue(seconds)
            self.fps.setValue(fps)
        for port, box in zip(PORTS, self.ports):
            box.setEnabled(not self.active and port in self.parent().online_ports)
        self.mode.setEnabled(not self.active)
        self.seconds.setEnabled(not self.active)
        self.update_mode()
        self.info.setText(
            f"{self.host}   ·   可用 {s['free'] / 1e9:.1f} GB   ·   SSD {s['composite']:.0f}°C   热点 {s['hot']:.0f}°C"
        )
        temp_style = "color:#ef994c" if self.hot else ""
        if self.info.styleSheet() != temp_style:
            self.info.setStyleSheet(temp_style)
        if self.hot:
            self.warning.setText("SSD 温度偏高，请等待降温")
        self.parent().record_btn.setText(
            {"recording": "● REC", "saving": "保存中"}.get(state, "RAW 录制")
        )
        title = {
            "idle": "就绪",
            "ready": "已保存",
            "error": "异常停止",
            "recording": "录制中",
            "saving": "正在同步 SSD",
        }[state]
        if s["id"]:
            title += f"   {s['elapsed']:.1f} s" + (
                f" / {s['seconds']} s" if s["seconds"] else ""
            )
            title += f"   ·   缓冲 {s['memory_mib']} MiB"
        lines = [title + ("   " + s["error"] if s["error"] else "")]
        if s.get("storage") == "rhc1" and s["tracks"]:
            size = sum(t["stored_bytes"] for t in s["tracks"])
            original = sum(t["frame_bytes"] * t["written"] for t in s["tracks"])
            lines.append(
                f"预计 {s['estimated_mbps']:.1f} MB/s    平均写入 {size/max(.001,s['elapsed'])/1e6:.1f} MB/s    压缩 {original/max(1,size):.2f}×"
            )
        for t in s["tracks"]:
            lines.append(
                f"{t['camera'].upper()}   ≤{t['fps_limit']} fps    {t['written']}/{t['frames']} 帧已写    队列 {t['frames'] - t['written']}/{t['capacity']}    采集缺帧 {t['gaps']}   溢出 {t['missed']}   限帧跳过 {t.get('sampled',0)}"
            )
        if any(integrity(t) for t in s["tracks"]):
            lines.append("⚠ 时间序列不完整，分析前检查 CZI 或 CSV 中的断点和时间戳。")
        elif self.active and any(
            t["frames"] - t["written"] >= 0.75 * t["capacity"] for t in s["tracks"]
        ):
            lines.append("⚠ 队列已超过 75%，建议停止录制或降低帧率。")
        self.status.setText("\n".join(lines))
        if self.active and not s["priority"]:
            self.warning.setText("未能提升采集优先级")
        if not self.pending and (
            self.last is None or (not self.active and self.last != s["id"])
        ):
            self.last = "" if self.active else s["id"]
            self.ask("record list")

    @staticmethod
    def size_text(n):
        return f"{n / 1e9:.2f} GB" if n >= 1e9 else f"{n / 1e6:.1f} MB"

    def chosen(self):
        return [entry.data(0, Qt.UserRole) for entry in self.sessions.selectedItems()]

    def selected_changed(self):
        items = self.sessions.selectedItems()
        size = sum(entry.data(1, Qt.UserRole) for entry in items)
        self.selection.setText(
            f"已选 {len(items)} / {self.sessions.topLevelItemCount()}  ·  {self.size_text(size)}"
        )
        selectable = bool(items) and not self.downloading
        self.get_original.setEnabled(selectable)
        self.get_czi.setEnabled(selectable)
        self.get_zarr.setEnabled(selectable)
        self.package_zarr.setEnabled(selectable)
        self.remove.setEnabled(selectable)
        self.pause.setEnabled(self.downloading)
        self.sessions.setEnabled(not self.downloading)

    def delete(self):
        ids = self.chosen()
        if not ids or self.downloading:
            return
        box = QMessageBox(self)
        box.setWindowTitle("删除板端录像")
        box.setIcon(QMessageBox.Warning)
        box.setText(f"从 {self.host} 永久删除 {len(ids)} 组录像？")
        box.setInformativeText(
            self.selection.text()
            + "\n包含所有通道、索引和元数据。本地文件保留。此操作无法撤销。"
        )
        box.setDetailedText("\n".join(ids))
        confirm = box.addButton("永久删除", QMessageBox.DestructiveRole)
        box.setDefaultButton(box.addButton(QMessageBox.Cancel))
        box.exec()
        if box.clickedButton() == confirm:
            self.batch(ids, "delete")

    def download(self, *, czi, zarr=False):
        ids = self.chosen()
        if not ids or self.downloading:
            return
        settings = self.parent()._settings
        parent = Path(settings.value("rec/path", str(Path.home())))
        packaged = zarr and self.package_zarr.isChecked()
        if (czi or zarr) and len(ids) == 1:
            label, suffix = ("OME-Zarr", "ome.zarr") if zarr else ("CZI", "czi")
            if packaged:
                suffix += ".zip"
            dialog = QFileDialog(
                self, f"另存为 {label}", str(parent), f"{label} (*.{suffix})"
            )
            dialog.setAcceptMode(QFileDialog.AcceptSave)
            dialog.setOption(QFileDialog.DontConfirmOverwrite)
            dialog.selectFile(f"{ids[0]}.{suffix}")
            if dialog.exec():
                target = Path(dialog.selectedFiles()[0])
                settings.setValue("rec/path", str(target.parent))
                self.batch(
                    ids,
                    "download",
                    str(target.parent),
                    czi=czi,
                    zarr=zarr,
                    target=target,
                    packaged=packaged,
                )
            return
        title = "选择批量导出的 CZI 文件保存位置" if czi else "选择原始档保存位置"
        if zarr:
            title = (
                "选择 OME-Zarr ZIP 保存位置" if packaged else "选择 OME-Zarr 保存位置"
            )
        directory = QFileDialog.getExistingDirectory(self, title, str(parent))
        if directory:
            settings.setValue("rec/path", directory)
            self.batch(
                ids, "download", directory, czi=czi, zarr=zarr, packaged=packaged
            )

    def batch(
        self,
        items,
        action,
        directory=None,
        *,
        czi=False,
        zarr=False,
        target=None,
        packaged=False,
    ):
        self.cancel.clear()
        self.downloading = True
        self.selected_changed()
        self.pause.setEnabled(action != "delete")
        self.message.setText("处理中…")
        link = Recorder(self.host)

        def run():
            failures = []
            count = 0
            saved = []
            label = {"delete": "删除", "download": "下载"}[action]
            for i, item in enumerate(items, 1):
                if self.cancel.is_set():
                    break

                def report(msg, index=i):
                    self.transfer.emit(f"{index}/{len(items)}  ·  {msg}", False)

                try:
                    report(str(item))
                    if action == "delete":
                        link.command(f"record delete {item}")
                    elif zarr:
                        saved.append(
                            link.save_zarr(
                                item,
                                directory,
                                report,
                                self.cancel,
                                target=target,
                                packaged=packaged,
                            )
                        )
                    elif czi:
                        name = target or Path(directory) / (item + ".czi")
                        saved.append(link.save_czi(item, name, report, self.cancel))
                    else:
                        link.download_as(
                            item, directory, report, self.cancel, czi=False
                        )
                    count += 1
                except InterruptedError:
                    break
                except Exception as exc:
                    logging.getLogger(__name__).exception("RAW Recorder batch")
                    failures.append(f"{item}  {exc}")
                finally:
                    link.close()
            result = f"{label}完成 {count}/{len(items)}"
            if self.cancel.is_set():
                result += "  ·  已暂停"
            if failures:
                result += (
                    "  ·  失败 "
                    + str(len(failures))
                    + "  ·  "
                    + "；".join(failures[:3])
                )
            if saved and len(items) == 1:
                result += "  ·  " + "、".join(path.name for path in saved)
            if directory:
                result += "  ·  " + directory
            self.transfer.emit(result, True)

        threading.Thread(target=run, daemon=True).start()

    def progress(self, msg, done):
        self.message.setText(msg)
        if done:
            self.downloading = False
            self.selected_changed()
            self.last = None
            self.poll()
