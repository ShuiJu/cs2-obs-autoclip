# CS2-OBS-AutoClip v1.3.3

CS2-OBS-AutoClip 根据 CS2 官方 Game State Integration（GSI）事件和 OBS Studio 回放缓存自动保存高光。它跟踪你的 SteamID，在符合条件的回合结束时请求 OBS 保存录像，并将本地归档推迟到 CS2 退出后，减少游戏过程中的磁盘和编码开销。

工具不访问游戏内存、不注入游戏，也不安装额外的游戏编码器。普通模式默认保存单回合至少 3 次击杀的回放，搭档模式默认门槛为 2 次击杀；高置信度刀杀和 Zeus 击杀也会保存。

## 安装与首次使用

Windows 安装包支持 Windows 10/11 x64，安装到当前用户目录，无需管理员权限，也无需另装 Python。

1. 从 [Releases](../../releases/latest) 下载 `CS2-OBS-AutoClip-<版本>-windows-x64-Setup.exe`，可用 `Get-FileHash` 和随附的 `.sha256` 文件核对 SHA-256。
2. 安装 CS2 和 OBS Studio 28+。
3. 在 OBS 的 **工具 → WebSocket 服务器设置** 中启用 WebSocket v5 服务，并保留密码保护。
4. 在 OBS 的 **设置 → 输出** 中启用回放缓存，建议保留 `180` 秒，并确认缓存内存足够。回放文件名应包含日期和时间，保证每次保存使用唯一文件名，避免覆盖。
5. 启动 AutoClip，核对本机设置并确认安装 GSI。未检测到 CS2 时，在 **设置 → 安装 CS2 GSI** 中选择 `game/csgo/cfg`。
6. 重启 CS2，保持 OBS 打开，点击 **启动服务**。
7. 在 **设置 → 运行诊断** 中检查连接、回放缓存、存储和待恢复任务。

自动剪辑和手动精简依赖 FFmpeg 与 FFprobe。缺少工具时可以通过 WinGet 安装，也可以继续使用完整回放，已有录像不会被丢弃。

**回放保存提示音**　打开控制台或点击「设置 → 检测并配置本机」时，AutoClip 会检查本机 OBS 当前场景集合中的 `replay_sound.lua`。已注册的脚本保持原样。缺少脚本时，退出 OBS 后再执行一次检测即可自动安装。下次启动 OBS 后，每次回放保存成功都会响一声。

### 窗口与服务状态

- 控制台默认使用深色主题。点击 **设置 → 切换浅色主题** 或 **切换深色主题** 即时切换，重新打开时保留选择。
- Windows 系统托盘图标默认关闭。在 **设置 → 偏好设置** 中启用后，关闭窗口会隐藏到托盘。单击图标恢复窗口，右键可启停服务或退出控制台。
- 关闭窗口不会停止后台服务，结束值守需要点击 **停止服务**。
- 窗口可见时每 `2` 秒刷新一次。最小化或隐藏到托盘时暂停轮询，图标保留最近一次状态，恢复窗口时立即刷新一次。
- 修改后台服务配置后停止并重新启动服务即可，无需重开窗口。
- **设置 → 偏好设置** 可调整普通模式和搭档模式的击杀门槛、剪辑方式、画面冻结提示音、原片清理、高光目录及 Windows 登录启动。
- 登录启动使用当前用户的计划任务。手动停止服务不会取消下次登录启动，GUI 中的登录任务会保持启用，直到取消选择。
- 切换高光目录前，先等旧目录的待处理任务完成。

## 从旧版升级

先停止旧服务并关闭旧窗口，再运行安装包覆盖安装。已有配置和录像会保留，升级后未设置提示音的旧配置会自动使用「默认提示音」，无需手动修改。

从 v1.0.0 升级时，非空的 `[timing] trim_mode` 仍按原优先级迁移，`exclusive_replay_saves` 和 `trigger_on_round_end` 会被忽略。

新版默认在安全剪辑后清理符合条件的 OBS 原片。需要同时保留原片和剪辑版时，先在偏好设置中关闭原片清理。

