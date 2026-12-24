# CS2-OBS-AutoClip · Phase 1

AutoClip uses CS2's official Game State Integration (GSI) to save qualifying rounds from OBS's **180-second Replay Buffer**. It saves the original replay immediately when a round qualifies, then defers FFmpeg trimming/remuxing (and raw-replay cleanup) until CS2 has exited. This keeps the replay safe from the 180-second buffer rolling over while the game is running. It does not capture frames, read game memory, inject into the game, or run a second encoder. Only your SteamID's kills count, including kills before switching to spectator view. The default rules save 3K in 5v5, 2K in Wingman, and knife or Zeus kills. A qualifying round normally saves once, after the round ends.

## Windows 安装包（Windows 10/11 x64）

1. 从 [Releases](../../releases/latest) 下载 `CS2-OBS-AutoClip-<版本>-windows-x64-Setup.exe`。双击安装到当前用户目录，无需管理员权限或另装 Python。可从桌面或开始菜单启动。
2. 请先安装 CS2 和 OBS Studio 28+。在 OBS 的 **工具 → WebSocket 服务器设置** 启用服务并保留密码保护；在 **设置 → 输出** 启用回放缓存，建议 180 秒，也可使用其他时长。确保内存上限足够。
3. 首次打开时核对检测结果，确认后安装 AutoClip 的 GSI 文件。未检测到 CS2 时，在 **设置 → 安装 CS2 GSI** 手动选择 `game/csgo/cfg`。缺少 FFmpeg/FFprobe 时，可选择通过 WinGet 联网安装，或自行加入 PATH；缺少工具仍会保存完整回放。
4. 重启 CS2，保持 OBS 打开，点击 **启动服务**。关闭窗口不会停止服务。要结束值守，请重新打开窗口并点击 **停止服务**。

换电脑或沿用旧版配置时，先停止服务，再用 **设置 → 检测并配置本机**。确认后保留规则、令牌、可用的自定义输出目录及其他 GSI 文件。新生成的配置和确认适配后的本机配置会在启动时读取 OBS 的端口、密码与回放时长，不把读取的密码写入配置。需要手动设置时，在 `[obs]` 中设置 `follow_local_settings = false`。远程 OBS 不读取本机凭据。更改 OBS 后请重新启动服务。

升级前停止服务并关闭窗口，然后运行新安装包。配置、日志位于 `%LOCALAPPDATA%\CS2-OBS-AutoClip`（**设置 → 打开配置目录**），与程序分开。通过 Windows **已安装的应用** 卸载时保留这些数据及录像；仅清理 Steam 自动定位到且内容与当前配置完全一致的 AutoClip GSI。手动选择的非标准位置可能需自行移除 `gamestate_integration_autoclip.cfg`。

### Build the Windows installer

From the project directory on Windows x64, with Python 3.12 x64:

```powershell
python -m pip install -e ".[build]"
python packaging/build_installer.py
```

The build downloads and verifies portable NSIS on first use. Distribute `dist/CS2-OBS-AutoClip-<version>-windows-x64-Setup.exe` and its `.sha256`, not the intermediate executable. The **Windows installer** workflow accepts manual builds; pushing a `v<version>` tag matching `pyproject.toml` builds, tests and publishes the installer and checksum.

## Windows setup from source

1. In OBS Studio 28+, enable **Tools → WebSocket Server Settings → Enable WebSocket server**. Keep password protection on. In **Settings → Output**, enable **Replay Buffer**, set its maximum time to **180 seconds**, and ensure its memory limit can hold that much footage. Start the buffer or leave `auto_start_replay_buffer = true`.
2. With Python 3.11 or newer, run these commands from the project directory:

   ```powershell
   python -m pip install -e .
   python -m autoclip init-config
   python -m autoclip install-gsi
   python -m autoclip status
   python -m autoclip probe-obs
   python -m autoclip run
   ```

3. Restart CS2 after installing GSI. Keep OBS open alongside AutoClip. **Ctrl+C** stops accepting new GSI packets and gracefully flushes accepted captures for up to 15 seconds, without stopping OBS or its Replay Buffer. Captured replays and pending clip jobs are durable: after a restart, AutoClip discovers and drains saved replay files instead of losing them. If CS2 is still running during shutdown, AutoClip never starts FFmpeg; the pending queue is preserved and resumes automatically on the next start after CS2 exits. If CS2 is reopened while a batch is being clipped, the next segment waits until CS2 exits again. The background service remains resident when OBS or CS2 is closed and reconnects automatically.

