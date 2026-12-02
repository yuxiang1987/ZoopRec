# V01 Windows 采集验证

采集探针使用 WGC／D3D11 取得窗口 BGRA 帧，以 WASAPI 共享模式读取 Windows 默认录音端点。按 P01 操作前，把默认输入设为麦克风阵列。探针只保留命中所选顶层窗口的真实左键按下，按键 `M` 仅由测试页处理。每轮就绪后，首次点击目标窗口会启动 30 秒录制，该次点击仅用于启动。

## 构建和录制

在仓库根目录运行 `tools\v01\build.cmd`。需要 Visual Studio C++ x64 Build Tools 和 Windows SDK。检查工具用 Python 3 标准库。

在独立浏览器窗口打开 [录制测试页](../../design/w1/zooprec-v01-fixture.html)，关闭重复测试页。窗口保持非最大化并控制在约 1000 × 700 物理像素，预留足够的输出空间。终端与目标窗口分开放置。每次刷新测试页并指定一个新目录。

也可以在 Windows 文件资源管理器里双击 `record-fixture.cmd`。它使用已编译的采集探针，为每轮创建不同的 `out/fixture-*` 目录，并在录制结束后保留终端中的结果和路径。

```powershell
tools\v01\out\capture.exe --fixture tools\v01\out\fixed-150
tools\v01\out\capture.exe --fixture tools\v01\out\fixed-100
tools\v01\out\capture.exe --fixture tools\v01\out\cross-100-to-150
```

依次从 150% 主屏、100% 副屏和 100% 副屏开始。终端的 `Armed` 行显示所选窗口当前 DPI，跨屏轮开录前应显示 `Target DPI: 96 (100%)`。点击测试页中央「点这里开始录制」，随后以页面计时和终端录制状态为参考。第 2 秒按 `M`，第 8 秒点「打开设置」，第 20 秒点「应用设置」，第 28 秒再按 `M`。第三轮在第 12–17 秒把窗口从副屏移到主屏，再继续点击，终端应显示 `Target DPI changed: 96 -> 144`。两个同步标记前后留出安静间隔，便于辨认键声。具体操作见 [P01 脚本](../../docs/w1-acceptance-prep.md)。

## 素材和时间轴

| 文件 | 内容 |
|---|---|
| `video.bgra`、`frames.csv` | 无头、逐帧紧密排列的 BGRA。按帧索引的字节偏移和尺寸读取，每行步长为宽 × 4。保留 WGC 的实际可变帧间隔。帧 PTS 相同时按文件偏移保持交付顺序。 |
| `audio.pcm`、`audio-format.bin` | 按设备混音格式排列的原始麦克风采样，以及完整的 WAVEFORMATEX 与扩展字段。 |
| `audio-packets.csv` | 每包字节偏移、采样帧数、设备采样位置、共同 QPC 值及标志。时间戳无效的包保留采样与标志，`pts_us` 留空。 |
| `geometry.csv`、`clicks.csv` | 观察到的 DWM 窗口物理边界与 DPI，以及点击时读取的边界、屏幕点、归一化点。点击时间由钩子收到时的 QPC 减去输入消息时钟的排队时间估算。 |
| `audio-endpoint.txt`、`session.txt` | 实际音频端点及格式、录制起点和停止时刻、已知丢弃帧、窗口关闭和光标设置。 |

所有 `pts_us` 以同一录制起点计，音频包可能跨过窗口素材的末尾。下游按实际 PTS 对齐并裁切。尺寸变化时重建帧池。探针按实际纹理尺寸校验内容区域，仅拷贝完整的内容帧。尺寸不符的帧计入已知丢弃，纹理小于内容的过渡帧另计。WGC 帧池可能丢弃未交付给探针的帧，时间间隔也可能来自静止画面。 [WGC 尺寸变化](https://learn.microsoft.com/en-us/windows/apps/develop/media-authoring-processing/screen-capture) · [WGC 帧时间戳](https://learn.microsoft.com/en-us/uwp/api/windows.graphics.capture.direct3d11captureframe.systemrelativetime) · [WASAPI 采样位置](https://learn.microsoft.com/en-us/windows/win32/api/audioclient/nf-audioclient-iaudiocaptureclient-getbuffer)

## 检查与留证

```powershell
python tools\v01\inspect_capture.py tools\v01\out\fixed-150
```

检查每轮输出的设备、两个点击、DPI、音频中断及无效时间戳。脚本检查字节索引与视频 PTS 顺序，导出麦克风 WAV 和点击前后参考帧；帧尺寸与 DWM 边界一致才画点击十字。打开参考帧确认按钮命中，并记录最近前后帧的时间差及按钮何时发生可见变化。对画面中的光标做实查，并与探针的光标设置结果对照。

在 `frames.csv` 中寻找 START、END 首次出现的帧，用 `--frame N` 抽查，帧序号从 0 开始。打开 `review/microphone.wav` 的波形，确认两个可辨认的键声起始采样号。分别用 `--sync 帧号 采样号` 计算音画偏差，采样号为从 WAV 起点计的零基采样帧索引。记录三轮实测结果、设备和驱动版本，并以可交接的路径保留源素材及证据。可辨认度不足或跨屏边界不一致时保留失败样本，说明原因后复测。
