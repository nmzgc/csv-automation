# P1 Windows検証と配布形式

現行方針（D-33）：`--onedir`は開発中の暫定形式。正式な納品形式は未決定。
通常Windowsではonedir版exeがPowerShell/エクスプローラーから正常起動した。
Windows Sandboxではonedir/onefileの両版がセキュリティでブロックされ、具体的原因は未確定。
Sandbox起動成功とは記録せず、P1は未完了のままとする。以前の結果は以下に履歴として保持する。

## 当初の検証手順（履歴・未実施項目を含む）

P1は最小GUIのWindows exe起動・終了の証跡が揃うまで未完了です。
WSL2のPython 3.12.3での中核テストをWindows検証と混同しません。
確認済みのホスト環境はSPEC.md §9。Sandboxのメモリ報告は4GBで、exe試験は未実施です。

1. READMEのWindows専用venvを用意し、固定テスト依存を導入してpip check、pytestを実行する。
   OS/CPU/Pythonアーキテクチャ、Tcl/Tk、依存解決後の全版とライセンスを記録する。
2. 同venvから`python -m tkinter`と`python -m csv_automation`で表示・状態更新・終了ボタン・ウィンドウの×を確認する。
3. GUI実テストを有効にする：

```powershell
$env:CSV_AUTOMATION_GUI_TESTS = "1"
.\.venv-windows\Scripts\python.exe -m pytest -q
```

4. ビルド用依存は下記で導入する。これは未実行の候補セットで、PyInstallerの推移依存は未固定。
   解決後の版/ハッシュ/ライセンスを記録・固定してから再現ビルドする。

```powershell
.\.venv-windows\Scripts\python.exe -m pip install -r requirements-build-windows.txt
.\.venv-windows\Scripts\python.exe -m pip check
.\.venv-windows\Scripts\python.exe -m pip freeze
.\.venv-windows\Scripts\python.exe -m PyInstaller --noconfirm --windowed --onedir --name csv-automation-dir run_gui.py
.\.venv-windows\Scripts\python.exe -m PyInstaller --noconfirm --windowed --onefile --name csv-automation-one run_gui.py
```

5. 新規SandboxにPython/依存ライブラリを導入せず、onedirはフォルダー全体、onefileはexeを渡す。
   空白/日本語を含むパスで表示・終了・表示倍率100%/150%を確認する。
   状態「入力なし」、入力0件、世代0/0、保存不可が表示されることを確認する。
6. 両形式の起動時間・サイズ・Tcl/Tk同梱漏れ・一時展開・権限を比較し、P2での形式決定に残す。
   Sandboxは管理者相当で動く場合があるため、一般ユーザー権限の試験はホストの一般権限でも別途行う。
7. ビルド環境/依存一覧/ハッシュ/コマンド/起動終了結果/画像/既知問題を、Sandbox終了前に検証記録として保存する。

CSV/Excelの未実装機能を操作できたことにしない。Excel新規保存はP2で別に検証する。
ネットワーク取得に成功した依存だけを導入済みとし、ハッシュは実際の取得物から算出する。


## 2026-11-15の実機結果（利用者報告）

冒頭の「未実施の手順」とexe試験未実施の記述は作成時点の履歴。今回の実施範囲は以下のとおり。

- Windows 11 / Python 3.12.10でunittestは91件中90成功・1スキップ、pytest 8.4.2は90 passed, 1 skipped。
- pip checkは`No broken requirements found`。
- PyInstaller 6.16.0で`--onefile --windowed --paths src`を指定したexeビルドが成功。上の例示コマンド全件やonedir形式を実行したという報告ではない。
- 最新版GUIをPythonから起動し、終了ボタンで正常終了した。
- exe単体は通常WindowsとWindows Sandboxの両方でアプリケーション制御ポリシーにより実行ブロック。Code IntegrityイベントIDは3077、3033。Smart App Controlはオンで、セキュリティ設定は変更していない。

exe起動成功・正常終了は両環境とも未確認で、P1の当該検証項目は未完了。
日本語パス・表示倍率・一般権限・形式比較や依存の完全固定など、未報告の項目も完了扱いにしない。
結果の正本はPROGRESS.mdの同日実機検証記録。CodexによるWindows再実行ではない。


## 追加検証結果と当面の扱い（利用者報告）

- PythonからのGUI起動成功。pytestは90 passed、1 skipped。
- onefileはビルド成功後、Smart App Controlにより起動ブロック。ブロックしたポリシー名は`VerifiedAndReputableDesktop`。この問題は未解決。
- onedirはビルド成功。onedir版exeはPowerShellとエクスプローラーから正常起動した。
- Nortonは反応したが、最終的に脅威なしと判定した。
- 別のWindows PCでの動作は未検証。

当面はonedirを配布形式とし、exeと同梱物を含む生成フォルダー全体を配布単位にする。
onefile起動成功や他環境での動作成功を記録したものではない。今回の起動成功からexeの終了操作、
onedir版のPython未導入Sandbox試験、日本語パス・倍率・一般権限試験の成功を推定しない。
これらと依存の完全固定等をP1の残課題として保持する。P2の実装・配布物の公開は今回行わない。


## Sandbox追加検証（利用者報告・現行状況）

| 対象 | 結果 |
| --- | --- |
| 通常Windowsのonedir版 | 正常起動 |
| Sandboxのonedir版 | セキュリティによる実行ブロック |
| Sandboxのonefile版 | セキュリティによる実行ブロック |
| Sandboxでのブロック原因 | 未確定 |

前節までの「onedir版のSandbox試験は未報告」は今回の結果で更新する。
過去のSmart App Control/VerifiedAndReputableDesktopやNortonの判定を、今回のSandboxの原因確定根拠にはしない。
両形式のSandboxブロック、onefile問題、別PCでの未検証を残し、正式納品形式は未決定とする。

次回はビルドごとのハッシュ、OS/Sandbox構成、ブロック表示・実行時刻・対応イベント/ポリシーを記録して
環境と形式の差を確認する。現時点では具体的原因や対策を確定せず、セキュリティ設定の変更も行わない。
onedirの暫定利用では生成フォルダー全体を扱う。P2は文書による準備のみで、コード実装は開始しない。
