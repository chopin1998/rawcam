# Rawcam R1

Rawcam R1 是为 **Rockchip RK3576** 做的多相机 RAW 采集系统。板端负责采集、硬件编码预览和 SSD 录制，桌面 Viewer 通过 TCP 控制各路相机。录完可在电脑上导出 CZI 或 OME-Zarr，再用 napari 按照录制时间查看多路画面。

## 支持的相机

| 传感器 | 采集格式 | 控制 |
| --- | --- | --- |
| VEYE IMX462M | 1920 × 1080，单色 RAW10 | 独立曝光和增益，Viewer 显示实测采集帧率。帧率随曝光变化，短曝光可达 120 fps。 |
| IMX585M | 3840 × 2160，单色 SDR RAW12 | 独立曝光、增益和帧率，可访问驱动支持的转换增益、黑电平和测试图等设置。 |

界面中的 **CSI0、CSI1、CSI3** 对应 RK3576 的 RKCIF 节点。协议使用小写 `csi0`、`csi1`、`csi3`。编号随采集节点固定，拔掉一路不会改变其他通道的编号。Viewer 根据板端上报的相机型号显示控制选项。更换相机前先断电，并按[板端手册](server/RK3576.md)核对设备树和接线。

## 启动桌面 Viewer

在装有 `uv` 的 Linux 电脑上执行：

```sh
git clone -b feature/rk3576-multicam https://github.com/chopin1998/rawcam.git
cd rawcam/viewer
uv sync
uv run rawcam-viewer
```

在 Viewer 的连接栏填写板子的主机名或 IP 地址。首次启动尝试连接 `rawcam.local`，也可以直接改填实际地址，无需修改板端主机名。下次启动会自动连接上次成功连接的板子。选择对应通道即可预览、设置曝光和增益、抓拍无损原图。用「通道昵称」可以把通道标成波长或样品名称。

- **网络预览**默认使用 Rockchip MPP 硬编 H.265。IMX462 提供 1080p Best、Balanced 和 8/10-bit 无损模式，IMX585 提供 4K 等预览档位。采集帧率与网络预览帧率分别显示。
- **板端显示**可从 Viewer 选择板上已启用的显示输出，切换单路、双路或三路布局。板端画面叠加各路昵称、更新率、曝光和增益。
- **Diagnostics** 在画面上显示诊断信息，可查看行列均值，用于检查横纹和竖纹。

## 板端部署

先准备带对应相机驱动和固定设备树的 RK3576 系统。运行用户需要访问 V4L2 和 I²C 设备。网络预览依赖 GStreamer 与 Rockchip MPP 插件，板端显示可在 LXQt / Wayland 桌面下通过 XWayland 运行。构建依赖、内核前提和部署路径见 [板端手册](server/RK3576.md)。

在板上从仓库根目录构建：

```sh
make -C server rk3576 rk3576-stream
# 需要板端显示时
make -C server rk3576-display
```

随仓库提供的 systemd 用户服务使用 `~/code/rawcam/`，录像目录为 `~/code/rawcam/captures/recordings/`。将录像目录所在文件系统放到 SSD 上，并在 `~/code/rawcam/tcp.allow` 填入允许连接的客户端 IP。TCP 服务用于可信局域网，控制、预览和抓拍对应端口 5600、5601 和 5602。

## RAW 录制与导出

在 Viewer 点击「RAW 录制」，勾选要保存的通道。先用「试压缩」估计写入速率和可录时长。持续录制可设时长和帧率上限，短时高速采集可选 Burst 内存缓冲。实际可录帧率随相机设置、画面噪声、SSD 写入速度和温度变化。

录制时仍可调整相机参数。索引保存每路的纳秒时间戳、曝光和增益回读，以及丢帧、限帧跳过和调参过渡状态。停录后等板端完成保存，再从录像列表下载：

| 格式 | 适用场景 |
| --- | --- |
| 原始档 | 保留板端 `.rhc` 或 `.raw`、会话信息和帧索引。 |
| CZI | 每组录像一个文件，各路保存为独立场景。适合共享和 CZI 工作流。 |
| OME-Zarr | 每路保存为独立时间序列，支持按帧读取。勾选「Zarr 打包为 ZIP」可导出单个 `.ome.zarr.zip`。 |

CZI 和 OME-Zarr 在电脑端生成，保留原始像素码值。中断后选回同一个目标可续传。

## 在 napari 里看录像

在运行 napari 的 Python 环境中安装插件，从仓库根目录运行：

```sh
python -m pip install './viewer[napari]'
```

在 napari 里选择 **Rawcam** 读取器，可以打开 CZI、最外层的 `.ome.zarr` 目录或 `.ome.zarr.zip`。目录内的 `open.rawcam` 也可以直接打开。

**Metadata** 面板会自动打开，显示每路当前帧的曝光、增益、时间戳、丢帧和过渡状态。同一组录像的多个相机会按采集时间对齐，慢速通道会保持上一帧，直到下一帧抵达。点击「播放 1×」按录制经过的时间播放。这个对齐用于回放和分析，同步曝光需要硬件触发。

## 文档

- [板端部署、硬件依赖与 TCP 协议](server/RK3576.md)
- [Viewer、录制索引与导出格式](viewer/RK3576.md)
- [树莓派和 RK3399 的旧版文档](https://github.com/chopin1998/rawcam/blob/main/README.md)
