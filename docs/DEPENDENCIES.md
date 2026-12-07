# P1依存の固定と確認状況

2026-11-07、WSL2 Ubuntu Python 3.12.3で作業。
中核と最小GUIは標準ライブラリのみ。requirementsの固定は導入候補の指定で、
実環境で解決した完全なハッシュ付きlockではありません。

| ファイル/対象 | 固定版 | 状態 |
| --- | --- | --- |
| requirements-dev.txt | pytest 8.4.2 / iniconfig 2.1.0 / packaging 25.0 / pluggy 1.6.0 / Pygments 2.19.2 / Windowsのみcolorama 0.4.6 | 未導入、pytestでの収集・実行は未確認 |
| pyproject.tomlとdev | setuptools 80.9.0 | ビルドバックエンド候補、editable install未検証 |
| requirements-excel.txt | openpyxl 3.1.5 / et-xmlfile 2.0.0 | P2候補、未導入・未使用 |
| requirements-build-windows.txt | WindowsのみPyInstaller 6.16.0 | 未導入、推移依存の固定・ハッシュ記録は未完了 |

公式メタデータで、下記のPython要件は3.12を含む。宣言上の適合であり動作保証ではない。

- [pytest 8.4.2](https://pypi.org/project/pytest/8.4.2/)：Python >=3.9。
- [iniconfig 2.1.0](https://pypi.org/project/iniconfig/2.1.0/)：Python >=3.8、MIT。
- [packaging 25.0](https://pypi.org/project/packaging/25.0/)：Python >=3.8、Apache-2.0/BSD。
- [pluggy 1.6.0](https://pypi.org/project/pluggy/1.6.0/)：Python >=3.9、MIT。
- [Pygments 2.19.2](https://pypi.org/project/Pygments/2.19.2/)：Python >=3.8、BSD-2-Clause。
- [colorama 0.4.6](https://pypi.org/project/colorama/0.4.6/)：Pythonの旧版を除外する要件（3.12を除外しない）、BSD。Windows実行未確認。
- [setuptools 80.9.0](https://pypi.org/project/setuptools/80.9.0/)：Python >=3.9、MIT。

openpyxl/et-xmlfile/PyInstallerの採否理由と公式根拠はSPEC.md §9.1を維持する。

導入前にREADMEのコマンドを確認し、専用venv内でのみ導入する。
WindowsとWSL2のvenvは共用しない。環境が使えるようになったらpip checkとpytestを実行し、
pipの解決レポート、全推移依存版、取得wheelのSHA-256、ライセンスを記録して再現性を確認する。
現在は取得物がないためハッシュを捏造せず、完全固定はP1の未達項目として残す。

今回の失敗：venvはensurepip欠如、PyPIアクセスは名前解決エラー。pip checkとpytestは各モジュール欠如で未実行。
システムへのapt/pip導入や外部API課金サービスは使用していない。


## 2026-11-15 Windowsでの確認範囲（利用者報告）

上の未導入/未実行という表と失敗記録はWSL2での当時の履歴として保持する。
Windows 11 / Python 3.12.10ではpytest 8.4.2が90 passed, 1 skipped、
pip checkが`No broken requirements found`、PyInstaller 6.16.0が
`--onefile --windowed --paths src`でexeビルド成功と報告された。

全推移依存の解決版・取得物ハッシュ・ライセンス記録や完全固定の完了は報告されていない。
WSL2での依存導入成功やExcel依存の検証成功へ読み替えない。
生成exeは通常Windows/Sandboxともアプリケーション制御ポリシーで実行ブロックされ、
起動成功は未確認。詳細はPROGRESS.mdの同日実機検証記録を参照。