## 默认保存规则

默认 GSI 端点为 `http://127.0.0.1:43120/gsi`。热身回合默认跳过，允许以下模式：

```toml
allowed_modes = ["competitive", "premier", "scrimcomp5v5", "wingman", "scrimcomp2v2", "casual"]
```

| 配置项 | 默认值 | 行为 |
|---|---:|---|
| `ignore_warmup` | `true` | 跳过热身 |
| `min_round_kills` | `3` | 普通模式最低回合击杀数 |
| `wingman_min_round_kills` | `2` | 搭档模式最低回合击杀数 |
| `always_save_knife_or_zeus` | `true` | 接受高置信度刀杀或 Zeus 击杀 |

如果观战视角切到了队友身上，此前已经观察到的本人击杀依然会保留。符合条件的回合通常在回合尾部结束后保存一次；较晚出现的合格击杀可以延长尾部，独立截止时间也可以提前保存，以保护首个击杀。

**手工现包**　CS2 在前台时，按 `\`（回车键上方）标记当前回合，听到提示音表示标记成功。可以先标记再击杀，也可以在回合结束后、下一回合冻结时间开始前补标。本人至少击杀 1 人才会保存，仍按原设置剪辑。与自动规则同时命中也只保存一次。零击杀回放请用 OBS 手动保存。

在「设置 → 偏好设置」中点击「手工现包快捷键」旁的输入框，直接按下单键或组合键。按 `Esc` 或点击别处取消录制，点击「清除」禁用。保存后重启后台服务生效，按键仍会正常传给游戏和其他应用。

配置项 `[rules]` 下的 `manual_save_key` 支持字母、数字、F1–F24、标点、小键盘、导航键等，可搭配 Ctrl、Alt、Shift，例如 `"Alt+F10"`、`"Ctrl+Shift+S"`、`"Num0"`。设为 `""` 即禁用。只需按住已指定的修饰键，额外按住 Shift 静步或 Ctrl 蹲下不影响触发。

以下可选规则默认全部关闭：

| 规则 | 配置项与默认值 | 判定依据 |
|---|---|---|
| 快速双杀 | `fast_double_kill_window_sec = 0.0` | `0` 表示关闭；正值表示以秒为单位的最长可信跨度 |
| 快速三杀 | `fast_triple_kill_window_sec = 0.0` | 短且有界的多杀更新计入快速击杀 |
| 爆头连杀 | `headshot_streak_min = 0` | 可设为 `0` 或 `2..128` |
| 完美爆头回合 | `perfect_headshot_min_kills = 0` | 回合结束时，已知击杀数与爆头数必须相等 |
| AWP 多杀 | `awp_min_kills = 0` | 需要匹配的弹药和武器证据 |
| 死后击杀 | `save_post_death_kill = false` | 需要观察到死亡后击杀数增加 |

因为 GSI 只上报计数器，1 秒内出现多次击杀增加时，这几次击杀会共享同一个观察时间，快速规则按最长可信间隔判定。回合中途接入或采样间隔较长时，部分时间可能无法确定；武器标签结合弹药变化和装备历史判断。

## 剪辑与精简

`[output] trim_mode` 支持以下取值：

| 模式 | 行为 |
|---|---|
| `kills_window` | 默认模式，保留首个击杀与最后击杀之间的全部动作 |
| `full_round` | 保留完整回合 |
| `smart` | 为刀杀或 Zeus 击杀增加接近时间，并可包含死亡或附近回合确认 |
| `none` | 保留完整回放 |

默认导出会保留击杀之间的走位和交流。留白限制在可用素材范围内，时间不确定时可回退到观察到的回合或完整回放。

| 时间参数 | 默认值 |
|---|---:|
| `post_round_tail_sec` | `2.5` 秒 |
| `exit_frag_tail_sec` | `1.5` 秒 |
| `pre_kill_lead_sec` | `5.0` 秒 |
| `post_kill_tail_sec` | `3.5` 秒 |

自动流复制会规范化时间戳，并可能在请求窗口前多包含最多一个 GOP。FFprobe 会检查实际时长、可解码视频以及每条源音频轨。缺少工具、窗口不安全或验证失败时保留完整回放。

### 录像库、备份与修复

「本次已保存」统计本次服务运行期间归档的录像。「高光录像」显示录像库中最近的 `100` 段。升级后，打开列表或归档时会把 `highlights.jsonl` 和 `highlights.fallback.jsonl` 中的历史记录合并到录像目录下的 `highlights.sqlite3`。原索引保留，重复导入不会重复显示。新录像仍向 JSONL 追加导出时的记录，后续精简结果以 SQLite 为准。设置 `[output] write_metadata_jsonl = false` 可关闭自动写入和迁移。

录像库更新后会自动校验并替换同目录的 `highlights.backup.sqlite3`。若主库丢失或损坏，程序会尝试从备份、旧索引和录像文件名恢复。损坏的数据库保留为 `*.damaged`，异常索引行的原始字节保存在库内。遇到权限限制时，程序保留原文件，仍显示可恢复的记录。恢复访问权限后点击「刷新」可再次导入。备份仅包含元数据，无法恢复被删除的视频。

仅凭文件名恢复的记录显示文件大小，缺少击杀时间时无法精简。Windows 下，归档和精简后的录像文件都以请求 OBS 保存回放的时间作为创建、访问和修改时间。

### 精简垃圾时间

退出 CS2 后，高光右侧的「精简垃圾时间」按钮可以一次处理所有超长间隔。该按钮只在录像仍存在、击杀时间齐全，并且相邻击杀间隔超过前后留白之和时显示。

精简会保留前一次击杀后一半的收尾和下一次击杀前一半的铺垫。例如前留 `10` 秒、后留 `5` 秒时，`20` 秒的间隔会缩短到 `7.5` 秒。

每个符合条件的导出片段只能手动精简一次。处理时会保留片头和片尾，将选定片段重新编码为 H.264/AAC，替换原高光，并在验证后更新时长、击杀偏移和 `compacted`。成功后会在资源管理器中选中该文件。精简无法撤销，需要两个版本时先自行备份。编辑失败时保留先前剪辑。

## OBS 画面冻结提醒与提示音

收到 GSI 数据并确认 CS2 运行后，画面冻结提醒开始工作。OBS 已连接且回放缓存开启时，服务每 `5` 分钟采样一次当前输出场景，采样尺寸为 `32×18`。首次采样只建立基准，连续两次画面几乎不变时发出 Windows 通知并播放提示音；画面持续不变时每 `10` 分钟提醒一次。

游戏停留在静止菜单时也可能触发提醒，收到后可以检查一下 OBS 输出画面、游戏采集源和回放缓存。活跃期间每 `5` 秒检查一次 CS2 是否退出；检测到画面变化、CS2 退出或服务停止时会停止播放，退出后自动删除本地采样图并暂停检查。

提示音在后台播放，不抢占游戏焦点。在 **设置 → 偏好设置 → 画面冻结提示音** 中可选择：

| 选项 | 配置值 | 音频 |
|---|---|---|
| 默认提示音 | `frozen_frame_sound = "default"` | 内置 `assets/warning.mp3`，`0 dB` |
| Steam 警告音 | `frozen_frame_sound = "steam"` | Steam `resource/warning.wav`，`−6 dB` |

保存后重启服务生效。默认音频无法播放时尝试 Steam 警告音；找不到或无法读取该 WAV 时使用合成提示音。

## 显卡故障与 OBS 自动重启

服务启动后，如果 Windows 系统日志出现新的 `nvlddmkm 153` 事件，或本机 OBS 当前日志新增 `887A0005`、`Device Removed Reason` 等设备丢失错误，AutoClip 会立即播放所选提示音并发出通知，无需等到下一次画面采样。启动前的旧记录不会触发提醒。

本机 OBS 正在运行时，服务会尝试正常关闭并重启 OBS，恢复回放缓存。若 OBS 无响应，服务会强制结束原进程。重启会中断录制或直播，未保存的回放可能丢失。连续报错时，需连续 5 分钟未出现新错误才会再次尝试。

OBS 未运行时不会自动启动。权限不足时，请按通知手动重启 OBS。远程或仅采集模式只提醒本机显卡事件，不读取本机 OBS 日志，也不重启 OBS。

## 原片清理与恢复

`[output] delete_raw_replay_after_trim = true` 为默认值。只有本地保存已确认且无争议、源身份匹配、导出完整且通过验证时，才会清理 OBS 原片。原始副本、部分捕获、身份冲突和验证失败都会保留源文件。将该选项设为 `false` 可保留所有原片。

本地 OBS 录像保留在原始路径，服务不会长期持有读锁。被替换或缺失的源无法安全归属于待处理任务。OBS 的保存广播事件不包含请求 ID，因此应避免手动保存与自动保存同时发生；独立的手动保存不会禁用后续自动请求的清理。

每个待处理任务单独保存为 `pending/<clip-id>.json`（原子替换）。启动时会导入旧版 `.pending_clips.json` 并保留迁移备份。单独的本地恢复日志会重试失败的队列写入；若两个存储都失败，恢复依赖正在运行的守护进程，停止前应检查降级状态和日志。

归档期间才按需检查游戏状态。CS2 正在运行或状态未知时，归档会推迟，手动编辑也会被阻止；游戏重新启动会中断正在进行的媒体任务。守护进程以退避方式重试失败的归档，并在恢复后清除错误。

## 配置

配置和日志位于：

```text
%LOCALAPPDATA%\CS2-OBS-AutoClip
```

后台日志在配置文件旁的 `logs/` 目录下轮转。`config.toml` 包含本机连接信息，应保持私密。全部配置项及注释见 [config.example.toml](config.example.toml)。相对输出路径和工具路径均相对于配置文件解析。

新配置优先使用已发现录像目录中的 `CS2_Highlights`，不存在时回退到 `highlights`。

### GSI

```toml
[gsi]
host = "127.0.0.1"
port = 43120
auth_token = "auto"
```

`auth_token` 由 `init-config` 或 `install-gsi` 生成。修改 `[gsi] port` 或 token 后，需要重新运行 `install-gsi` 并重启 CS2。可用 `--cs2-cfg-dir <path>` 手动指定 CS2 配置目录，安装器只管理 `gamestate_integration_autoclip.cfg`。

### 本地 OBS

```toml
[obs]
follow_local_settings = true
host = "127.0.0.1"
port = 4455
password = ""
replay_buffer_seconds = 180.0
auto_start_replay_buffer = true
capture_only = false
```

`follow_local_settings = true` 时，生成的配置会在启动时跟随本地 OBS 的端口、密码和保留时长，但不会把发现的密码复制进配置文件。设为 `false` 可手动维护连接，环境变量 `OBS_WEBSOCKET_PASSWORD` 可覆盖密码。

`replay_buffer_seconds` 应与 OBS 保持一致，并且必须大于 `pre_kill_lead_sec + 3`。OBS 的内存限制还会影响实际可覆盖的视频时长。

### 远程 OBS

连接到任何非 `127.0.0.1` 的主机时，需要手动配置连接，并设置：

```toml
[obs]
capture_only = true
```

远程模式下，保存的录像留在 OBS 主机，本地归档、恢复和清理均禁用。

### 输出与系统

```toml
[output]
output_dir = "highlights"
trim_mode = "kills_window"
delete_raw_replay_after_trim = true
write_metadata_jsonl = true
ffmpeg_path = ""
ffprobe_path = ""
```

`ffmpeg_path` 或 `ffprobe_path` 为空，或指定文件不可执行时，程序会搜索 `PATH` 和常见 Windows 安装位置。

```toml
[system]
below_normal_priority = true
bind_to_ecores = true
eco_qos = false
cs2_process_name = "cs2.exe"
cs2_poll_interval_sec = 2.0
```

即使添加了自定义进程名称，`cs2.exe` 仍会被检查。`cs2_poll_interval_sec` 仅用于归档，最小值为 `0.5`，只在阻塞时轮询，检测状态未知时会退避。

## 从源码运行

源码运行需要 Windows x64、Python `3.11+`、CS2、OBS Studio 28+，并启用 WebSocket v5 和 Replay Buffer。安装 GSI 后需要重启 CS2。

```powershell
python -m pip install -e .
python -m autoclip init-config
python -m autoclip install-gsi
python -m autoclip status
python -m autoclip gui
```

每个命令都在子命令后接受 `--config <path>`。

| 命令 | 用途 |
|---|---|
| `gui [--setup]` | 打开仪表盘，或弹出本机检测与配置向导 |
| `run [--log-file <path>]` | 前台运行并保持可重连的 OBS 连接；Ctrl+C 后最多等待 `15` 秒刷新已接受的工作 |
| `status` | 检查 CS2、GSI（端点、token、订阅与活动）、守护进程身份与工作线程、OBS、缓存状态与保留时长、覆盖/重封装风险、存储、恢复、工具和启动任务；GUI 提供可复制的中文摘要 |
| `probe-obs [--trigger-save]` | 检查 OBS 连接和缓存状态；只有 `--trigger-save` 会请求真实保存，并可启动缓存 |
| `simulate` | 本地评估一次热身 5K 和一次实战 4K/2HS，不写入数据包或文件 |
| `simulate --e2e [--port <port>]` | 将模拟回合发送到正在运行的服务，可创建真实回放并改变回合状态，仅可在非比赛时使用 |
| `init-config [--force] [--ffmpeg-dir <dir>]` | 生成本地设置；`--force` 替换现有设置，同时保留可读取的 GSI token |
| `install-gsi [--cs2-cfg-dir <path>]` | 安装 AutoClip GSI 文件 |
| `uninstall-gsi [--cs2-cfg-dir <path>]` | 仅移除未变更且匹配的 AutoClip GSI 文件 |
| `install-service` | 注册并启动带 `5` 分钟看门狗的登录任务 |
| `start-bg` | 启用登录任务；任务不存在时启动分离式守护进程 |
| `stop-bg` | 禁用 CLI 看门狗并等待进程退出 |
| `uninstall-service` | 移除匹配的计划任务 |

辅助脚本：

- `Open-AutoClip-GUI.cmd`：打开仪表盘。
- `.\Run-AutoClip.ps1`：将命令转发给 Python，并使用与 GUI 相同的 TOML 解析器和身份检查。

诊断窗口支持选中文字或复制整份结果。

## 卸载

通过 Windows「已安装的应用」卸载时会保留配置数据和录像。GSI 清理仅针对 Steam 自动定位到、且内容与当前配置完全一致的 AutoClip 文件；手动安装到非标准位置的 GSI 可能需要自行移除。`uninstall-service` 也会移除匹配的计划任务。

## 构建 Windows 安装包

安装包构建使用 Windows 上的 Python `3.12` x64。构建过程会验证固定的便携式 NSIS 下载，并将 PyInstaller 应用目录打包进安装程序。

```powershell
python -m pip install -c packaging/constraints.txt -e ".[build]" pytest
python -m pytest -q -W error
python packaging/build_installer.py
python packaging/smoke_test.py
```

分发产物：

```text
dist/CS2-OBS-AutoClip-<version>-windows-x64-Setup.exe
dist/CS2-OBS-AutoClip-<version>-windows-x64-Setup.exe.sha256
```

项目使用 `setuptools>=68,<85`，运行依赖为 `aiohttp>=3.9,<4`、`websockets>=14,<18`，构建可选依赖固定为 `PyInstaller==6.19.0` 和 `pyinstaller-hooks-contrib==2026.11`。

Windows 工作流会核对标签与项目版本、运行源码测试、验证校验和，并使用模拟 OBS 进行私有安装测试。手动运行工作流会上传构建产物；推送匹配 `v<version>` 的标签也会发布 Release。
