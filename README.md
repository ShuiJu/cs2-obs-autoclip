# CS2-OBS-AutoClip · v1.2.0

AutoClip uses official CS2 Game State Integration (GSI) and OBS Studio’s Replay Buffer. It tracks your SteamID, asks OBS to save qualifying rounds during play, and defers local archival until CS2 has exited. It needs no game injection, game memory access or additional gameplay encoder.

## Windows 安装包（Windows 10/11 x64）

1. 从 [Releases](../../releases/latest) 下载 `CS2-OBS-AutoClip-<版本>-windows-x64-Setup.exe`。可用 `Get-FileHash` 核对随附的 SHA-256。双击安装到当前用户目录，无需管理员权限或另装 Python。
2. 在 OBS Studio 28+ 的 **工具 → WebSocket 服务器设置** 启用服务并保留密码保护。在 **设置 → 输出** 启用回放缓存，建议 180 秒，并留足缓存内存。请使用唯一的回放文件名，避免覆盖。
3. 从桌面或开始菜单启动，核对本机设置并确认安装 GSI。未检测到 CS2 时，在 **设置 → 安装 CS2 GSI** 选择 `game/csgo/cfg`。缺少 FFmpeg 或 FFprobe 时可通过 WinGet 安装，也可保留完整回放。
4. 重启 CS2，保持 OBS 打开，点击 **启动服务**。在 **设置 → 运行诊断** 查看连接、回放缓存、存储和待恢复任务。最小化后控制台暂停轮询。关闭窗口不会停止服务，结束值守请点击 **停止服务**。

**从旧版升级**时先停止旧服务并关闭旧窗口，再覆盖安装。原有配置可直接读取，未设置提示音时使用默认提示音。v1.0.0 非空的 `[timing] trim_mode` 仍按原优先级迁移，`exclusive_replay_saves` 和 `trigger_on_round_end` 会被忽略。新版默认会在安全剪辑后清理符合条件的 OBS 原片。希望保留双份录像时，请先在偏好设置中关闭清理。

**设置 → 偏好设置** 可调整普通模式和搭档模式的击杀门槛、剪辑方式、原片清理、高光目录和 Windows 登录启动。修改配置后可直接停止并重新启动服务，无需重开窗口。切换目录前请等旧目录的待处理任务完成。登录启动使用当前用户的计划任务，手动停止服务不会取消下次登录启动。诊断窗口可选中文字或复制整份结果。

**OBS 画面冻结提醒** 在收到 GSI 数据并确认 CS2 运行后启用。OBS 已连接且回放缓存开启时，每 5 分钟采样一次当前输出场景（32×18）。首次采样只作基准。连续两次画面几乎不变时，会发出 Windows 通知并播放提示音，持续不变时每 10 分钟提醒一次。静止菜单也可能触发提醒。检测到画面变化、CS2 退出或服务停止时会停止播放。

在 **设置 → 偏好设置 → 画面冻结提示音** 选择「默认提示音」（内置 `assets/warning.mp3`，0 dB）或「Steam 警告音」（`resource/warning.wav`，−6 dB）。默认音频无法播放时会尝试 Steam 警告音，找不到或无法读取该 WAV 时使用合成提示音。保存后重启服务生效。

**精简垃圾时间** 只在录像仍存在、击杀时间齐全且相邻击杀间隔超过前后留白之和时显示。默认导出保留中间的走位和交流。退出 CS2 后，点击高光右侧的按钮可一次精简所有超长间隔，保留前一次击杀后一半的收尾和下一次击杀前一半的铺垫。例如前留 10 秒、后留 5 秒时，20 秒的间隔会缩到 7.5 秒。精简会重新编码并替换这段高光，成功后无法撤销。需要两版时请先自行备份。

配置和日志位于 `%LOCALAPPDATA%\CS2-OBS-AutoClip`。卸载保留这些数据和录像，仅移除 Steam 自动定位到且内容与当前配置完全一致的 AutoClip GSI 文件。手动安装到非标准位置的 GSI 可能需要自行移除。

## Run from source

Use Windows x64, Python 3.11+, CS2 and OBS Studio 28+ with WebSocket v5 and Replay Buffer enabled. From the project directory, run the following commands. Restart CS2 after installing GSI.

```powershell
python -m pip install -e .
python -m autoclip init-config
python -m autoclip install-gsi
python -m autoclip status
python -m autoclip gui
```

Every command accepts `--config <path>` after the subcommand. Keep `config.toml` private. See [config.example.toml](config.example.toml) for all settings. Relative output and tool paths resolve beside the config. New configs prefer `CS2_Highlights` in the discovered recording directory, falling back to `highlights`.

- **Local OBS.** Generated configs follow the local port, password and retention at startup without copying the discovered password. Use `follow_local_settings = false` for manual settings. `OBS_WEBSOCKET_PASSWORD` overrides the password. Match OBS’s time limit and check how much video fits in its memory limit.
- **Remote OBS.** For any host other than `127.0.0.1`, configure the connection manually and set `[obs] capture_only = true`. Saves stay on the OBS host. Local archival, recovery and cleanup are disabled in this mode.
- **GSI.** The default endpoint is `http://127.0.0.1:43120/gsi`. After changing `[gsi] port` or the token, rerun `install-gsi` and restart CS2. Use `--cs2-cfg-dir <path>` for manual discovery. Only `gamestate_integration_autoclip.cfg` is managed.

