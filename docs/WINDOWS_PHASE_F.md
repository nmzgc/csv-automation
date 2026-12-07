# フェーズF Windows実機確認

上から順に確認し、各項目を合格・不合格・未実施で記録する。未実施の場合は理由を残す。証跡は作業ツリー直下の `.phase-f/<実施ID>/` にまとめ、確認結果の要約と残件を [PROGRESS.md](../PROGRESS.md) に追記する。入力と衝突試験には合成データを使う。ホストとWindows Sandboxの結果は環境名を付けて記録する。

## 1. main の取得と全テスト

- [ ] **手順**。Windowsのローカルディスク上に新規クローンし、`main` のコミットを記録する。準備PRが未マージの段階で手順を試す場合は、mainで基準テストを実施し、別の作業ツリーで準備ブランチのビルド設定を使用する。両方のSHAを記録する。
  ```powershell
  git clone --branch main https://github.com/nmzgc/csv-automation.git csv-automation-phase-f
  Set-Location csv-automation-phase-f
  git rev-parse HEAD
  New-Item -ItemType Directory -Path '.phase-f' -Force | Out-Null
  $Run = (New-Item -ItemType Directory -Path (Join-Path '.phase-f' ((Get-Date -Format yyyyMMdd-HHmmss) + '-' + [guid]::NewGuid().ToString('N')))).FullName
  py -3.12 -m venv .venv-windows
  $Python = (Resolve-Path '.venv-windows\Scripts\python.exe').Path
  & $Python -m pip install -r requirements-dev.txt -r requirements-excel.txt
  & $Python -m pip install --no-build-isolation --no-deps -e .
  & $Python -m pip check
  & $Python -m pip freeze | Set-Content (Join-Path $Run '01-dependencies.txt')
  & $Python -m tkinter
  $env:CSV_AUTOMATION_GUI_TESTS = '1'
  try {
      & $Python -m pytest -ra --junitxml (Join-Path $Run '01-pytest.xml')
      if ($LASTEXITCODE -ne 0) { throw 'pytest failed' }
  } finally {
      Remove-Item Env:CSV_AUTOMATION_GUI_TESTS
  }
  ```
- **期待結果**。Tkの確認窓が表示され、依存関係に不整合がなく、全スイートで失敗・エラーが0件。基準コミットの収集数は576件。Tkinter欠如専用などの条件スキップは理由を記録する。
- **結果の記録先**。`01-pytest.xml`、`01-dependencies.txt`、`01-environment.md`（SHA、Windowsビルド、CPU・アーキテクチャ、RAM・空きRAM、ディスク種別と空き容量、Python/Tcl/Tkの版とビット数、スキップ理由）。

## 2. Q-03 性能の主評価

