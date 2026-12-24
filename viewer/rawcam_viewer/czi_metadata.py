"""Self-contained recording metadata and a reader for Rawcam CZI files."""

import base64
import csv
import gzip
import io
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from pylibCZIrw import czi

INDEX_KEY = "RawcamFrameIndexGzipBase64"
SCENES_KEY = "RawcamCameraScenes"
SESSION_KEY = "RawcamRecordingJson"
CAPTURE_SYSTEM = "Rawcam R1"
INTEGER_COLUMNS = {
    "frame",
    "sequence",
    "timestamp_ns",
    "timestamp_flags",
    "source_gap_before",
    "overflow_before",
    "sampled_before",
    "sequence_reset_before",
    "first_missing_sequence",
    "observed_ns",
    "offset",
    "payload_bits",
    "crc32",
    "terminal",
    "settings_revision",
    "change_ns",
    "readback_ns",
    "transition",
    "readback_valid",
    "exposure_code",
    "module_fps",
    "hcg",
    "black_level",
    "digital_clamp",
    "hflip",
    "vflip",
    "test_pattern",
    "pattern_width",
    "hblank",
    "vblank",
    "restart_before",
    "warmup_skipped_before",
}


def encode_index(index_path):
    return base64.b64encode(gzip.compress(index_path.read_bytes(), mtime=0)).decode(
        "ascii"
    )


def attributes(session, index_path=None):
    index = {INDEX_KEY: encode_index(index_path)} if index_path else {}

    return {
        "RawcamMetadataVersion": session.get("settings_version", 1),
        "CaptureSystem": CAPTURE_SYSTEM,
        "CapturePlatform": "RK3576",
        SESSION_KEY: json.dumps(session, ensure_ascii=False, separators=(",", ":")),
        **index,
    }


def gray_display_settings(bits):
    """Standard display metadata used by CZI viewers for the grayscale channel."""
    return {
        0: czi.ChannelDisplaySettingsDataClass(
            True,
            czi.TintingMode.Color,
            czi.Rgb8Color(255, 255, 255),
            0.0,
            ((1 << bits) - 1) / 65535,
        )
    }


def camera_label(track):
    port = track["camera"].upper()
    model = track["model"]
    nickname = track.get("nickname")
    return f"{port} · {nickname} ({model})" if nickname else f"{port} · {model}"


def write_scene_names(path, tracks):
    """Add standard CZI scene names without changing the image subblocks."""
    with czi.edit_czi(str(path)) as editor:
        root = ET.fromstring(editor.read_metadata_xml())
        parent = root.find("./Metadata/Information/Image/Dimensions")
        if parent is None:
            raise ValueError("CZI 缺少图像维度元数据")
        scene_axis = parent.find("S")
        if scene_axis is None:
            scene_axis = ET.SubElement(parent, "S")
        scenes = scene_axis.find("Scenes")
        if scenes is None:
            scenes = ET.SubElement(scene_axis, "Scenes")
        existing = {scene.get("Index"): scene for scene in scenes.findall("Scene")}
        for i, track in enumerate(tracks):
            index = str(i)
            scene = existing.get(index)
            if scene is None:
                scene = ET.SubElement(scenes, "Scene", {"Index": index})
            scene.set("Name", camera_label(track))
        with editor.edit_session() as metadata:
            metadata.set_xml(ET.tostring(root, encoding="unicode"))


def has_frame_index(path):
    with czi.open_czi(str(path)) as reader:
        return any(f"<{key} " in reader.raw_metadata for key in (INDEX_KEY, SCENES_KEY))


def output_path(root, camera):
    path = root / f"{camera}.czi"
    if path.exists() and not has_frame_index(path):
        return root / f"{camera}-indexed.czi"
    return path


def read_metadata(path):
    """Read recording settings, the saved-frame index and events from a CZI."""
    with czi.open_czi(str(path)) as reader:
        saved = reader.custom_attributes_metadata or {}
    recording = json.loads(saved[SESSION_KEY])
    common = {
        "recording": recording,
        "capture_system": saved.get("CaptureSystem"),
        "capture_platform": saved.get("CapturePlatform"),
    }
    if SCENES_KEY in saved:
        cameras = {}
        for scene, port in enumerate(json.loads(saved[SCENES_KEY])):
            cameras[port] = {
                **common,
                **read_index(saved[INDEX_KEY + port], port),
                "scene": scene,
            }
        if len(cameras) == 1:
            return next(iter(cameras.values()))
        return {**common, "cameras": cameras}
    return {**common, **read_index(saved[INDEX_KEY], saved["CameraPort"])}


