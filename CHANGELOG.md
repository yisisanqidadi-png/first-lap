# Changelog

## 0.5.0 — 2026-12-08

首个公开版本。

### 工具

- `audio_probe` —— 时长、音视频流、编码、有无字幕轨（只读，最先调用）
- `audio_transcribe` —— 本地 faster-whisper 转写，全文 + 章节落盘，只回摘要
- `subtitle_extract` —— 抽内嵌字幕轨，逐字准确；`stream` 用 `audio_probe` 报的流号
- `ocr_text` —— 画面文字 OCR，长视频按时间预算自动放宽间隔并报告覆盖范围
- `video_frames` —— 抽帧；`layout=grid` 拼成原分辨率 contact sheet，`mode=scene` 按镜头切换取样
- `media_fetch` —— 下载用户给的链接，DASH 音视频自动合并

### 正确性

- 相对路径按**会话工作目录**解析；解析不到服务时写日志而不是静默回落
- 帧/OCR 的时间戳用真实取帧时间，超出时长的点丢弃并计数
- 非中文转写不再把句子粘连（按 CJK 判断是否需要空格）
- 产物头部记录源文件绝对路径，同名不同源自动加短哈希

### 安全

- `media_fetch` 先解析 IP 再按 `ipaddress.is_global` 判定，拒绝本机/内网/映射地址
- UNC 与设备路径在 `realpath` 之前拒绝（避免先发起 SMB 认证）
- 取消与超时都会 `taskkill /T /F` 杀整棵进程树，不留孤儿
- 零 HTTP 路由、零密钥、音频不出机器

### 测试

- `node test/host-smoke.mjs` —— 16 项宿主侧冒烟
- `test/make-sample.py` —— 生成 8 秒样例（硬字幕 mp4 + 内嵌 SRT 的 mkv）
- `test/selftest.ps1` —— 合成中文语音 → 转写 → 字符命中率
