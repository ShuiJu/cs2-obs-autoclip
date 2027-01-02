from pathlib import Path

root = Path(SPECPATH).parent
name = "CS2-OBS-AutoClip"
icon = root / "assets" / "autoclip.ico"
analysis = Analysis(
    [str(root / "packaging" / "launcher.py")],
    pathex=[str(root / "src")],
    datas=[
        (str(icon), "assets"),
        (str(root / "assets" / "warning.mp3"), "assets"),
        (str(root / "assets" / "replay_sound.lua"), "assets"),
        (str(root / "cfg" / "gamestate_integration_autoclip.cfg.tpl"), "cfg"),
    ],
)

exe = EXE(
    PYZ(analysis.pure),
    analysis.scripts,
    [],
    exclude_binaries=True,
    name=name,
    console=False,
    icon=str(icon),
    upx=False,
)

bundle = COLLECT(exe, analysis.binaries, analysis.datas, name=name, upx=False)