def read_index(encoded, port):
    index = gzip.decompress(base64.b64decode(encoded, validate=True)).decode("utf-8")
    frames, events = [], []
    for row in csv.DictReader(io.StringIO(index, newline="")):
        row = {
            key: int(value)
            if key in INTEGER_COLUMNS and value not in (None, "")
            else value
            for key, value in row.items()
        }
        terminal = row.get("terminal") == 1
        if not terminal:
            if "settings_revision" in row:
                # No per-frame embedded sensor tags. Never treat an unsettled
                # register readback as the exposure of the image being read.
                stable = bool(row["readback_valid"] and not row["transition"])
                for key in ("exposure_us", "gain_db"):
                    field = "readback_" + key
                    row[field] = float(row[field]) if row[field] else None
                    row[key] = row[field] if stable else None
                row["settings_status"] = "stable_readback" if stable else "uncertain"
                for key in INTEGER_COLUMNS:
                    if row.get(key) == "":
                        row[key] = None
            frames.append(row)
        if terminal or any(
            row.get(key)
            for key in (
                "source_gap_before",
                "overflow_before",
                "sampled_before",
                "sequence_reset_before",
                "transition",
                "restart_before",
            )
        ):
            events.append(row)
    return {
        "camera_port": port,
        "timestamp_ns": [frame["timestamp_ns"] for frame in frames],
        "frames": frames,
        "events": events,
    }


def napari_get_reader(path):
    if (
        isinstance(path, str)
        and Path(path).suffix.lower() == ".czi"
        and has_frame_index(path)
    ):
        return napari_read
    return None


def show_metadata_after_open(layers):
    """Open the dock after napari has added the layers returned by the reader."""
    if not layers or "napari" not in sys.modules:
        return
    from napari import current_viewer
    from qtpy.QtCore import QThread, QTimer
    from qtpy.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None or QThread.currentThread() != app.thread():
        return
    viewer = current_viewer()
    if viewer is None:
        return
    frame_indexes = {
        id(properties["metadata"]["frames"]) for _, properties, _ in layers
    }

    def show():
        if not any(
            id(layer.metadata.get("frames")) in frame_indexes for layer in viewer.layers
        ):
            return
        dock, _ = viewer.window.add_plugin_dock_widget(
            "rawcam-viewer", "Metadata", area="bottom"
        )
        dock.show()

    QTimer.singleShot(0, show)


def napari_read(path):
    import dask.array as da
    import numpy as np

    metadata = read_metadata(path)
    layers = []
    x_offset = 0
    for item in metadata.get("cameras", {"single": metadata}).values():
        layer = _napari_layer(path, item, da, np, x_offset)
        layers.append(layer)
        x_offset += layer[0].shape[-1] + 32
    show_metadata_after_open(layers)
    return layers


def _napari_layer(path, metadata, da, np, x_offset):
    track = next(
        t
        for t in metadata["recording"]["tracks"]
        if t["camera"].upper() == metadata["camera_port"]
    )
    height, width = track["height"], track["width"]
    count = len(metadata["frames"])

    def read_frame(block, block_info=None):
        start = block_info[None]["array-location"][0][0]
        with czi.open_czi(str(path)) as reader:
            return reader.read(
                plane={"T": start, "C": 0}, scene=metadata.get("scene")
            ).reshape(1, height, width)

    data = da.empty((count, height, width), chunks=(1, height, width), dtype=np.uint16)
    data = data.map_blocks(
        read_frame, dtype=np.uint16, meta=np.empty((0, 0, 0), np.uint16)
    )
    name = track["camera"].upper()
    if track.get("nickname"):
        name += " · " + track["nickname"]
    return (
        data,
        {
            "name": name,
            "metadata": metadata,
            "translate": (0, 0, x_offset),
            "contrast_limits": (0, (1 << track["bits"]) - 1),
        },
        "image",
    )
