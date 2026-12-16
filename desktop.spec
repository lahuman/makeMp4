# Build both launchers with one shared interpreter, dependency tree and media engine.
from pathlib import Path

root = Path(SPECPATH)
a = Analysis([str(root / "seonyuldam.py")], pathex=[str(root)],
             datas=[(str(root / "assets" / "app_icon.png"), "assets")],
             hiddenimports=["agent_cli"], excludes=["numpy"])
pyz = PYZ(a.pure)
icon = str(root / "assets" / "app_icon.ico")
gui = EXE(pyz, a.scripts, [], exclude_binaries=True, name="Seonyuldam", console=False, icon=icon)
cli = EXE(pyz, a.scripts, [], exclude_binaries=True, name="syd", console=True, icon=icon)
coll = COLLECT(gui, cli, a.binaries, a.datas, name="Seonyuldam")