## Commands and diagnostics

| Command | Behavior |
| --- | --- |
| `gui [--setup]` | Open the dashboard or offer machine setup. Visible polling runs every two seconds. While minimized the worker blocks without timed wakeups or periodic HTTP requests. Restore refreshes once. |
| `run [--log-file <path>]` | Run in the foreground with a persistent, reconnecting OBS connection. Ctrl+C allows up to 15 seconds to flush accepted work. |
| `status` | Check CS2 discovery, GSI endpoint, token, subscriptions and activity, daemon identity and workers, OBS, buffer state, retention, overwrite/remux risk, storage, recovery, tools and startup task. The GUI shows a copyable Chinese summary. |
| `probe-obs [--trigger-save]` | Check connectivity and buffer state. Only `--trigger-save` requests a real OBS save and can start the buffer. |
| `simulate` | Evaluate a warmup 5K and a live 4K/2HS locally. No packets or files are written. |
| `simulate --e2e [--port <port>]` | Send those rounds to the running service. **Can create real replays and change round state.** Use only outside a match. |
| `init-config [--force] [--ffmpeg-dir <dir>]` | Generate local settings. `--force` replaces existing settings, retaining a readable GSI token. |
| `uninstall-gsi [--cs2-cfg-dir <path>]` | Remove only the unchanged matching AutoClip file. |

`Open-AutoClip-GUI.cmd` opens the dashboard. `.\Run-AutoClip.ps1` forwards commands to Python using the same TOML parser and identity checks as the GUI. `install-service` registers and starts a logon task with a five-minute watchdog. `start-bg` enables it or starts a detached daemon if absent. `stop-bg` disables the CLI watchdog and waits for process exit. The GUI logon-only task remains enabled until deselected. `uninstall-service` also removes the matching task. Background logs rotate under `logs/` beside the config.

## What gets saved

- Defaults skip warmup, save 3+ kills in eligible modes or 2+ in Wingman, and accept high-confidence knife or Zeus kills. Spectator switches preserve your earlier kills. One qualifying round normally produces one save after the round tail. A late qualifying kill can extend the tail. A separate deadline can save early to protect the first kill.
- Optional fast doubles/triples, headshot streaks, perfect headshot rounds, AWP multi-kills and post-death kills start disabled. GSI reports counters. A multi-kill increase within one second retains a shared observation time per kill. Fast rules use the longest plausible interval. Mid-round attachment and long sample gaps can still leave times unknown. Weapon tags use ammo changes and equipment history.
- Set `[output] trim_mode` to `kills_window` (default), `full_round`, `smart` or `none`. Smart mode adds approach time for knife/Zeus kills and can include death or nearby round confirmation. Padding is clamped to available footage. Uncertain timing can fall back to the observed round or full replay.
- Automatic stream copy normalizes timestamps and can include up to one extra GOP before the requested window. FFprobe checks the actual duration, decodable video, and every source audio track. Missing tools, unsafe windows or failed validation preserve the complete replay. The dashboard shows the newest 100 records from `highlights.jsonl`, using measured duration when available.
- Manual compaction is available once per eligible export. It keeps both outer edges, re-encodes the selected segments as H.264/AAC, and updates duration, kill offsets and `compacted` after validation. It needs FFmpeg and FFprobe. Failed edits leave the prior clip in place.

## Recovery and ownership

- Each job has an atomically replaced `pending/<clip-id>.json`. Startup imports the legacy `.pending_clips.json` and retains a migration backup. A separate local recovery journal retries failed queue writes. If both stores fail, recovery depends on the running daemon. Check degraded status and logs before stopping.
- The frame watchdog waits for GSI activity, checks for CS2 exit every 5 seconds while active, and deletes its one local thumbnail on exit. Archival checks run on demand. Running or unknown CS2 state defers archival and blocks manual editing. A game relaunch interrupts an active media job. The daemon retries failed archives with backoff and clears the error after recovery.
- Local OBS recordings stay at their original paths without long-lived read locks. Use unique OBS filenames. A replaced or missing source cannot be safely attributed to a pending job. OBS broadcasts save events without request IDs, so avoid simultaneous manual and automatic saves. An independent manual save does not disable cleanup for subsequent requests.
- `delete_raw_replay_after_trim = true` is the default. Cleanup requires an acknowledged, uncontested local save, a matching source identity, and a complete, verified export. Raw copies, partial captures, conflicts, and failed validation retain the source. Set this option to `false` to keep all originals.

## Build the Windows installer

Use Python 3.12 x64 on Windows. The build verifies a pinned portable NSIS download and packages a PyInstaller application directory inside one installer.

```powershell
python -m pip install -c packaging/constraints.txt -e ".[build]" pytest
python -m pytest -q -W error
python packaging/build_installer.py
python packaging/smoke_test.py
```

Distribute `dist/CS2-OBS-AutoClip-<version>-windows-x64-Setup.exe` and its `.sha256`. The Windows workflow checks the tag against the project version, runs source tests, verifies the checksum and exercises a private installation with simulated OBS. Manual runs upload artifacts. Matching `v<version>` pushes also publish the release.
