"""Windows PyInstaller向け入口。先にパッケージをvenvへ導入する。"""
from csv_automation.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main())
