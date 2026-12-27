# CS2-OBS-AutoClip · Power-Up Edition

AutoClip uses official CS2 Game State Integration (GSI) and OBS Studio’s Replay Buffer. It tracks your SteamID, asks OBS to save qualifying rounds during play, and defers local archival until CS2 has exited. It needs no game injection, memory access, frame capture or second encoder.

## Windows 安装包（Windows 10/11 x64）

1. 从 [Releases](../../releases/latest) 下载 `CS2-OBS-AutoClip-<版本>-windows-x64-Setup.exe`。可用 `Get-FileHash` 核对随附的 SHA-256。双击安装到当前用户目录，无需管理员权限或另装 Python。
2. 在 OBS Studio 28+ 的 **工具 → WebSocket 服务器设置** 启用服务并保留密码保护。在 **设置 → 输出** 启用回放缓存，建议 180 秒，并留足缓存内存。请使用唯一的回放文件名，避免覆盖。
3. 从桌面或开始菜单启动，核对本机设置并确认安装 GSI。未检测到 CS2 时，在 **设置 → 安装 CS2 GSI** 选择 `game/csgo/cfg`。缺少 FFmpeg 或 FFprobe 时可通过 WinGet 安装，也可保留完整回放。
4. 重启 CS2，保持 OBS 打开，点击 **启动服务**。在 **设置 → 运行诊断** 查看连接、回放缓存、存储和待恢复任务。最小化后控制台暂停轮询。关闭窗口不会停止服务，结束值守请点击 **停止服务**。

升级或更改配置前请先停止服务并关闭窗口。运行新安装包后，建议重新安装 GSI 并重启 CS2 以更新订阅。换电脑可用 **设置 → 检测并配置本机**，保留原有规则、令牌和输出目录。若原磁盘已不可用，请手动修改输出路径。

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
| `status` | Check CS2 discovery, GSI endpoint, token, subscriptions and activity, daemon identity and workers, OBS, buffer state, retention, overwrite/remux risk, storage, recovery, tools and startup task. The GUI uses the same diagnostics. |
| `probe-obs [--trigger-save]` | Check connectivity and buffer state. Only `--trigger-save` requests a real OBS save and can start the buffer. |
| `simulate` | Evaluate a warmup 5K and a live 4K/2HS locally. No packets or files are written. |
| `simulate --e2e [--port <port>]` | Send those rounds to the running service. **Can create real replays and change round state.** Use only outside a match. |
| `init-config [--force] [--ffmpeg-dir <dir>]` | Generate local settings. `--force` replaces existing settings, retaining a readable GSI token. |
| `uninstall-gsi [--cs2-cfg-dir <path>]` | Remove only the unchanged matching AutoClip file. |

`Open-AutoClip-GUI.cmd` opens the dashboard. `.\Run-AutoClip.ps1` forwards commands to Python using the same TOML parser and identity checks as the GUI. `install-service` registers and starts a logon task with a five-minute watchdog. `start-bg` enables it or starts a detached daemon if absent. `stop-bg` disables persistence and waits for process exit. `uninstall-service` also removes the matching task. Background logs rotate under `logs/` beside the config.

## What gets saved

- Defaults skip warmup, save 3+ kills in eligible modes or 2+ in Wingman, and accept high-confidence knife or Zeus kills. Spectator switches preserve your earlier kills. One qualifying round normally produces one save after the round tail. A late qualifying kill can extend the tail. A separate deadline can save early to protect the first kill.
- Optional fast doubles/triples, headshot streaks, perfect headshot rounds, AWP multi-kills and post-death kills start disabled. GSI reports counters. Batched kills retain timing uncertainty, fast rules use conservative interval bounds, and weapon attribution is inferred. Five kills are factual. ACE is inferred only in competitive/Premier modes. AutoClip makes no clutch claim.
- `kills_window` pads the first and last reliable kills. `full_round` prefers the observed live start. `smart` adds knife/Zeus approach time and can include death or nearby round confirmation. Uncertain timing can fall back to the observed round or full replay. `none` copies the whole replay. A `[timing]` trim mode overrides `[output]`.
- FFmpeg uses stream copy, so keyframes affect cuts. FFprobe checks video frames and duration before a trim is accepted. Missing tools, unsafe windows or failed validation preserve the complete replay. `highlights.jsonl` records rule evidence, timing confidence, coverage and fallback reasons. The dashboard reads the newest 100 records.

## Recovery and ownership

- Each job has an atomically replaced `pending/<clip-id>.json`. Startup imports the legacy `.pending_clips.json` and retains a migration backup. A separate local recovery journal retries failed queue writes. If both stores fail, recovery depends on the running daemon. Check degraded status and logs before stopping.
- Process checks run on demand. Blocked work waits through running or uncertain CS2 detection. Each archival tool launch requires confirmed absence. With no pending work the daemon performs no recurring process scans.
- Shared saves retain OBS originals by default. Use `exclusive_replay_saves = true` only for a sole local saver with unique names and no automatic remux. Avoid manual saves during capture because OBS save events have no request ID. Only exclusively staged, identity-verified sources with a validated, non-partial trim are eligible for `delete_raw_replay_after_trim`.

## Build the Windows installer

Use Python 3.12 x64 on Windows. The build verifies a pinned portable NSIS download and packages a PyInstaller application directory inside one installer.

```powershell
python -m pip install -c packaging/constraints.txt -e ".[build]" pytest
python -m pytest -q -W error
python packaging/build_installer.py
python packaging/smoke_test.py
```

Distribute `dist/CS2-OBS-AutoClip-<version>-windows-x64-Setup.exe` and its `.sha256`. The Windows workflow checks the tag against the project version, runs source tests, verifies the checksum and exercises a private installation with simulated OBS. Manual runs upload artifacts. Matching `v<version>` pushes also publish the release.
