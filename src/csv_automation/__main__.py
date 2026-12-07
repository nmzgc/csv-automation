"""python -m csv_automation / console scriptの共通入口。"""

import argparse
import sys

from . import __version__


def main() -> int:
    parser = argparse.ArgumentParser(description="汎用業務CSVツール（P1最小GUI）")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--smoke", action="store_true", help="GUIを表示して自動終了する")
    args = parser.parse_args()
    try:
        from .gui import run
    except ImportError as exc:
        if exc.name not in ("tkinter", "_tkinter"):
            raise
        print("Tkinterを利用できません。PythonのTcl/Tk構成を確認してください。", file=sys.stderr)
        return 2
    try:
        return run(smoke=args.smoke)
    except Exception as exc:
        import tkinter
        if not isinstance(exc, tkinter.TclError):
            raise
        print("GUIを起動できません。表示環境を確認してください。", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
