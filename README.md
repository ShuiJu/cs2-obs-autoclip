# CS2-OBS-AutoClip · Phase 1

AutoClip uses CS2's official Game State Integration (GSI) to save qualifying rounds from OBS's **180-second Replay Buffer**. It saves the original replay immediately when a round qualifies, then defers FFmpeg trimming/remuxing (and raw-replay cleanup) until CS2 has exited. This keeps the replay safe from the 180-second buffer rolling over while the game is running. It does not capture frames, read game memory, inject into the game, or run a second encoder. Only your SteamID's kills count, including kills before switching to spectator view. The default rules save 3K in 5v5, 2K in Wingman, and knife or Zeus kills. A qualifying round normally saves once, after the round ends.

## Windows single-file app

1. Download `CS2-OBS-AutoClip.exe` from [Releases](../../releases/latest) and double-click it. The Windows x64 build includes Python and the dashboard. Keep OBS Studio and CS2 installed. For lossless trimming, install FFmpeg and FFprobe on `PATH` or set their paths in `config.toml`.
2. Enable the OBS WebSocket server and the 180-second Replay Buffer as described below. On first launch, AutoClip creates `config.toml` from the local OBS settings in `%LOCALAPPDATA%\CS2-OBS-AutoClip`. Use **设置 → 打开配置目录** to find the settings or daemon logs. Reopen the dashboard after editing the config.
3. Choose **设置 → 安装 CS2 GSI**, then restart CS2 so it loads the GSI settings. Click **启动服务** to enable capture. The daemon keeps running after closing the dashboard. Open it again and click **停止服务** to shut down. Automatic startup at Windows logon is available through the source setup below.

To build the same single-file app from source on Windows x64, run these commands from the project directory with Python 3.11 or newer:

```powershell
python -m pip install -e . "PyInstaller==6.22.3"
python -m PyInstaller --noconfirm packaging/AutoClip.spec
```

The build writes `dist/CS2-OBS-AutoClip.exe`.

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
| `status` | Check Windows tuning, installed GSI token, media tools, OBS WebSocket connectivity and replay status. Does not start the buffer. |
| `probe-obs [--trigger-save]` | Check OBS v5 connectivity. `--trigger-save` asks OBS to save a real replay and prints its path. |
| `simulate [--port <port>]` | Send a fake warmup 5K and a live 4K/2HS with a spectator switch. With default rules only the live round saves a real replay; test when not playing. |
| `run [--log-file <path>]` | Listen on `127.0.0.1:43120` by default and run the capture and archival workers (`--log-file` enables 2 MiB rotating logs). |
| `gui` | Open the standard-library Windows dashboard. It polls daemon status and recent clips without blocking the window; use `python -m autoclip gui --config <path>` or `Open-AutoClip-GUI.cmd`. |

## Clips and troubleshooting

- Configure `output_dir`, rules and timing in `config.toml`; see `config.example.toml`. By default AutoClip creates `CS2_Highlights` under the discovered recording directory, or uses `highlights` if the directory cannot be discovered. Relative paths are evaluated from the working directory.
- `kills_window` trims around the first and last kills. `full_round` keeps the round from the observed live start through the capture. Both use FFmpeg stream copy, so cuts may align to keyframes. Install `ffmpeg` and `ffprobe` on `PATH` or set `ffmpeg_path` and `ffprobe_path` in `[output]`. If the tools or reliable timing are unavailable, AutoClip keeps an untrimmed replay. Set `trim_mode = "none"` to archive the whole replay without the tools. On Windows the default CS2 watcher uses a low-cost Toolhelp snapshot every 2 seconds (`[system] cs2_poll_interval_sec`); no `tasklist` process is launched. The status panel reports when clips are waiting for CS2 to exit. If CS2 was not observed running, existing saved replays are processed immediately.
- Filenames include the map, round number, kills and headshots, e.g. `20261212_035012_mirage_R14_4K_2HS.mp4`. When enabled, `highlights.jsonl` records the clips in the output directory.
- Typical rounds save after a 2.5-second tail. If a round only qualifies during the end-of-round phase, AutoClip waits 1.5 seconds or until the next round starts, whichever comes first. A qualified unusually long round may save early to keep the first kill from sliding out of the replay buffer.
- Avoid manual saves or running `probe-obs --trigger-save` while the service is capturing: OBS v5's `ReplayBufferSaved` event has no request ID. After an interrupted save, AutoClip waits briefly for the old event; an event that arrives after that protection expires cannot be distinguished from a new save. A replay written by OBS remains at its original path if AutoClip shuts down before archiving it.

Run automated tests with `python -m pytest -v`. Real OBS hardware and CS2 are not required for the tests.
