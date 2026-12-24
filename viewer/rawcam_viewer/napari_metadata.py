"""Napari dock widget for the current frame of each Rawcam layer."""

import math
import time

import numpy as np

from qtpy.QtCore import QSignalBlocker, QTimer
from qtpy.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)


FIELDS = (
    "exposure_us",
    "gain_db",
    "timestamp_ns",
    "source_gap_before",
    "overflow_before",
    "sampled_before",
    "transition",
    "sequence_reset_before",
    "restart_before",
)


def number(value):
    if value is None or value == "" or not math.isfinite(float(value)):
        return None
    return value


def missing_frames(row):
    return sum(
        int(number(row.get(key)) or 0)
        for key in ("source_gap_before", "overflow_before")
    )


class MetadataPanel(QWidget):
    def __init__(self, napari_viewer):
        super().__init__()
        self.viewer = napari_viewer
        self.blocks = {}
        self.refresh_timer = QTimer(self, singleShot=True, interval=30)
        self.refresh_timer.timeout.connect(self.refresh)
        self.timeline = None
        self.aligned_layers = []
        self.prefer_alignment = True
        self.layers_timer = QTimer(self, singleShot=True, interval=0)
        self.layers_timer.timeout.connect(self.update_alignment)
        self.viewer.layers.events.inserted.connect(self.layers_changed)
        self.viewer.layers.events.removed.connect(self.layers_changed)
        self.play_timer = QTimer(self, interval=16)
        self.play_timer.timeout.connect(self.advance_playback)
        self.align = QCheckBox("按采集时间对齐")
        self.align.toggled.connect(self.choose_alignment)
        self.play = QPushButton("播放 1×")
        self.play.setEnabled(False)
        self.play.clicked.connect(self.toggle_playback)
        self.title = QLabel()
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(
            ["相机", "帧", "曝光 (ms)", "增益 (dB)", "时间戳 (ns)", "状态"]
        )
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().hide()
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setStretchLastSection(True)
        layout = QVBoxLayout(self)
        controls = QHBoxLayout()
        controls.addWidget(self.align)
        controls.addWidget(self.play)
        controls.addStretch()
        layout.addLayout(controls)
        layout.addWidget(self.title)
        layout.addWidget(self.table)
        self.refresh()

    def showEvent(self, event):
        super().showEvent(event)
        self.viewer.dims.events.current_step.connect(self.schedule_refresh)
        self.update_alignment()

    def hideEvent(self, event):
        self.viewer.dims.events.current_step.disconnect(self.schedule_refresh)
        self.stop_playback()
        self.refresh_timer.stop()
        self.blocks.clear()
        super().hideEvent(event)

    def schedule_refresh(self, event):
        self.refresh_timer.start()

    def layers_changed(self, event):
        self.blocks.clear()
        self.layers_timer.start()

    def choose_alignment(self, enabled):
        self.prefer_alignment = enabled
        self.change_alignment(enabled)

    def update_alignment(self):
        layers = self.camera_layers()
        if [id(layer) for layer in layers] == [
            id(layer) for layer, _, _ in self.aligned_layers
        ]:
            self.refresh()
            return
        if self.timeline is not None:
            self.change_alignment(False)
        sessions = {layer.metadata.get("recording", {}).get("id") for layer in layers}
        if (
            self.prefer_alignment
            and len(layers) > 1
            and len(sessions) == 1
            and None not in sessions
        ):
            self.change_alignment(True)
        else:
            self.refresh()

    def frame_row(self, frames, index, count):
        if isinstance(frames, list):
            return frames[index]
        # Zarr reads whole chunks. Retain one block per camera during scrubbing.
        start = index // 8192 * 8192
        cached = self.blocks.get(id(frames))
        if cached is None or cached[0] != start:
            stop = min(start + 8192, count)
            columns = {key: frames[key][start:stop] for key in FIELDS if key in frames}
            cached = self.blocks[id(frames)] = (start, columns)
        return {key: values[index - start] for key, values in cached[1].items()}

    def camera_layers(self):
        return [
            layer
            for layer in self.viewer.layers
            if "camera_port" in layer.metadata
            and "frames" in layer.metadata
            and layer.ndim == 3
        ]

    def change_alignment(self, enabled):
        with QSignalBlocker(self.align):
            self.align.setChecked(enabled)
        if not enabled:
            self.stop_playback()
            for layer, data, _ in self.aligned_layers:
                layer.data = data
            self.aligned_layers.clear()
            self.timeline = None
            self.play.setEnabled(False)
            self.refresh()
            return

        import dask.array as da

        layers = self.camera_layers()
        try:
            sessions = {layer.metadata["recording"].get("id") for layer in layers}
            if len(sessions) != 1:
                raise ValueError("请打开同一组录像的相机")
            stamps = []
            for layer in layers:
                times = np.asarray(layer.metadata["timestamp_ns"], dtype=np.int64)
                if len(times) != layer.data.shape[0] or not len(times):
                    raise ValueError("帧数与时间戳数量不符")
                if times[0] <= 0 or np.any(np.diff(times) < 0):
                    raise ValueError("录像缺少连续的采集时间戳")
                stamps.append(times)
            timeline = np.unique(np.concatenate(stamps))
            remapped = []
            for layer, times in zip(layers, stamps):
                indices = np.searchsorted(times, timeline, side="right") - 1
                # The last sample stays visible for one typical frame interval.
                intervals = np.diff(times)
                positive = intervals[intervals > 0]
                period = int(np.median(positive)) if positive.size else 1
                indices[timeline >= times[-1] + period] = -1
                original = layer.data
                image = da.take(original, np.maximum(indices, 0), axis=0)
                image = da.where(
                    (indices >= 0)[:, None, None], image, np.array(0, dtype=image.dtype)
                )
                remapped.append((layer, original, indices, image))
        except (KeyError, TypeError, ValueError) as error:
            with QSignalBlocker(self.align):
                self.align.setChecked(False)
            self.title.setText(str(error))
            return

        self.timeline = timeline
        self.aligned_layers = [
            (layer, original, indices) for layer, original, indices, _ in remapped
        ]
        for layer, _, _, image in remapped:
            layer.data = image
        self.viewer.dims.set_current_step(self.viewer.dims.ndim - 3, 0)
        self.play.setEnabled(True)
        self.refresh()

    def stop_playback(self):
        self.play_timer.stop()
        self.play.setText("播放 1×")

    def toggle_playback(self):
        if self.play_timer.isActive():
            self.stop_playback()
            return
        if self.timeline is None:
            return
        index = int(self.viewer.dims.current_step[-3])
        if index >= len(self.timeline) - 1:
            index = 0
            self.viewer.dims.set_current_step(self.viewer.dims.ndim - 3, index)
        self.play_from_ns = int(self.timeline[index])
        self.play_started_ns = time.monotonic_ns()
        self.play.setText("暂停")
        self.play_timer.start()

    def advance_playback(self):
        target = self.play_from_ns + time.monotonic_ns() - self.play_started_ns
        index = int(np.searchsorted(self.timeline, target, side="right")) - 1
        self.viewer.dims.set_current_step(self.viewer.dims.ndim - 3, index)
        if index == len(self.timeline) - 1:
            self.stop_playback()

    def refresh(self):
        layers = self.camera_layers()
        self.align.setEnabled(bool(layers))
        if not layers:
            self.title.setText("请用 Rawcam 读取器打开录像")
            self.table.setRowCount(0)
            return
        index = int(self.viewer.dims.current_step[-3])
        aligned = {}
        if self.timeline is not None:
            if index < len(self.timeline):
                elapsed = (int(self.timeline[index]) - int(self.timeline[0])) / 1e9
                self.title.setText(f"录制经过 {elapsed:.3f} s")
            else:
                self.title.setText("超出录像时间范围")
            aligned = {
                id(layer): (
                    int(indices[index]) if index < len(indices) else -1,
                    data.shape[0],
                )
                for layer, data, indices in self.aligned_layers
            }
        else:
            self.title.setText(f"T = {index}（保存帧索引）")
        self.table.setRowCount(len(layers))
        for row_index, layer in enumerate(layers):
            source_index, count = aligned.get(id(layer), (index, layer.data.shape[0]))
            cells = self.camera_row(layer, source_index, count)
            for column_index, value in enumerate(cells):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                self.table.setItem(row_index, column_index, item)

    def camera_row(self, layer, index, count):
        metadata = layer.metadata
        port = metadata["camera_port"]
        if not 0 <= index < count:
            return port, "—", "—", "—", "—", "此时刻无保存帧"
        row = self.frame_row(metadata["frames"], index, count)
        exposure = number(row.get("exposure_us"))
        gain = number(row.get("gain_db"))
        timestamp = number(row.get("timestamp_ns"))
        status = []
        if number(row.get("transition")):
            status.append("过渡帧")
        if missing := missing_frames(row):
            status.append(f"帧前丢 {missing}")
        if sampled := number(row.get("sampled_before")):
            status.append(f"限帧跳过 {int(sampled)}")
        if number(row.get("sequence_reset_before")) or number(
            row.get("restart_before")
        ):
            status.append("采集重启或序号重置")
        if index == count - 1:
            events = metadata.get("terminal_events", metadata.get("events", ()))
            missing_tail = sum(
                missing_frames(event)
                for event in events
                if number(event.get("terminal"))
            )
            if missing_tail:
                status.append(f"末尾丢 {missing_tail}")
        if not status and (exposure is None or gain is None):
            status.append("无有效参数回读")
        return (
            port,
            f"{index + 1}/{count}",
            "—" if exposure is None else f"{float(exposure) / 1000:.3f}",
            "—" if gain is None else f"{float(gain):.1f}",
            "—" if timestamp is None else str(int(timestamp)),
            " · ".join(status) or "—",
        )
