# 第三方素材与许可

本仓库代码以 MIT 发布（见 [LICENSE](../LICENSE)）。下面这些**素材**不是 MIT，单独列出。

## `docs/preview.jpg`

- **作品**：Caminandes: Gran Dillama（Blender Institute 开放电影）
- **版权**：© Blender Foundation
- **许可**：Creative Commons Attribution 3.0（CC-BY 3.0）
  <https://creativecommons.org/licenses/by/3.0/>
- **来源**：<https://caminandes.com/> ｜ 文件下载自 <https://download.blender.org/demo/movies/>
- **修改**：从影片中取 6 个时间点的画面，缩放后拼成一张带时间码的 contact sheet（派生作品）
- **用途**：仅用于 README 演示 `video_frames` 的拼图功能

## `test/sample-*`

测试用的样例文件是**现场生成**的，不含任何第三方素材：

- `test/sample-zh.wav` —— `test/selftest.ps1` 用 Windows SAPI 合成
- `test/sample-hardsub.mp4`、`test/sample-subs.mkv`、`test/sample.srt` —— `test/make-sample.py` 用 Pillow 绘制画面 + 合成字幕

重新生成：`python test/make-sample.py`。

## 运行时依赖

插件本身不含任何二进制；`setup.ps1` 在安装时从 PyPI 拉取以下依赖，它们的许可证各自独立：

| 依赖 | 许可 |
|---|---|
| faster-whisper | MIT |
| PyAV | BSD-3-Clause |
| Pillow | HPND / MIT-CMU |
| imageio-ffmpeg（含 FFmpeg 构建） | BSD-2-Clause（FFmpeg 本身为 LGPL/GPL，视构建而定） |
| rapidocr-onnxruntime | Apache-2.0 |
| yt-dlp | Unlicense |

Whisper 权重由 `setup.ps1` 下载（Systran/faster-whisper-small），同样不随仓库分发。
