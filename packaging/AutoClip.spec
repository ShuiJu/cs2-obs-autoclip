from pathlib import Path

root = Path(SPECPATH).parent
icon = root / "assets" / "autoclip.ico"
analysis = Analysis(
    [str(root / "packaging" / "launcher.py")],
    pathex=[str(root / "src")],
    datas=[
        (str(icon), "assets"),
        (str(root / "cfg" / "gamestate_integration_autoclip.cfg.tpl"), "cfg"),
    ],
)

exe = EXE(
    PYZ(analysis.pure),
    analysis.scripts,
    analysis.binaries,
    analysis.datas,
    name="CS2-OBS-AutoClip",
    console=False,
    icon=str(icon),
    upx=False,
)