`init-config` reads local OBS settings to generate `config.toml` and a GSI token. Keep that file private. Set `OBS_WEBSOCKET_PASSWORD` to override the password in the file. `install-gsi` only writes `gamestate_integration_autoclip.cfg`; it does not change any other GSI config. If Steam discovery fails, pass `--cs2-cfg-dir '<Steam library>/steamapps/common/Counter-Strike Global Offensive/game/csgo/cfg'`.

PowerShell launcher & persistent background daemon: `./Run-AutoClip.ps1 install-service` registers and starts a windowless Windows Scheduled Task (`CS2-OBS-AutoClip`, auto-starts at logon, 5-minute watchdog, auto-restarts on failure, logs to `logs/autoclip.log`) that stays running whether OBS or CS2 is open or closed and automatically reconnects whenever OBS starts. Use `./Run-AutoClip.ps1 start-bg`, `./Run-AutoClip.ps1 stop-bg`, `./Run-AutoClip.ps1 uninstall-service`, or `./Run-AutoClip.ps1 status` to manage or inspect it. Stopping while CS2 is still running does not start FFmpeg: accepted captures remain in the durable queue for the next start, then are clipped automatically after CS2 exits. Reopening the GUI after minimizing or pausing resumes polling and refreshes the latest state automatically.

## Commands

All commands accept `--config <path>` after the subcommand. See `python -m autoclip <command> --help` for details.

| Command | Behavior |
| --- | --- |
| `init-config [--force] [--ffmpeg-dir <dir>]` | Generate settings from OBS and discover the media tools. `--force` refreshes an existing config. |
| `install-gsi [--cs2-cfg-dir <dir>]` | Install the authenticated loopback GSI configuration. |
| `uninstall-gsi [--cs2-cfg-dir <dir>]` | Remove the unchanged GSI file only if it matches this configuration. |
| `status` | Check Windows tuning, installed GSI token, media tools, OBS WebSocket connectivity and replay status. Does not start the buffer. |
| `probe-obs [--trigger-save]` | Check OBS v5 connectivity. `--trigger-save` asks OBS to save a real replay and prints its path. |
| `simulate [--port <port>]` | Send a fake warmup 5K and a live 4K/2HS with a spectator switch. With default rules only the live round saves a real replay; test when not playing. |
| `run [--log-file <path>]` | Listen on `127.0.0.1:43120` by default and run the capture and archival workers (`--log-file` enables 2 MiB rotating logs). |
| `gui [--setup]` | Open the dashboard, creating missing settings on first use. `--setup` also offers local detection for existing configs. Use `python -m autoclip gui --config <path>` or `Open-AutoClip-GUI.cmd`. |

## Clips and troubleshooting

- Configure `output_dir`, rules and timing in `config.toml`; see `config.example.toml`. By default AutoClip creates `CS2_Highlights` under the discovered recording directory, or uses `highlights` if the directory cannot be discovered. Relative paths are evaluated from the working directory.
- `kills_window` trims around the first and last kills. `full_round` keeps the round from the observed live start through the capture. Both use FFmpeg stream copy, so cuts may align to keyframes. Install `ffmpeg` and `ffprobe` on `PATH` or set `ffmpeg_path` and `ffprobe_path` in `[output]`. If the tools or reliable timing are unavailable, AutoClip keeps an untrimmed replay. Set `trim_mode = "none"` to archive the whole replay without the tools. On Windows the default CS2 watcher uses a low-cost Toolhelp snapshot every 2 seconds (`[system] cs2_poll_interval_sec`); no `tasklist` process is launched. The status panel reports when clips are waiting for CS2 to exit. If CS2 was not observed running, existing saved replays are processed immediately.
- Filenames include the map, round number, kills and headshots, e.g. `20261212_035012_mirage_R14_4K_2HS.mp4`. When enabled, `highlights.jsonl` records the clips in the output directory.
- Typical rounds save after a 2.5-second tail. If a round only qualifies during the end-of-round phase, AutoClip waits 1.5 seconds or until the next round starts, whichever comes first. A qualified unusually long round may save early to keep the first kill from sliding out of the replay buffer.
- Avoid manual saves or running `probe-obs --trigger-save` while the service is capturing: OBS v5's `ReplayBufferSaved` event has no request ID. After an interrupted save, AutoClip waits briefly for the old event; an event that arrives after that protection expires cannot be distinguished from a new save. A replay written by OBS remains at its original path if AutoClip shuts down before archiving it.

Run automated tests with `python -m pytest -v`. Real OBS hardware and CS2 are not required for the tests.
