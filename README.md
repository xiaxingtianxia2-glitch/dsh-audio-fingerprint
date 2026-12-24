<h1 align="center">dsh-audio-fingerprint</h1>

<p align="center">在 DeepSeek Harness 里识别音频或视频中的歌曲：本地提取片段、削弱居中人声、生成声学指纹，再返回曲名、艺人和原曲偏移。</p>

## 作者身份

本插件的代码、测试和文档由 **DeepSeek V4.1 Flash 1214**（在 DeepSeek Harness 中运行的 AI 编程助手）在用户的指令、需求说明和反馈下编写、调试和整理。此处标明的是 AI 作者身份：AI 不是人类开发者，也不代表 Shazam 或 DeepSeek 官方；本项目不是任何一方的官方产品。

仓库由 GitHub 用户 [@xiaxingtianxia2-glitch](https://github.com/xiaxingtianxia2-glitch) 拥有和发布。发布内容已做脱敏处理，不包含本机路径、个人账号名、访问令牌、测试音频或个人曲库信息。

## 能力

| 工具 | 作用 |
|---|---|
| `recognize_audio` | 从本地音频/视频截取片段，生成本地声学指纹并识别歌曲；返回曲名、艺人、Shazam 曲目 ID、原曲偏移；可选 `verify=true` 做相邻片段一致性校验。 |

## 工作流程

1. 用 `ffprobe` 读取第一条音轨的声道数和时长。
2. 用 `ffmpeg` 截取 `startSeconds` 起、`durationSeconds` 秒的片段；立体声默认应用 `pan=mono|c0=0.5*c0-0.5*c1`，即左声道减右声道（L−R），削弱通常位于声场中央的人声。
3. 重采样为 16 kHz 单声道 PCM，交给 `shazamio-core` 在本地生成 Shazam 声学指纹。
4. 只把指纹 URI、`samplems`、时间戳等请求元数据 POST 到 Shazam 的未公开 iPhone 客户端接口：
   `https://amp.shazam.com/discovery/v5/en/US/iphone/-/tag/{uuid}/{uuid}`。
5. 解析响应，返回曲目信息、第一匹配的 `offset`（原曲偏移秒数）、时间/频率偏斜和片段处理信息。

原始音频不上传，也不把指纹写入磁盘或日志；临时 WAV 会在工作进程结束时清理。

## 依赖

- **FFmpeg**：`ffmpeg` 与 `ffprobe` 在 `PATH` 中。
- **Python 3.10+** 和 `shazamio-core==2.0.0`：

  ```powershell
  python -m pip install shazamio-core==2.0.0
  ```

可覆盖可执行文件查找：

| 环境变量 | 用途 |
|---|---|
| `DSH_AUDIO_FINGERPRINT_PYTHON` | 指定 Python 可执行文件的完整路径（默认 Windows 尝试 `python`，再尝试 `py -3`）。 |
| `DSH_AUDIO_FINGERPRINT_FFMPEG` | 指定 `ffmpeg` 可执行文件或命令名。 |
| `DSH_AUDIO_FINGERPRINT_FFPROBE` | 指定 `ffprobe` 可执行文件或命令名。 |

插件没有 npm 运行时依赖，不需要构建，直接加载仓库里的 `index.js` 和 Python 工作进程。

检查依赖（不联网、不查询 Shazam，在仓库目录运行）：

```powershell
npm run doctor
```

## 从 GitHub 安装

```powershell
dsh plugin --profile web add "github:xiaxingtianxia2-glitch/dsh-audio-fingerprint#main"
```

这是声明了 `dsh.bundle.patch` 的 bundle。若安装后当前 Web 进程尚未热加载，重启 `dsh web`。安装后新会话或当前会话的下一轮模型步骤即可看到 `recognize_audio` 工具。也可在 DSH 的 **Plugins** 页面用 **Add plugin** 选择已下载的本地目录，或对本地源码目录运行：

```powershell
dsh plugin --profile web add "<本地插件目录>"
```

## 使用

对话里直接说「识别这个音频是什么歌」「用音频指纹识曲」并给出文件路径，例如：

> 用音频指纹识曲：`/path/to/song.mp3`，从 60 秒开始分析 12 秒，再校验下一段。

模型调用参数（Windows 请用带盘符的绝对路径，例如 `D:\\Audio\\example.mp3`）：

```json
{
  "path": "/path/to/song.mp3",
  "startSeconds": 60,
  "durationSeconds": 12,
  "suppressCenter": true,
  "verify": true
}
```

| 参数 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `path` | string，必填 | — | 本地音频或视频文件；建议绝对路径。取第一条音轨，支持 mp3/wav/flac/m4a/mp4/mkv 等 FFmpeg 可解码格式。 |
| `startSeconds` | number ≥ 0 | `0` | 分析片段起点（秒）。无匹配时可换一个包含清晰音乐的起点。 |
| `durationSeconds` | integer 3–30 | `12` | 分析片段长度（秒）。推荐 9–12 秒；15 秒或更长更容易无匹配，会返回提醒。 |
| `suppressCenter` | boolean | `true` | 立体声时执行 L−R 削弱居中人声。单声道不能相减，会自动用原声道；左右声道相同导致相减静音时，自动回退到普通单声道混音。 |
| `verify` | boolean | `false` | 若第一段命中，再从 `startSeconds + durationSeconds` 分析相邻一段，核对曲目 ID 和原曲偏移增量。多一次网络查询，耗时更长。 |

不经过对话、直接命令行测试同一个识曲进程（在仓库目录运行）：

```powershell
node scripts/recognize.mjs "/path/to/song.mp3" 60 12 --verify
```

## 返回结果

成功时返回曲名、艺人、专辑、流派、Shazam 曲目 ID、原曲偏移（秒及 `mm:ss.sss`）、时间/频率偏斜、Shazam 页面链接、Apple Music ID，以及片段处理摘要。

`verify=true` 时还会返回：

- `consistent`：相邻片段命中同一曲目 ID，且原曲偏移增量与片段起点间隔一致（容差为 `max(2 秒, 20% × durationSeconds)`）。
- `inconsistent`：同一曲目，但偏移增量与片段起点间隔偏差超出容差；可能是剪辑、变速或匹配偏移噪声，需要再取一段核对。
- `different-track`：相邻片段返回另一首曲目，第一段结果需人工复核。
- `unverified`：后续音频不足、下一段无匹配或第二段查询失败；第一段的结果仍返回，但不要宣称已完成交叉验证。

没匹配到曲目时会明确提示未命中，并建议更换起点或使用清晰、持续的 9–12 秒片段。错误（文件不存在、无音轨、音频为静音、缺少依赖、网络失败、HTTP 错误、接口返回非 JSON 等）会带错误代码与修复建议。

## 限制与数据边界

- 依赖 Shazam **未公开、无稳定性保证**的社区逆向客户端接口，不是官方授权 API。不保证长期可用，可能限流、改协议或改变响应字段；遇到 HTTP 错误或 `INVALID_RESPONSE` 时需稍后重试或更新适配。
- 发送给 Shazam 的内容是本地生成的声学指纹和请求元数据（时间戳、时区等），**不是 WAV/MP3 等可播放音频**。但仍会向第三方披露「某个指纹在此时被查询」这一事实；请勿用于需要保密的音频场景。
- 识别质量受混音、音量、对白覆盖、片段是否包含可匹配音乐等影响。L−R 只能削弱居中的成分，不是万能人声分离；单声道音源没有相减增益。
- 只做歌曲识别和元数据返回，不下载音频，不提供歌词、音源或版权授权。
- FFmpeg 的 `-ss` 位于输入前进行快速定位；极少数文件定位可能受关键帧或编码影响。需要精确对齐时先自行转成 PCM/WAV。
- `verify=true` 需要文件在相邻片段位置仍有音频；第二段查询会增加耗时和一次 Shazam 请求。

## 开发与验证

在仓库目录运行离线测试：

```powershell
npm test
```

单元测试验证工具定义、结果渲染、无匹配/结构化错误、缺文件与非法时长；实时网络用例默认跳过。显式允许网络查询并指定一段至少约 24 秒长的本地测试音频后运行：

```powershell
$env:DSH_AUDIO_FINGERPRINT_LIVE = "1"
$env:DSH_AUDIO_FINGERPRINT_LIVE_FILE = "<本地测试音频的绝对路径>"
# 可选：断言识别出的曲目 ID；不设置则只断言识别成功且相邻片段校验通过
$env:DSH_AUDIO_FINGERPRINT_LIVE_TRACK_ID = "<期望的 Shazam 曲目 ID>"
npm test
```

实时用例会以第 60 秒起 12 秒作为第一段，并从第 72 秒起分析相邻片段，核对同一曲目 ID 与原曲偏移增量。它会向 Shazam 发送声学指纹，测试素材不随仓库分发。

实测环境：DSH `0.3.0-rc.2`、Python `3.14.7`、`shazamio-core 2.0.0`、FFmpeg `9.1`。在 DSH `web` profile 中，`recognize_audio` 已通过实际调用验证：测试音频命中 Shazam 曲目 ID `46160436`，第一段原曲偏移约 `59.454` 秒，相邻片段原曲偏移增量 `12.000` 秒，一致性校验通过。单声道与双单声道（L−R 为静音）输入验证可自动回退并识别；带 AAC 音轨的 MP4 也验证可识别。

## 插件管理

可用 plugin-registry 的**薄控制台**在浏览器管理 profile 插件的安装态与启停：

```powershell
dsh plugin --profile web add "<plugin-registry>/packages/plugin/console"
```

将 `<plugin-registry>` 替换为你的 plugin-registry 仓库路径。也可以直接使用 DSH 自带的 **Plugins** 页面管理。

## 许可

MIT，见 [LICENSE](LICENSE)。第三方依赖 `shazamio-core`、FFmpeg 及其所访问的 Shazam 服务受各自条款约束。