- [ ] **手順**。Windowsホストで次の計測を行う。[SPEC §12.1](../SPEC.md#121-暫定評価範囲と測定計画) の混合負荷を既存の `tools/p2_fixtures.py` で一度生成する。数値列 `c1` の値を同じ5バイト幅のグループキーに置き換え、他の上限条件を保ったまま100,000グループ（各5行）を作る。リポジトリ直下で、まず次を実行する。
  ```powershell
  $env:PHASE_F_RUN = $Run
  @'
  import os
  from pathlib import Path
  from tools.p2_fixtures import generate_mixed
  root = Path(os.environ["PHASE_F_RUN"]) / "mixed"
  root.mkdir()
  files = generate_mixed(root)
  for file_index, item in enumerate(files):
      header, *rows = item.path.read_bytes().splitlines(keepends=True)
      assert len(rows) == item.rows == 5000
      with item.path.open("wb") as stream:
          stream.write(header)
          for row_index, row in enumerate(rows):
              group = (file_index * 5000 + row_index) % 100_000
              stream.write(row.replace(b",-1.25,", f",{group:05d},".encode("ascii"), 1))
  assert len(files) == 100 and sum(f.rows for f in files) == 500_000
  assert all(len(f.headers) == 100 for f in files)
  assert sum(f.path.stat().st_size for f in files) == 100_000_000
  '@ | & $Python -
  ```
  生成後、コールド測定の前にWindowsを再起動する。PowerShellを開き直してリポジトリ直下へ移動し、`$Run` に先ほどの証跡フォルダーの絶対パス、`$Python` に venv の Python の絶対パスを戻す。下のブロックでコールド1回と直後のウォーム3回を別プロセスで実行する。取得、明示確認、検証・集計、出力検証、Excel生成・再読込検査・非置換確定を同じプロセスで実行し、確定成功後にWindowsのピークワーキングセットを採る。各回のExcelは一意のファイル名で証跡フォルダーに保存する。以下の直接呼出しは単一Pythonプロセス内で実行する。プロセスツリーに子が発生する別の計測経路では、子を含む同時点のワーキングセット合計の最大値を採る。
  ```powershell
  $env:PHASE_F_RUN = $Run
  $Probe = @'
  import ctypes
  from ctypes import wintypes
  from dataclasses import replace
  import json
  import os
  from pathlib import Path
  from time import perf_counter
  from uuid import uuid4
  from csv_automation.confirmation import prepare_confirmation
  from csv_automation.reading import SnapshotAcquirer
  from csv_automation.state import Controller, InputRequest
  from csv_automation.save_delivery import save_product_excel
  from csv_automation.validation_pipeline import StreamingValidationPipeline, ValidationStage
  from tools.p2_fixtures import Input, conditions_for

  class MemoryCounters(ctypes.Structure):
      _fields_ = [
          ("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
          ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
          ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
          ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
          ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
      ]

  root = Path(os.environ["PHASE_F_RUN"]) / "mixed"
  inputs = tuple(Input(path, tuple(f"c{i}" for i in range(100)), 5000)
                 for path in sorted(root.glob("mixed*.csv")))
  assert len(inputs) == 100
  controller = Controller()
  requests = tuple(InputRequest(item.path.stem, item.path) for item in inputs)
  start = perf_counter()
  acquisition = controller.begin_acquisition(requests)
  acquired = SnapshotAcquirer().acquire(requests, acquisition.cancel)
  assert acquired.diagnostics.total_errors == 0 and len(acquired.snapshots) == 100
  assert controller.finish_acquisition(acquisition, acquired.snapshots, acquired.diagnostics)
  acquired_at = perf_counter()
  controller.set_conditions(replace(conditions_for("mixed", inputs), groups=("c1",)))
  confirmation = controller.begin_confirmation()
  preview = prepare_confirmation(confirmation)
  assert controller.finish_confirmation(confirmation, preview)
  assert controller.confirm_mapping(preview)
  confirmed_at = perf_counter()
  validation = controller.begin_validation()
  def record_stage(stage):
      if stage is ValidationStage.CHECKING_OUTPUT:
          stage_times[stage] = perf_counter()

  stage_times = {}
  outcome = StreamingValidationPipeline().run_aggregation(validation, progress=record_stage)
  assert controller.finish_validation(validation, outcome)
  assert controller.view.can_save
  result = controller.view.result
  assert result.input_rows == 500_000 and result.group_rows == 100_000
  checked_at = perf_counter()
  target = root.parent / f"02-{os.environ['PHASE_F_SAMPLE']}-{uuid4().hex}.xlsx"
  saved = save_product_excel(controller, target)
  assert saved.committed and target.is_file(), saved.diagnostics
  saved_at = perf_counter()

  kernel = ctypes.WinDLL("kernel32", use_last_error=True)
  kernel.GetCurrentProcess.restype = wintypes.HANDLE
  memory = kernel.K32GetProcessMemoryInfo
  memory.argtypes = (wintypes.HANDLE, ctypes.POINTER(MemoryCounters), wintypes.DWORD)
  memory.restype = wintypes.BOOL
  counters = MemoryCounters()
  counters.cb = ctypes.sizeof(counters)
  if not memory(kernel.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
      raise ctypes.WinError(ctypes.get_last_error())
  acquisition_s = acquired_at - start
  aggregated_at = stage_times[ValidationStage.CHECKING_OUTPUT]
  validation_aggregation_s = aggregated_at - confirmed_at
  print(json.dumps(dict(run=os.environ["PHASE_F_SAMPLE"], acquisition_s=acquisition_s,
                        confirmation_s=confirmed_at - acquired_at,
                        validation_aggregation_s=validation_aggregation_s,
                        primary_s=acquisition_s + validation_aggregation_s,
                        with_confirmation_s=aggregated_at - start,
                        output_validation_s=checked_at - aggregated_at,
                        excel_save_s=saved_at - checked_at, end_to_end_s=saved_at - start,
                        groups=result.group_rows, xlsx=target.name,
                        peak_working_set_bytes=counters.PeakWorkingSetSize)))
  '@
  foreach ($Sample in 'cold','warm-1','warm-2','warm-3') {
      $env:PHASE_F_SAMPLE = $Sample
      $Row = $Probe | & $Python -
      if ($LASTEXITCODE -ne 0) { throw "Measurement failed ($Sample)" }
      $Row | Add-Content -Encoding ascii (Join-Path $Run '02-measurements.jsonl')
  }
  ```
  同じ枠組みで小規模・各上限ちょうどと1超過（ケースは `tools/p2_fixtures.py` と [P2計測記録](P2_MEMORY.md) を参照）を確認する。短い行、長い引用フィールド、多数グループ、繰り返し追加・再読込・失敗時の旧スナップショット併存も記録する。製品GUIの全工程時間（取得開始からxlsx確定、暫定180秒）、画面応答（暫定250ms）、取消要求から停止（確定中を除き暫定2秒）は工程3と合わせて別計測する。人の操作待ちがあれば時間を区分し、計測方法とプロセスツリーの採り方を残す。
- **期待結果**。100ファイル・100,000,000バイト・50万データ行・各100列を全件受理し、100,000グループのxlsxを確定する。主評価の時間は取得＋デコードを含む検証の60秒以内を、同時に行う集計も含めた `primary_s` で判定する。メモリは各回の取得から集計・Excel生成・確定までを通したピークの最大値が2GiB（2,147,483,648バイト）以内か判定する。確認準備と明示確認を含む合計も別に記録する。1超過に対しては全体を停止する。製品上限・性能条件は**実機セッションで決定**し、目標未達の場合は再評価の理由と残件を残す。
- **結果の記録先**。`02-measurements.jsonl`、各回のxlsx、`02-summary.md`（実バイト・ファイル・行・列・グループ数、4回の各値・最大値、境界試験、GUI全工程と応答、判定）。環境条件は工程1の記録へ追記する。

## 3. GUI主要操作（E8受入）

- [ ] **手順**。`& $Python -m csv_automation` で通常起動する。`tests/fixtures/spec_12_2/a.csv` と `b.csv` を追加し、自動判定・CP932の手動指定、プレビュー、解除・再読込を確認する。「列対応・条件を編集」で [SPEC §12.2](../SPEC.md#122-架空csvの受け入れ例と独立期待値) の8列・型・空欄とファイル別日付形式を設定する。「確認を準備」で対応・欠損・未対応の表示を確認し、「この列対応を確認」から「検証・集計を実行」へ進む。店舗別と店舗＋月を実行して独立期待値と照合し、「Excelを保存」で新規名に保存する。設定JSONを保存し、再起動後に読込とCSV再割り当てを実施して、明示確認と実行をやり直す。合成コピーに不正日付を入れて診断位置と総件数、診断レポート保存を確認する。時間のかかる取得・確認準備・検証、および保存確定前で取消を試し、処理中の終了要求と通常終了も確認する。
- **期待結果**。店舗別で東は4行・有効3件・合計200・平均66.67、西は2行・有効2件・750・375.00。店舗＋月は3群。入力または条件の変更と設定再適用で古い検証済み結果は失効する。不正データを含む入力では保存不可となり、診断JSONに明細やパスが出ない。取消・終了ではワーカーの停止を待ち、保存確定中は確定結果を待つ。確認準備中の終了確認の扱いと、条件編集中の閉じる操作・編集破棄・指標やグループの並べ替えに関するE8申し送りの扱いは**実機セッションで決定**する。
- **結果の記録先**。`03-gui.md`、合成データで撮影した画面、保存した架空のExcelと診断JSON。採用画像を [ポートフォリオ](PORTFOLIO.md#画面紹介) の該当位置に差し込む。

## 4. Excel本体での保存・再保存

- [ ] **手順**。工程3の出力と、[SPEC §8.1.1・§12.2](../SPEC.md#811-数値セルの判定契約) の精度・数式境界を含む出力を、ホストのExcelで開く。精度確認用に売上金額を `0.1` と `1234567890.123456` にした別グループを用意し、文字列キーに `001` と `=1+1`、日付キーに通常の日付を含める。集計結果と実行概要を確認し、別名で .xlsx に再保存する。元出力と再保存版を openpyxl（`data_only=False`）で読み、該当セルの座標・値・`data_type`・`number_format` を照合する。必要に応じてZIP内XMLの該当箇所も採取する。
- **期待結果**。Excelで修復要求なく開け、独立期待値と一致する。数値候補は値が保持され、精度境界値は文字列で保持される。先頭ゼロと数式風の文字列が保持され、日付は日付セル、平均は指定桁の書式となる。再保存後も値と意味上の型が保持される。
- **結果の記録先**。`04-excel.md`（Excel版、座標、前後の値・型・書式、修復有無）、元出力と再保存版、必要なXML抜粋。

## 5. 非置換保存とrename競合

- [ ] **手順**。工程3で既存の .xlsx を保存先に選び、Excel保存の前後で `Get-FileHash` を比較する。OSの確定直前競合は、下記をPowerShellで実行する。保存部品が一時ファイルの準備を返した後に別プロセスで同名を排他作成し、Windowsの実際のrenameを通す。
  ```powershell
  $env:PHASE_F_RUN = $Run
  @'
  import os
  from pathlib import Path
  import subprocess
  import sys
  from csv_automation.saving import prepare_save

  class Cancel:
      is_cancelled = False

  root = Path(os.environ["PHASE_F_RUN"]) / "rename-race"
  root.mkdir()
  target = root / "race.xlsx"
  prepared = prepare_save(target, (), Cancel(), lambda stream: stream.write(b"prepared"))
  try:
      subprocess.run([sys.executable, "-c",
                      "import sys; from pathlib import Path; "
                      "with_open = Path(sys.argv[1]).open('xb'); "
                      "with_open.write(b'competitor'); with_open.close()", str(target)], check=True)
      outcome = prepared.commit()
      print(outcome)
      assert not outcome.committed
      assert outcome.diagnostics.errors[0].code == "save_conflict"
      assert target.read_bytes() == b"competitor"
  finally:
      prepared.discard()
  assert sorted(path.name for path in root.iterdir()) == ["race.xlsx"]
  '@ | & $Python -
  if ($LASTEXITCODE -ne 0) { throw 'rename race failed' }
  ```
- **期待結果**。同名の既存ファイルと競合側の内容が維持され、アプリは失敗を通知し別名または別の保存先を選べる。競合でアプリ側の成果物は公開されず、所有している一時ファイルは後始末される。
- **結果の記録先**。`05-save-race.md`（GUI通知、SHA-256、競合に使った順序、確定結果と後始末）。

## 6. Windows Sandbox内のフォルダーへの保存

- [ ] **手順**。準備PRのビルド設定から工程9のビルドコマンドを先に実行し、配布物を用意する。新規Windows Sandboxに配布一式と合成A/Bだけを渡す。Pythonや依存は導入せず、Sandbox内の書込可能なローカルフォルダー（例 `%USERPROFILE%\Documents\PhaseF`）でexeを起動する。工程3の入力から新規Excel・設定JSON・診断レポートをそのフォルダーへ保存する。Sandbox終了前に検証用の証跡をホストへ退避する。
- **期待結果**。クリーン環境で保存が完了し、生成物が読める。同名がある場合は既存物を保持する。起動がブロックされた場合は保存を未実施と記録する。ブロック表示、時刻、ハッシュ、取得可能なイベントを採取し、セキュリティ設定を変更しない。
- **結果の記録先**。`06-sandbox.md`（ゲストOS・利用可能メモリ、形式、保存結果、ブロックの観測事実）、出力と画面。

## 7. 単一インスタンスと起動時回復

- [ ] **手順**。専用PowerShellで `$env:LOCALAPPDATA = Join-Path $Run '07-appdata'` と設定し、同じ環境を継承する `Start-Process -FilePath $Python -ArgumentList '-m','csv_automation' -PassThru` で2回起動する。二重起動を通知した側を閉じ、先発側の正常終了後および合成データでの先発側強制終了後に、同じロックファイルを残した状態で再起動する。工程9でビルド後、同じ `LOCALAPPDATA` を継承する環境で、`onedir` と `onefile` の各exeを形式ごとに2回起動し、後発の通知・終了と先発の継続を確認する。
- [ ] **手順**。アプリ終了後、同環境の `CsvAutomation\save-recovery` にUTF-8 BOMなしの `<任意の32桁hex>.path` を作り、合成ファイル `.csv-automation-<32桁hex>.tmp` の絶対パスだけを改行なしで記録する。通常ファイルで「はい」と既定の「いいえ」、対象なし、不正記録、削除失敗（対象を `FileShare.None` で開いて同意し、解放後に再起動）、確認中に別ファイルへ差し替えを個別に試す。別の合成データで、対象自体がシンボリックリンクのケースと、親のパスにジャンクションを含むケース（`New-Item -ItemType Junction`）を試す。可能ならOneDriveオンデマンドのローカル利用可能なフォルダーで非リンクの再解析ポイントも確認する。リンク作成権限や対象環境がなければ未実施理由を記録する。
- **期待結果**。後発は「既に起動しています。」を通知して正常終了し、先発だけが回復と通常操作を行う。先発が終了するとOSがロックを解放する。通常の残存物は同意時だけ削除され、拒否・対象なしでは記録だけ解除される。不正・リンク・差し替えでは対象を保護する。入出力の失敗で残った記録は再起動後に再試行する。非リンクの再解析ポイントには種類・命名・同一性の通常検査を適用する。
- **結果の記録先**。`07-recovery.md`（起動方法・exe形式、プロセスID・終了コード・各通知、記録と対象の前後状態、リンク種別、スキップ理由）。

## 8. ログのローテーションとロック

- [ ] **手順**。アプリ終了中に専用の `LOCALAPPDATA`（例 `08-appdata`）を設定し、`CsvAutomation\logs\application.log` を1,048,576バイトの合成ファイルにする。PowerShellで `[IO.File]::Open($Log, 'Open', 'Read', 'ReadWrite')` を使い、削除共有を許さないハンドルを保持する。同じ環境で通常起動し、合成CSVを追加・検証・集計して、ログ追加に伴うローテーションを発生させる。ハンドルを `.Dispose()` で閉じ、入力取得・検証をもう一度実行する。
- **期待結果**。ロック中は改名に失敗し、その回のログ行は記録されない。処理自体は継続し、結果表示・通常操作ができる。解放後は `application.log.1` へ改名され、現行ログへ新たなUTF-8 JSON Linesの記録が再開する。新規ログに入力パスや明細が出ない。
- **結果の記録先**。`08-log.md`（ロック共有モード、ロック前・中・解放後のサイズとタイムスタンプ、画面結果、新規ログのサンプル）。

## 9. exeビルド・起動と配布形式

- [ ] **手順**。準備PRのファイルを含むWindows作業ツリーへ移動する。そのルートに工程1と同じ方法で `.venv-windows` を用意し、`$Python` をその `Scripts\python.exe` に設定して次を実行する。
  ```powershell
  & $Python -m pip install -r requirements-build-windows.txt
  & $Python -m pip check
  & $Python -m PyInstaller --version
  .\build_windows.bat
  if ($LASTEXITCODE -ne 0) { throw 'onedir build failed' }
  .\build_windows.bat onefile
  if ($LASTEXITCODE -ne 0) { throw 'onefile build failed' }
  ```
  既定は開発時の暫定形式 `onedir`（D-33）で、明示指定も可能。成果物は `dist\onedir\CsvAutomation\` 一式、または `dist\onefile\CsvAutomation.exe`。中間物は `build\` 配下に形式別に作られる。ホストと新規Sandboxで各形式を起動し、操作可能になるまでと終了を確認する。一般ユーザーで日本語・空白を含む場所、表示倍率を変えた環境、可能なら別PCも試す。工程6の一連の操作を各形式で確認し、セキュリティソフトの表示・ブロックと観測時の設定を記録する。
- **期待結果**。依存が揃い、ホストとPython未導入のクリーン環境で起動・終了して、必要な操作を完了できる。起動速度（初回・再起動）、配布のしやすさ（一式のサイズ・ファイル数・展開や一時領域）、セキュリティソフトの反応を比較する。正式配布形式、署名・インストーラーの要否は**実機セッションで決定**する。証跡が足りない場合は保留理由を記録する。
- **結果の記録先**。`09-packaging.md`（SHA、ビルドログ・依存版・ハッシュ、環境別測定値と反応、判断と根拠）、決定事項は [DECISIONS.md](../DECISIONS.md) に追記する。

## 10. P2のWindows残件

- [ ] **手順**。[P2手順書](WINDOWS_P2.md) の「ctime互換性修正後の再検証」「日本語パス・CP932の実ファイル検証」「ファイルロック」「OneDrive」の各節を、現在のクローンから新規の検証フォルダーで実行する。P2当時のコピー元、ファイル数、169件という収集数は履歴として扱い、工程1のSHAと現在の試験結果を記録する。個別の旧失敗試験、`test_acquisition_metadata.py`、構文確認、日本語・空白パス、AUTOと手動CP932（利用者定義文字を含む）、不正後半バイト、排他ロック中と解放後、原本ハッシュを確認する。OneDriveは同期中・同期完了後の小さな合成CSVで確認し、未使用やオンライン専用・オフラインの未検証状態は個別に記録する。P2から持ち越した性能、Excel本体、Sandbox、配布の項目は工程2・4・6・9の証跡を参照する。
- **期待結果**。変更されていないファイルを取得でき、取得中変更や排他ロックは安全に拒否される。後半の不正入力でも部分成功せず、解放後に取得でき、入力ハッシュが一致する。OneDriveでは実際に確認した同期状態と結果が対応する。
- **結果の記録先**。`10-p2.md` と実行トランスクリプト（必要に応じてコピーマニフェスト）、未解決項目は [PROGRESS.md](../PROGRESS.md) に追記する。
