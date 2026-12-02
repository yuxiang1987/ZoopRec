# V03 离线合成与编码回退

在 Windows x64 的仓库根目录运行。需要 Python 3、Pillow、NumPy 和同一 FFmpeg 构建的 `ffmpeg`／`ffprobe`。输入为本机 V01 自动同步测试，包含 30 秒真机录屏、麦克风原始数据、时间索引、点击和频率已知的 START／END 标记。输出目录需事先不存在。

```powershell
python tools/v03/probe.py tools/v01/out/automation-sync-final tools/v03/out/d3d12-repro --hardware d3d12
python tools/v03/probe.py tools/v01/out/automation-sync-final tools/v03/out/nvenc-repro --hardware nvenc
```

## 交付物

| 路径 | 样片 | 预览基准／成片 | 证据 |
|---|---|---|---|
| D3D12 硬件编码 | [MP4](out/hardware-intra-2026-12-02/sample.mp4) | [六个时刻的对照图](out/hardware-intra-2026-12-02/comparison.png) | [编码日志](out/hardware-intra-2026-12-02/h264_d3d12va.log) · [媒体探测](out/hardware-intra-2026-12-02/ffprobe.json) |
| NVENC 失败后软件回退 | [MP4](out/software-fallback-2026-12-02/sample.mp4) | [六个时刻的对照图](out/software-fallback-2026-12-02/comparison.png) | [NVENC 失败日志](out/software-fallback-2026-12-02/h264_nvenc.log) · [软件编码日志](out/software-fallback-2026-12-02/libx264.log) · [媒体探测](out/software-fallback-2026-12-02/ffprobe.json) |

MP4、对照图和详细日志存于本机 `out/`，可从保留的 V01 样本重建。结构化证据含成片 SHA-256、编码尝试、抽帧结果和同步估算。 [运行数据](run-2026-12-02.json)

## 实测

环境为 Windows 11 x64 22631，RTX 3060 Laptop GPU 546.92，FFmpeg 9.0.2 essentials，Python 3.14.8、Pillow 12.3.0、NumPy 2.5.4。

- 两份样片均为 30 秒、1920×1080、30 fps、900 帧 H.264，附 48 kHz 双声道 AAC。用 ffprobe 核对封装和轨道，再用 FFmpeg 完整解码音视频。发布文件名只在校验通过后生成。
- 默认 D3D12 多帧实验曾报 `Encode failed 16`。当前用全帧内模式（`-g 1 -bf 0 -async_depth 1`）跑通 900 帧，样片约 23.3 MB。NVENC 实际因 API 13.1／12.1 不匹配打开失败，探针重跑软件编码，样片约 1.24 MB。体积受编码参数影响，两个结果用于验证可行性与回退。 [默认 D3D12 失败日志](out/d3d12-2026-12-02/h264_d3d12va.log)
- 在 30 fps 时间栅格按源 PTS 取最近不晚于该时刻的帧，首帧前填黑。两个点击各启用 1 秒的 1.25× 裁切。点击到成片首个采用该事件之后源帧的间隔为 31.351 ms、27.661 ms。两处焦点附近 48×48 特征块在预览基准和两份解码帧间的估计位移均为 (0, 0) px。
- 独立复测在源帧 322／638 发现按钮或状态区第一次持续变化，分别晚于点击 73.989／70.236 ms。两份成片的变化同在第 163／321 帧（帧号从零起算），分别晚 98.018／94.328 ms。该延迟包含原始画面的状态变化延迟和 30 fps 取帧延迟，超过一个输出帧周期。
- 从 WASAPI 包索引拟合设备采样位置到共同时间轴，保留起点偏移并按拟合速率重采样，包时间拟合最大残差约 0.509 ms。以 10 ms 加窗频带幅值、1 ms 步进，在标记前 100 ms 至后约 280 ms 的窗口估计 1000／1550 Hz 短音起点。对齐源 PCM 和两份解码 AAC 使用同一方法。

| 同步标记 | 原始画面 PTS | 导出首次可见 | 源音频晚于画面 | 两份成片音频晚于画面 | 导出前后偏差之差 |
|---|---:|---:|---:|---:|---:|
| START | 2.259400 s | 2.266667 s | 194.0 ms | 186.7 ms | −7.3 ms |
| END | 27.075526 s | 27.100000 s | 177.0 ms | 152.5 ms | −24.5 ms |

两版成片检出的短音时刻在 1 ms 步进下与对齐源 PCM 一致。偏差之差与画面量化到 30 fps 网格的延迟相符。源与成片的绝对偏差仍超过 TDD 的 80 ms 工程目标。本样本使用浏览器播放短音再由默认麦克风接收，播放和采集时延尚未分离，V01 物理键声仍待验收。

预览基准是使用同一合成器按对应时刻重新生成的编码前画面。当前验证覆盖这一份固定 DPI 样本、单份合成器与本机编码器；实际编辑器预览、硬编常规 GOP 兼容性及最终分发构建待 V04／M1 验证。本机 FFmpeg 探针构建启用 GPL，分发方案需另行评估。

## 独立复核

2026-12-02，运镜与渲染负责人角色 `v03review` 重新完整解码两份 MP4，确认各有 900 个视频展示时间戳，音视频轨均为 30.000 秒。目视通过六个时刻的预览基准与成片对照，并从实际解码帧确认 START／END 首次出现在零基第 68／813 帧。独立使用 20 ms FFT 窗口与 2 ms 步进，对照邻近频段估算短音起点，两份成片均与对齐源音频在 2 ms 分辨率内一致，音频晚于成片画面约 187／154 ms。V03 可行性验证通过，可交 V04。V01 的物理同步、常规 GOP 硬件编码兼容性和 M1 联验仍待后续完成。
