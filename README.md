# dsh-hearing

[![CI](https://github.com/yisisanqidadi-png/first-lap/actions/workflows/ci.yml/badge.svg)](https://github.com/yisisanqidadi-png/first-lap/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

给 DeepSeek Harness 装一对**本地耳朵和眼睛**：把音频/视频里的语音转成文字，把画面里的字读出来，再把视频抽成图片。

默认完全离线。唯一的联网入口是 `media_fetch`（你给链接时才用），且只访问你给的那个地址。

> **平台**：Windows 10/11（依赖 `setup.ps1`、路径围栏与 `taskkill /T`，暂不支持 macOS/Linux）。
> **前置**：Python 3.11、Node.js（随 DSH 提供）、首次构建约需下载 370 MB（依赖 + Whisper small 权重）。

![六帧拼成一张带时间码的 contact sheet（片段来自开放电影 Caminandes: Gran Dillama）](docs/preview.jpg)

> 示例画面来自 Blender 开放电影《Caminandes: Gran Dillama》（© Blender Foundation，CC-BY 3.0），
> 仅截取若干帧拼接用于演示；片尾的演职员表也正好演示了「画面文字识别」这个场景。
> 素材许可与第三方依赖清单见 [docs/CREDITS.md](docs/CREDITS.md)。

## 六个工具

| 工具 | 作用 | 副作用 |
|---|---|---|
| `audio_probe` | 时长、音视频流、编码、有无字幕轨 | 无（只读） |
| `audio_transcribe` | 本地 faster-whisper 转写，全文 + 章节落盘，只回摘要 | 写 `.dsh-hearing/out/*.transcript.md` |
| `subtitle_extract` | 抽内嵌字幕轨 → **精确文本**（不是 OCR）；`stream` 用 `audio_probe` 报的 `subtitle_streams[].index` | 写 `*.subtitle.md` |
| `ocr_text` | 画面文字 OCR（硬字幕/幻灯片/界面），按时间点；长视频自动放宽间隔**覆盖全片**，`sampling` 报实际间隔与覆盖位置 | 写 `*.ocr.md` |
| `video_frames` | 抽帧为 PNG；`layout=grid` 把多帧拼成**一张**带时间码的 contact sheet（每格保持原分辨率），一次 `read_image` 看完整段；`mode=scene` 按**镜头切换**取样（1 秒步长指纹比对，命中变化 + 最大空档补帧） | 写 `*.png` / `*.sheet.png` |
| `media_fetch` | 把链接下载到工作区（yt-dlp，拒内网），DASH 音视频**自动合并成一个文件** | 写 `.dsh-hearing/in/` |

路径参数可以传绝对路径，也可以传相对路径——相对路径按**会话工作目录**解析（与宿主
`read` / `pwsh` 同一基准），不是插件进程的 cwd；解析结果一律落进 `~/.dsh/logs/dsh-hearing.log`。

## 抗听错：三条路，按可靠性排序

```
音频/视频进来
  ├─ audio_probe            有字幕轨吗？时长多少？
  ├─ subtitle_extract       有 → 字幕原文，逐字准确（100%）
  ├─ audio_transcribe       没有 → 本地转写（有同音字风险）
  └─ ocr_text               画面有字 → 读出来，校对专有名词
        ↓
  用字幕/OCR 里的正确拼写回灌 audio_transcribe 的 context（术语表）
        ↓
  第二遍转写，同音字被纠正
```

这才是「抗听错」：**不是多一双眼睛，而是让耳朵能被眼睛纠正**。

典型用法：

```
用户发来一段会议录音
  → audio_probe     确认有音频流、时长、有无字幕
  → subtitle_extract / audio_transcribe
  → read            需要细节时读全文；先看「章节」再定点读
```

## 材料与判断的分工

插件只负责**把材料给准**：转写全文、精确字幕、OCR 文本、画面帧、时长与章节。
「值不值得看」「讲了什么」「给什么建议」是模型在材料上做的推理，不是插件的输出——
所以插件不提供 `evaluate` 之类的工具，它保证的是**判断时有完整的原文可读**，而不是替人下结论。

## 设计取舍

**为什么不用现成插件。** 市面上（`dsh-voice-input`、`dsh-ears`、`dsh-stt-input` 等十几个）都是**语音输入**：麦克风 → 填进输入框，服务的是用户打字。它们唯一的模型侧工具是诊断用的 `*_status`。没有一个让模型转写一个音频文件——那是本插件存在的理由。

**为什么零 HTTP 路由。** DSH 插件注册 `webServer` 路由时，这些路由不经过 GUI 的鉴权（实测过一个同类插件的 `/dsh-we/api/*`，裸访问就 200）。这个插件没有任何浏览器要问它的东西，所以干脆不注册路由：没有面，就没有未鉴权的面。

**为什么路径围栏读的是 `workspace.json`。** 那份登记表就是 GUI 里你看到的「工作区」，围栏跟它对齐，就不会出现「插件认的目录」和「你认的目录」两套边界。读不到就**拒绝**，不猜。

**为什么用 PyAV。** Windows 上装 ffmpeg 是额外负担，PyAV 的 wheel 自带 FFmpeg 库，解码和抽帧走同一套，装机零外部依赖。

## 安装

### 从 GitHub 安装（给用户）

> 仓库名是 `first-lap`，包名是 `dsh-hearing`——pnpm 按 package.json 里的名字安装，下面两条命令写的是仓库地址。

```powershell
# 1. 先构建运行时（一次）：venv + 依赖 + small 权重，约 370 MB
git clone https://github.com/yisisanqidadi-png/first-lap.git dsh-hearing
cd dsh-hearing
.\setup.cmd          # 双击也行；内部用 -ExecutionPolicy Bypass 绕过脚本策略

# 2. 装进桌面 profile（pnpm 会把它作为依赖拉下来）
dsh plugin --profile desktop add github:yisisanqidadi-png/first-lap
```

装完刷新或重启 DSH，新会话里就能调用这六个工具。

### 本地开发安装

```powershell
dsh plugin --profile desktop add <dsh-hearing 的绝对路径>
```

> 本地路径装的是 `link:` 符号链接（`~/.dsh/profiles/desktop/node_modules/dsh-hearing` 指向本目录），
> 所以改完 `lib/` 或 `py/` 重启 DSH 即生效，不用重装；工作区目录删了插件就失效。

### 开发与测试

```powershell
python test\make-sample.py     # 生成 8 秒样例（硬字幕 mp4 + 内嵌 SRT 的 mkv）
node test\host-smoke.mjs       # 16 项宿主侧冒烟（需要先跑过 setup）
.\test\selftest.ps1            # 端到端：合成中文语音 → 转写 → 字符命中率
```


## 运行时布局

```
~\.dsh\plugin-runtime\dsh-hearing\
├─ venv\                 Python 3.11 + faster-whisper 1.2.1 + av + pillow
├─ models\               Whisper 权重（small ≈ 244 MB）
└─ runtime.json          构建时间、版本、模型名
```

工作区里的产物：

```
<workspace>\.dsh-hearing\out\
├─ <文件名>.transcript.md    转写全文，带 [mm:ss] 段落时间戳
└─ <文件名>.NN.mmss.png      抽帧图片
```

## 路径解析与审计日志

- 绝对路径直接用；相对路径拼在**会话工作目录**上。取目录的顺序按「离 agent 越近越可信」排：
  `exec.agent.ctx.get('workingDirectory')` → `ctx.workingDirectory` → `ctx.get('workingDirectory')`，
  拿到服务后优先 `ensure(agent, signal)`（宿主自己的 fs 工具就是这么解析的，`get(session)`
  只读投影、投影没写时会回落到部署目录，等于一个「看起来对」的错目录）。
- 真拿不到服务时不静默：日志里写明是哪一步失败（缺 agent / 没服务 / ensure 抛错），
  相对路径才回落到进程 cwd。插件 ctx 看不见宿主服务是现实存在的情况，能解释比能猜重要。
- 每次解析都追加一行：原始输入、会话 cwd、最终绝对路径；被拒绝的调用也记（不存在 / 不是文件 / 越界）。
- `media_fetch` 先记「下载到 <目标目录>」再动手，失败追加「-> 失败：<原始异常>」；
  抛给用户的始终是 sidecar 的原始错误，不会被写日志的异常顶掉。
- 写日志的异常全部吞掉（`auditQuietly`）：日志坏了不能连累工具本身，也不能吞掉真正的故障。
  超过 1 MB 轮转成 `dsh-hearing.log.1`。

## 安全边界

- **音频不出机器**：解码和推理都在本机；运行时模型从本地目录加载（`local_files_only`）。
- **没有网络调用**：唯一的联网是 `media_fetch`（用户给出链接时）。`setup.ps1` 另需一次下载 wheel 和权重。
- **只下公网**：`media_fetch` 先把主机名解析成 IP，逐个别用 `ipaddress.is_global` 判定——`[::ffff:127.0.0.1]`、十进制 `2130706433`、`fc00::/7`、`100.64/10`、链路本地、解析到内网的域名都拒。DNS 答复在检查与下载之间理论上仍可变（rebinding），残余风险限于「用户自己给了那条链接」。
- **只用于你有权访问的内容**：`media_fetch` 是 yt-dlp 的壳，不绕过任何付费墙或登录；用它下载的素材，版权与目标站点条款由使用者负责。
- **拒绝 UNC / 设备路径**：`\\host\share\x`、`\\.\NUL`、`\\?\C:\...` 在解析前就拒——否则 Windows 会先建立 SMB 会话（泄露本机凭证）再谈围栏。
- **没有密钥**：不存在 API Key，也不需要凭证库。
- **没有常驻进程**：每次调用起一个短生命周期的 Python 进程，跑完退出；不注册自启动、不挂后台。
- **不做 shell 拼接**：`spawn(python, [script, ...args])`，路径只作为 argv 元素传。
- **路径围栏**：只接受已登记工作区内的**文件**；越界直接拒绝并列出允许的根目录。
- **超时与上限**：转写 1 小时硬超时，抽帧 5 分钟，OCR 900 秒（Python 侧 720 秒预算，超了会先收尾并报覆盖到哪），stdout 8 MB 上限；下载完成后按成品大小再核一次 2 GB 上限。
- **取消即杀进程树**：宿主中断工具调用时 `taskkill /T /F` 连同 yt-dlp / ffmpeg 子进程一起收掉，不留孤儿占 CPU、不锁 `.dsh-hearing/in`。
- **参数不静默降级**：`model` 只认 small / medium、`region` 只认 bottom / top / full，非法值直接报错；产物头部写明实际生效的模型与采样参数。
- **产物不互相覆盖**：转写/字幕/OCR 的产物头部记录源文件绝对路径，同名不同源时自动加短哈希区分。
- **不改宿主环境**：不 `setx`、不写全局环境变量；除 `~/.dsh/logs/dsh-hearing.log` 的审计行外不碰其他宿主文件。日志时间戳带本地时区偏移。

## 限制

- **CPU int8，本机实测约 3× 实时**：10.8 秒中文语音 3.5 秒转完（Ultra 5 225H，14 核）。10 分钟录音约 3–4 分钟。medium 档慢约 3 倍。
- **只有档位，没有加速**：Arc 核显没有 CUDA；OpenVINO / whisper.cpp SYCL 留到 v2。
- **转写不进会话记录**：全文在文件里，模型只看到摘要——这是为了让长录音不撑爆上下文。
- **OCR 以覆盖换密度**：1080p 每帧约 1–2 秒，43 分钟视频默认会从一个 2 秒间隔自动放宽到约 8.7 秒（300 帧上限），`sampling.interval_effective_s` 与 `covered_until_s` 写明实际值；要更密就用 `times` 分段跑。
- **拼图图很大**：`layout=grid` 不缩放，6 帧 1080p 就是 5760×2160、约 7 MB。它适合"一眼看完整段"，不适合读小字——要读字就用 `times` 单独取那一秒的全分辨率帧。
- **切点取样要花分析时间**：`mode=scene` 以 1 秒为步长逐点 seek + 指纹比对，43 分钟的视频大约要 2–3 分钟（上限 1200 个采样点，超长视频会自动加大步长）。它只决定"取哪几秒"，取帧本身仍是全分辨率。
- **抽帧是静止画面**：理解不了连续动作、交互过程和音画同步；需要声音就配 `audio_transcribe`。
- **同一次会话内的工具注册需要新会话生效**：宿主的工具表在会话启动时装载。

## 卸载

```powershell
dsh plugin --profile desktop remove dsh-hearing
Remove-Item -Recurse -Force "$HOME\.dsh\plugin-runtime\dsh-hearing"
```

## License

MIT
