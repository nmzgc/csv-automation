# -*- mode: python ; coding: utf-8 -*-

import os
from pathlib import Path

project = Path(SPECPATH)
mode = os.environ.get("CSV_AUTOMATION_BUILD_MODE", "onedir")
if mode not in {"onedir", "onefile"}:
    raise ValueError("CSV_AUTOMATION_BUILD_MODE must be onedir or onefile")

analysis = Analysis([str(project / "run_gui.py")], pathex=[str(project / "src")])
pyz = PYZ(analysis.pure)

if mode == "onedir":
    exe = EXE(
        pyz, analysis.scripts, [], exclude_binaries=True,
        name="CsvAutomation", console=False, upx=False,
    )
    distribution = COLLECT(
        exe, analysis.binaries, analysis.datas, name="CsvAutomation", upx=False,
    )
else:
    exe = EXE(
        pyz, analysis.scripts, analysis.binaries, analysis.datas,
        name="CsvAutomation", console=False, upx=False,
    )
