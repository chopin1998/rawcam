"""Small cached overlay. Never read back the GL framebuffer or alter saved RAW."""
import numpy as np
from PySide6.QtCore import Qt, QPointF
from PySide6.QtGui import QColor, QPainter, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import QLabel
from .rk_link import band_stats, detrend


class DiagnosticsOverlay(QLabel):
    def __init__(self, canvas):
        super().__init__(canvas)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setStyleSheet("background: transparent; border: none; padding: 0")
        self.setFixedSize(410, 154)
        self.move(12, 12)
        self.hide()
        self.reset()

    def reset(self):
        self.setText("   等待 RAW 统计…")
        self.sequence = None

    def refresh(self, meta, status, profiles):
        self.sequence = meta.get("profile_sequence", meta["sequence"])
        scale = self.devicePixelRatioF()
        pix = QPixmap(round(self.width()*scale), round(self.height()*scale))
        pix.setDevicePixelRatio(scale)
        pix.fill(Qt.GlobalColor.transparent)
        p = QPainter(pix)
        try:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(10, 18, 28, 208))
            p.drawRoundedRect(self.rect(), 8, 8)
            font = p.font()
            font.setPixelSize(13)
            p.setFont(font)
            p.setPen(QColor("#f0f5fc"))
            p.drawText(12, 20, f'{meta["camera"].upper()}   RAW{meta["bits"]}   '
                       f'{status.get("actual_exposure_us",0)/1000:.2f} ms    '
                       f'{status.get("actual_gain_db",0):.1f} dB    '
                       f'采集 {status.get("fps",0):.1f} fps    缺帧 {status.get("gaps",0)}')
            for i, (name, color, values) in enumerate(zip(
                    ("横纹", "竖纹"), ("#74e4d0", "#98bdff"), profiles)):
                y = 44 + i*55
                std, period, amp = band_stats(values)
                p.setPen(QColor(color))
                unit = "行" if i == 0 else "列"
                p.drawText(12, y, f"{name}    σ {std:.3f} DN     主峰 {period:.2f} {unit}     幅值 {amp:.3f} DN")
                mid = len(values)//2
                trace = detrend(values)[mid-96:mid+96]
                trace *= 12 / max(.1, np.abs(trace).max())
                p.setPen(QColor("#446076"))
                p.drawLine(12, y+21, 397, y+21)
                p.setPen(QPen(QColor(color), 1.2))
                p.drawPolyline(QPolygonF([QPointF(12+j*385/191, y+21-v)
                                          for j, v in enumerate(trace)]))
            font.setPixelSize(11)
            p.setFont(font)
            p.setPen(QColor("#abbfd4"))
            p.drawText(12, 146, f'中心 192 行 / 列   ·   去缓变   ·   自动纵轴                  #{self.sequence}')
        finally:
            p.end()
        self.setPixmap(pix)
