# clipchamp-tts

给 Codex、Claude 等 Agent 使用的跨平台 Clipchamp 文字转语音 Skill。直接通过 Python **Playwright** 驱动独立持久化 **Chrome Profile**，选择语言和声音、输入文本，并将纯音频导出为 `.m4a`。

- **零 opencli / 零浏览器扩展依赖**：不需要安装 OpenCLI 或 Browser Bridge 扩展。
- **独立持久化 Profile + 跨进程文件锁**：使用独立 Chrome 用户数据目录（不与日常 Chrome 冲突），通过内核文件锁（`flock` / `msvcrt.locking`）防止并发写坏 profile。
- **有头后台运行、随时可聚焦**：始终以有头 Chrome 运行（不使用 headless），默认 `--window-mode background`（macOS 自动切回原前台应用让 Chrome 留在第二层；Linux XWayland 置底/最小化归还焦点），不打断当前工作，随时可从 Dock / `Alt+Tab` / `Cmd+Tab` 聚焦到第一层查看操作。
- **原生下载捕获**：使用 Playwright `expect_download` 直接接管 `.m4a` 导出文件并用 `ffprobe` 校验音轨和正时长。

它使用 Clipchamp 在线服务，不提供离线模型或 Azure Speech API。首次查询没有缓存的语言、刷新声音列表、查询声音设置或生成音频时，会在 Clipchamp 创建一个新项目，不会自动删除。

## 环境要求

- Python 3.10+、[Playwright](https://playwright.dev/python/)（`pip install playwright`）
- 本机 Google Chrome（推荐，Playwright 通过 `channel="chrome"` 直接驱动）或 `playwright install chromium`
- [FFmpeg](https://ffmpeg.org/)（`generate` 需要 `ffprobe`）

## 安装与首次登录

```bash
# 1) 安装 Python 依赖
pip install playwright

# 2) 克隆并软链到全局 skills 目录
git clone git@github.com:kowloonzh/clipchamp-tts.git ~/workspace/openskills/clipchamp-tts
ln -s ~/workspace/openskills/clipchamp-tts ~/.agents/skills/clipchamp-tts

# 3) 环境检查
python3 ~/.agents/skills/clipchamp-tts/scripts/clipchamp_tts.py doctor

# 4) 首次登录并保存持久化 profile（默认 ~/.local/share/clipchamp-tts/profile_default）
python3 ~/.agents/skills/clipchamp-tts/scripts/clipchamp_tts.py login
```

登录过程中的验证码或二次验证由用户本人完成；若遇到受控浏览器登录被拒，脚本会自动回退为裸系统 Chrome（也可直接传 `--bare`），登录完成后关闭窗口即可保存登录态。之后可用 `doctor --check-session` 验证在线登录态。

## 直接使用 CLI

查询默认语言的声音缓存（离线读取，不需要浏览器或 `ffprobe`）：

```bash
python3 scripts/clipchamp_tts.py voices
```

仓库附带一份中文普通话声音快照，`voices` 优先读取对应语言的本地缓存，再回退到该快照。其他语言首次查询会访问 Clipchamp 并保存结果。需要在线更新时运行：

```bash
python3 scripts/clipchamp_tts.py voices --refresh
python3 scripts/clipchamp_tts.py voices --language '语言名称' --refresh
```

缓存按语言保存在 `${XDG_CACHE_HOME:-~/.cache}/clipchamp-tts/voices/`。切换微软账号后建议刷新，因为声音可用性可能不同。生成时仍会核对网页中实际选中的声音。

生成配音：

```bash
python3 scripts/clipchamp_tts.py generate \
  --voice 'Yunxi Dragon HD Flash Latest' \
  --text '你好，欢迎收听。' \
  --output ./voiceover.m4a
```

从 UTF-8 文件读取较长的稿件，并显式选择语言：

```bash
python3 scripts/clipchamp_tts.py generate \
  --language '中文（普通话，简体）' \
  --voice 'zh-CN-Yunxi-DragonHDFlashLatestNeural' \
  --text-file ./narration.txt \
  --output ./voiceover.m4a
```

### 情感、声调和速度

先查询某个声音在当前 Clipchamp 界面中提供的选项（此命令需要浏览器并会新建项目）：

```bash
python3 scripts/clipchamp_tts.py settings --voice 'Yunxi Dragon HD Flash Latest'
```

使用实际返回的情感和声调名称，并按倍数指定语速，例如：

```bash
python3 scripts/clipchamp_tts.py generate \
  --voice 'Yunxi Dragon HD Flash Latest' \
  --emotion '高兴' --pitch '高' --speed 1.1 \
  --text '你好，欢迎收听。' --output ./expressive.m4a
```

### 窗口模式与环境变量

所有浏览器子命令均支持 `--window-mode`（始终有头运行，不用 headless）：

- `background`（默认）：macOS 切回原前台应用让 Chrome 停在第二层；Linux XWayland 置底/最小化归还焦点，随时可聚焦到第一层。
- `minimized`：启动后立即通过 CDP 最小化到任务栏 / Dock。
- `foreground`：前台打开，方便现场排查页面变化。

| 环境变量 | 说明 |
| --- | --- |
| `CLIPCHAMP_TTS_HOME` | 默认数据目录（Linux 默认 `~/.local/share/clipchamp-tts`，macOS 默认 `~/Library/Application Support/clipchamp-tts`） |
| `CLIPCHAMP_TTS_PROFILE` | 覆盖默认持久化 profile 路径 |
| `CLIPCHAMP_TTS_WINDOW_MODE` | 有头窗口模式：`background`（默认）、`minimized`、`foreground` |
| `CLIPCHAMP_TTS_WINDOW_POSITION` | 可选窗口位置 `X,Y` |
| `CLIPCHAMP_TTS_PROXY` | 可选浏览器代理地址 |
| `CLIPCHAMP_TTS_LEASE_WAIT_SECONDS` | profile 被其他任务占用时的最长排队等待秒数（默认 `0` 快速失败） |
| `CHROME_BINARY` | 裸 Chrome 登录回退时手动指定 Chrome 可执行文件路径 |

## 文件结构

```
SKILL.md                 Agent skill 定义
README.md                使用与维护文档
data/
  voices-zh-CN.json      中文普通话声音快照
scripts/
  browser.py             Playwright 持久化 Chrome Profile 管理、跨进程锁与跨平台后台窗口控制
  clipchamp_tts.py       Clipchamp CLI（login / doctor / voices / settings / generate）
tests/
  test_clipchamp_tts.py  单元测试
```
