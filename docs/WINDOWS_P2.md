# P2 CSV読み込み基盤のWindows検証準備

2026-11-15作成。**手順のみ。Windowsへのコピー・テスト・新規依存導入はまだ実行していない。**
P2は取得/デコード/CSV構造読込まで。列対応・型検証・集計・GUI接続・Excel保存は対象外。
P1全体は未完了。Sandboxのonedir/onefile両形式ブロック（原因未確定）、onefile問題、
正式納品形式未決定、別PC等の課題を維持する。セキュリティ設定/実行ポリシーを変更しない。

## コピー元・コピー先と対象

- コピー元：WSL Ubuntuの`/home/<user>/projects/csv-automation`。
  PowerShellでは`\\wsl.localhost\Ubuntu\home\<user>\projects\csv-automation`。
  Ubuntuは今回のWSL_DISTRO_NAMEで確認済み。WSLを起動してから実行する。
- 新規コピー先：`$env:USERPROFILE\projects\csv-automation-p2-win-<日時>-<GUID>\日本語 検証`。
  現在の利用者なら`C:\Users\<user>\projects\...`。スクリプトが実際のパスを表示する。
- 既存の`C:\Users\<user>\projects\csv-automation-win`と
  `C:\Users\<user>\projects\csv-automation-p1-verified`は使用/更新しない。
- コピーはGitのHEADだけでなく**未コミットの作業ツリー**から行う。実行中はソースを編集しない。
  コピー元/先のSHA-256を照合し、manifestに残す。新規フォルダが衝突したら停止し、既存物を再利用しない。

| ファイル | 用途 |
| --- | --- |
| `src/csv_automation/*.py` 全7件 | P1中核と新規reading.py。部分コピーしない |
| `tests/*.py` 全9件 | P1/P2計169件。test_reading.py、test_reading_review.py、test_reading_preflight.pyを含む |
| `pyproject.toml`、`run_gui.py` | Python版条件・pytest設定・既存入口 |
| `requirements-dev.txt` | 任意のpytest用固定依存。unittest単独なら導入不要 |
| `SPEC.md`、`IMPLEMENTATION_PLAN.md`、`PROGRESS.md`、`DECISIONS.md`、`README.md` | 契約・履歴・期待結果 |
| `docs/*.md` | ARCHITECTURE、WINDOWS_P1、WINDOWS_P2、P2_MEMORY、DEPENDENCIES |

コピーしない：`.git`、`.venv*`、`__pycache__`、`.pytest_cache`、`*.egg-info`、`build`、`dist`、
`.benchmarks`（約188MBの合成CSV/旧実装/ローカル計測ログ）、`scripts/measure_reading_memory.py`
（Linux resource使用の計測器）、ビルド/Excel用requirements、業務CSV/認証情報。
大規模CSVをコピーしなくても50万/50万1件境界はunittestがメモリ内で生成して検証する。

## PowerShell：上書きしないコピー

Windows PowerShell 5.1またはPowerShell 7を一般ユーザーで開く。全ブロックを同じセッションで順に実行する。
`.ps1`の起動やActivate.ps1を使わないため、実行ポリシー変更は不要。
コピー途中で失敗した場合はそのフォルダを保持し、このブロックを再実行して**別の新規フォルダ**を作る。

```powershell
$ErrorActionPreference = 'Stop'
$Source = '\\wsl.localhost\Ubuntu\home\<user>\projects\csv-automation'
if (-not (Test-Path -LiteralPath $Source -PathType Container)) { throw 'WSLコピー元が見つかりません' }
$Tag = (Get-Date -Format 'yyyyMMdd-HHmmss') + '-' + [guid]::NewGuid().ToString('N')
$RunRoot = Join-Path $env:USERPROFILE ('projects\csv-automation-p2-win-' + $Tag)
if (Test-Path -LiteralPath $RunRoot) { throw 'コピー先が既存です。停止します' }
New-Item -ItemType Directory -Path $RunRoot -ErrorAction Stop | Out-Null
$Project = Join-Path $RunRoot '日本語 検証'
New-Item -ItemType Directory -Path $Project -ErrorAction Stop | Out-Null

$RootFiles = @('SPEC.md','IMPLEMENTATION_PLAN.md','PROGRESS.md','DECISIONS.md',
              'README.md','pyproject.toml','requirements-dev.txt','run_gui.py')
$Files = @($RootFiles | ForEach-Object { Get-Item -LiteralPath (Join-Path $Source $_) })
foreach ($Tree in @('src','tests','docs')) {
    $Extension = if ($Tree -eq 'docs') { '.md' } else { '.py' }
    $Files += @(Get-ChildItem -LiteralPath (Join-Path $Source $Tree) -Recurse -File |
        Where-Object { $_.Extension -eq $Extension -and $_.FullName -notmatch '[\\/]__pycache__[\\/]' })
}
$Files = @($Files | Sort-Object FullName -Unique)
$Manifest = @()
foreach ($File in $Files) {
    $Relative = $File.FullName.Substring($Source.Length + 1)
    $Destination = Join-Path $Project $Relative
    $Parent = Split-Path -Parent $Destination
    if (-not (Test-Path -LiteralPath $Parent)) {
        New-Item -ItemType Directory -Path $Parent -ErrorAction Stop | Out-Null
    }
    $Before = (Get-FileHash -LiteralPath $File.FullName -Algorithm SHA256).Hash
    $InputStream = [IO.File]::OpenRead($File.FullName)
    try {
        $OutputStream = [IO.File]::Open($Destination, [IO.FileMode]::CreateNew,
                                      [IO.FileAccess]::Write, [IO.FileShare]::None)
        try { $InputStream.CopyTo($OutputStream) } finally { $OutputStream.Dispose() }
    } finally { $InputStream.Dispose() }
    $After = (Get-FileHash -LiteralPath $File.FullName -Algorithm SHA256).Hash
    $Copied = (Get-FileHash -LiteralPath $Destination -Algorithm SHA256).Hash
    if ($Before -ne $After -or $Before -ne $Copied) { throw "コピー中の変更/不一致: $Relative" }
    $Manifest += [pscustomobject]@{ Path=$Relative; SHA256=$Copied; Bytes=$File.Length }
}
$ManifestPath = Join-Path $RunRoot 'copy-manifest.json'
$ManifestStream = [IO.File]::Open($ManifestPath, [IO.FileMode]::CreateNew)
$ManifestWriter = New-Object IO.StreamWriter($ManifestStream, (New-Object Text.UTF8Encoding($false)))
try { $ManifestWriter.Write(($Manifest | ConvertTo-Json -Depth 3)) }
finally { $ManifestWriter.Dispose() }
Write-Host "コピー元: $Source"
Write-Host "コピー先: $Project"
Write-Host "証跡: $ManifestPath"
Write-Host "コピー件数: $($Manifest.Count)"
Set-Location -LiteralPath $Project
```

コピー対象は許可リストで限定し、ファイル作成はCreateNewとする。`Copy-Item -Force`、
`robocopy /MIR`、既存フォルダへの展開、Git checkout/clean/resetは使わない。

## PowerShell：実行環境と全件テスト

新規コピー内で専用venvを新しく作る。既存P1のvenvは更新しない。
Python 3.12がなければ停止して不足として報告する（システムへの導入を自動化しない）。

```powershell
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:PYTHONUTF8 = '1'
$env:PYTHONPATH = Join-Path $Project 'src'
$env:CSV_AUTOMATION_GUI_TESTS = '0'
$OutputEncoding = New-Object Text.UTF8Encoding($false)
$LogPath = Join-Path $RunRoot 'windows-validation.txt'
Start-Transcript -Path $LogPath -NoClobber
py -3.12 --version
if ($LASTEXITCODE -ne 0) { throw 'Python 3.12を確認してください' }
if (Test-Path -LiteralPath '.venv-windows') { throw '既存venvを上書きしません' }
py -3.12 -m venv .venv-windows
if ($LASTEXITCODE -ne 0) { throw 'venv作成失敗' }
$Python = Join-Path $Project '.venv-windows\Scripts\python.exe'
& $Python -B -c "import sys,platform; print(sys.version); print(platform.platform()); print(platform.machine()); print(sys.executable)"
& $Python -B -m unittest discover -s tests -v
if ($LASTEXITCODE -ne 0) { throw 'unittest失敗。ログを確認' }
& $Python -B -c "from pathlib import Path; ps=[*Path('src').rglob('*.py'),*Path('tests').rglob('*.py'),Path('run_gui.py')]; [compile(p.read_bytes(),str(p),'exec') for p in ps]; print('syntax OK',len(ps),'files')"
if ($LASTEXITCODE -ne 0) { throw '構文検証失敗' }
```

unittestは169件を収集する。WSLの既報は168成功・実GUI1スキップだが、Windowsでは
Tkinter存在時の「Tkinter欠如環境だけ」の試験、未有効化の実GUI試験、シンボリックリンク作成不可の試験が
スキップになり得る。通常は2〜3スキップがあり得るため、理由を個別記録する。権限設定を変えて解消しない。
全件数・失敗/エラー0・スキップ理由を確認し、WSLと同じ成功件数を強要しない。

pytestも実行する場合だけ、**新規venv内**へrequirements-devを導入する（ネットワークが必要）。
中核の実行にopenpyxl/PyInstallerは不要。pip/pytestが使えなければ未実施として残し、システムを変更しない。

```powershell
& $Python -m pip install -r requirements-dev.txt
if ($LASTEXITCODE -ne 0) { throw 'テスト依存の導入失敗' }
& $Python -m pip check
if ($LASTEXITCODE -ne 0) { throw '依存不整合' }
& $Python -m pip freeze
& $Python -B -m pytest -q -p no:cacheprovider
if ($LASTEXITCODE -ne 0) { throw 'pytest失敗' }
```

CSV読み込みはGUI未接続なので、GUIでのCSV選択を検証できたと扱わない。
実GUI回帰も行う場合は表示環境でのみ次を実行し、実行後は0に戻す。

```powershell
$env:CSV_AUTOMATION_GUI_TESTS = '1'
try {
    & $Python -B -m unittest discover -s tests -p test_entrypoint.py -v
    if ($LASTEXITCODE -ne 0) { throw 'GUI回帰失敗' }
} finally { $env:CSV_AUTOMATION_GUI_TESTS = '0' }
```

## 日本語パス・CP932の実ファイル検証

全件テストに加え、新規の合成CSVだけを日本語/空白パスへ排他的に作成する。
既存入力を編集しない。PowerShellから渡すPythonはASCIIのエスケープ表記で、コンソール経由の文字化けを避ける。
以下は正常2入力、CP932手動/AUTO、利用者定義文字、後半不正バイトの事前拒否、原本不変を確認する。

```powershell
$env:P2_FIXTURE_ROOT = Join-Path $RunRoot ('日本語 CSV 検証-' + [guid]::NewGuid().ToString('N'))
@'
import codecs, hashlib, os
from dataclasses import replace
from pathlib import Path
from csv_automation.contracts import Encoding
from csv_automation.reading import CsvReader, SnapshotAcquirer, InputReadError
from csv_automation.state import InputRequest
class Cancel:
    is_cancelled = False
root = Path(os.environ['P2_FIXTURE_ROOT'])
root.mkdir(exist_ok=False)
text = '\u5217\r\n\u65e5\u672c\u8a9e\u2460\ue000\ue757\r\n'
fixtures = [('UTF8-BOM.csv', codecs.BOM_UTF8 + text.encode('utf-8')),
            ('CP932.csv', text.encode('cp932')),
            ('invalid-CP932.csv', b'h\nx\n\x81')]
for name, content in fixtures:
    with (root / name).open('xb') as f:
        f.write(content)
hashes = {n: hashlib.sha256((root / n).read_bytes()).hexdigest() for n, _ in fixtures}
requests = tuple(InputRequest(str(i), (root / n).resolve(strict=True))
                 for i, (n, _) in enumerate(fixtures))
outcome = SnapshotAcquirer().acquire(requests, Cancel())
assert outcome.diagnostics.total_errors == 0
snapshots = outcome.snapshots
reader = CsvReader()
with reader.stream_many(snapshots[:2], Cancel()) as streams:
    assert [s.encoding for s in streams] == [Encoding.UTF8_BOM, Encoding.CP932]
    assert [s.record_count for s in streams] == [1, 1]
    assert all(tuple(r.values for r in s) == ((text.split('\r\n')[1],),) for s in streams)
with reader.stream(replace(snapshots[1], encoding=Encoding.CP932), Cancel()) as rows:
    assert len(tuple(rows)) == 1
try:
    with reader.stream_many(snapshots, Cancel()):
        raise AssertionError('invalid file exposed valid prefix')
except InputReadError as error:
    assert error.code == 'decode', error.code
for name, expected in hashes.items():
    assert hashlib.sha256((root / name).read_bytes()).hexdigest() == expected
print('Japanese path / CP932 / no partial batch / unchanged inputs: OK')
print(root)
'@ | & $Python -B -
if ($LASTEXITCODE -ne 0) { throw '日本語パス/CP932試験失敗' }
```

## ファイルロック

アプリケーション名だけではロック条件が不明なので、合成CP932.csvを.NET FileShare.Noneで読み取りロックする。
この間は取得失敗・部分成功なしを期待し、解放後の再取得成功と同一ハッシュを確認する。
Excel等を使う任意試験は共有モード次第で取得成功もあり得る。内容変更なしのread共有を不具合とは扱わない。

```powershell
$LockedPath = Join-Path $env:P2_FIXTURE_ROOT 'CP932.csv'
$BeforeLockHash = (Get-FileHash -LiteralPath $LockedPath -Algorithm SHA256).Hash
$env:P2_LOCKED_INPUT = $LockedPath
$ReadProbe = @'
import os
from pathlib import Path
from csv_automation.reading import SnapshotAcquirer
from csv_automation.state import InputRequest
class Cancel:
    is_cancelled = False
request = InputRequest('lock', Path(os.environ['P2_LOCKED_INPUT']).resolve(strict=True))
outcome = SnapshotAcquirer().acquire((request,), Cancel())
if os.environ['P2_EXPECT_LOCKED'] == '1':
    assert outcome.snapshots == ()
    assert outcome.diagnostics.total_errors == 1
    assert outcome.diagnostics.errors[0].code == 'io'
    print('exclusive lock: safe failure OK')
else:
    assert outcome.diagnostics.total_errors == 0
    assert len(outcome.snapshots) == 1
    print('unlocked: acquisition OK')
'@
$LockHandle = [IO.File]::Open($LockedPath, [IO.FileMode]::Open,
                            [IO.FileAccess]::Read, [IO.FileShare]::None)
try {
    $env:P2_EXPECT_LOCKED = '1'
    $ReadProbe | & $Python -B -
    if ($LASTEXITCODE -ne 0) { throw 'ロック中の失敗処理を確認' }
} finally { $LockHandle.Dispose() }
$env:P2_EXPECT_LOCKED = '0'
$ReadProbe | & $Python -B -
if ($LASTEXITCODE -ne 0) { throw 'ロック解放後の再取得失敗' }
if ((Get-FileHash -LiteralPath $LockedPath -Algorithm SHA256).Hash -ne $BeforeLockHash) {
    throw '合成入力のハッシュが変化しました'
}
```

## OneDrive

OneDrive未使用なら未実施と記録する。個人/組織の同期先が複数ある場合は対象を明示する。
既存業務ファイルやP1検証フォルダを使わず、作成済みの**小さな合成CP932.csvだけ**を新しい専用フォルダへコピーする。
同期対象に入るため、実業務データ/ソース/venv/大規模ベンチマークは置かない。

```powershell
$OneDriveRoot = $env:OneDrive  # 別の同期ルートを試す場合は、その実在パスを明示指定
if ([string]::IsNullOrEmpty($OneDriveRoot) -or
    -not (Test-Path -LiteralPath $OneDriveRoot -PathType Container)) {
    throw 'OneDrive未使用/パス未確認。試験は未実施として記録'
}
$OneDriveCase = Join-Path $OneDriveRoot ('CSV 日本語検証-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $OneDriveCase -ErrorAction Stop | Out-Null
$CloudInput = Join-Path $OneDriveCase 'CP932.csv'
$LocalInput = Join-Path $env:P2_FIXTURE_ROOT 'CP932.csv'
$CloudRead = [IO.File]::OpenRead($LocalInput)
try {
    $CloudWrite = [IO.File]::Open($CloudInput, [IO.FileMode]::CreateNew)
    try { $CloudRead.CopyTo($CloudWrite) } finally { $CloudWrite.Dispose() }
} finally { $CloudRead.Dispose() }
$env:P2_LOCKED_INPUT = $CloudInput
$env:P2_EXPECT_LOCKED = '0'
$ReadProbe | & $Python -B -
if ($LASTEXITCODE -ne 0) { throw 'OneDrive上の取得に失敗。同期状態/診断を記録' }
if ((Get-FileHash -LiteralPath $CloudInput -Algorithm SHA256).Hash -ne
    (Get-FileHash -LiteralPath $LocalInput -Algorithm SHA256).Hash) { throw 'OneDriveコピー不一致' }
```

OneDriveの同期完了表示を確認し、同じReadProbeを再実行する。取得後は次の追加確認を行う。

```powershell
@'
import os
from dataclasses import replace
from pathlib import Path
from csv_automation.contracts import Encoding
from csv_automation.reading import SnapshotAcquirer, CsvReader
from csv_automation.state import InputRequest
class Cancel:
    is_cancelled = False
path = Path(os.environ['P2_LOCKED_INPUT']).resolve(strict=True)
outcome = SnapshotAcquirer().acquire((InputRequest('cloud', path),), Cancel())
assert outcome.diagnostics.total_errors == 0
with CsvReader().stream(replace(outcome.snapshots[0], encoding=Encoding.CP932), Cancel()) as rows:
    assert rows.record_count == 1
    assert sum(1 for _ in rows) == 1
print('OneDrive CP932 read OK')
'@ | & $Python -B -
if ($LASTEXITCODE -ne 0) { throw 'OneDrive CSV構造検査失敗' }
Stop-Transcript
```

- 同期ルート種別・同期中/完了・ローカル利用可/クラウドのみ・成功/診断・原本ハッシュを記録する。
- ローカル利用可能な合成CSVでの成功を、オンライン専用プレースホルダーやオフライン試験の成功と扱わない。
  この手順では既存入力の削除、クラウドのみへの強制切替、ネットワーク/セキュリティ設定変更を行わない。
- 同期中の外部変更の完全検出は保証しない。取得中は合成入力も編集しない。同期による失敗時は
  診断/同期状態を記録し、安定後に別操作で再試行する。原因を推定して成功へ書き換えない。

## 記録と受け入れ条件

1. copy-manifest.json、コピー元HEAD（現状cd9e230、未コミット変更あり）、実行日時/Windows版/Python版とアーキテクチャを記録。
2. unittest/任意pytestは169件収集、失敗/エラー0。各スキップの理由を記録。pip check/依存版、構文検証も記録。
3. 日本語/空白パス・AUTO/手動CP932・全入力事前拒否・ロック中安全失敗/解放後成功・原本不変を確認。
4. OneDriveは確認できた状態だけ記録。未使用/未実施、オンライン専用/オフライン未検証を明示。
5. ブロックされたら表示・時刻・対象ハッシュ・取得可能なイベントを記録し停止する。
   Smart App Control/Norton/Defender/実行ポリシーを無効化したり除外を追加したりしない。
6. 今回はPythonのCSV読み込み基盤の検証。exeビルド/配布/起動の成功やP1完了を意味しない。
   ログには利用者パスが含まれるため、外部共有前に内容を確認する。検証用ファイルは勝手に削除しない。


## ctime互換性修正後の再検証（D-39）

修正前Windows 11/Python 3.12.10では163件中1失敗・2スキップ。stat/fstatのctime差を実機確認済み。
上の169件は修正後の収集件数であり、まだWindowsで成功したという記録ではない。
既存のWindows検証フォルダを更新せず、冒頭のコピーを再実行して別の新規フォルダへ現在の作業ツリーをコピーする。
test_acquisition_metadata.py（新規6件）もコピー対象へ自動的に含まれる。

新規フォルダで環境を準備した後、次を順に実行する。

```powershell
$env:PYTHONPATH = (Join-Path $Project 'src') + ';' + (Join-Path $Project 'tests')
& $Python -B -m unittest test_reading.ReadingTests.test_growth_after_preflight_reads_at_most_budget_plus_one -v
if ($LASTEXITCODE -ne 0) { throw '旧失敗試験が未解決' }
& $Python -B -m unittest discover -s tests -p test_acquisition_metadata.py -v
if ($LASTEXITCODE -ne 0) { throw 'メタデータ回帰失敗' }
& $Python -B -m unittest discover -s tests -v
if ($LASTEXITCODE -ne 0) { throw '全件回帰失敗' }
# pytestを導入済みの場合だけ実行
& $Python -B -m pytest -q -p no:cacheprovider
if ($LASTEXITCODE -ne 0) { throw 'pytest失敗' }
```

期待：旧失敗試験の[6]/byte_limitの検査に成功、新規6件成功、全169件の失敗/エラー0。
スキップ数はTkinter/シンボリックリンク権限等に依存するため理由を記録する。
stat/fstatのctime値が一致する必要はなく、無変更入力の取得成功と途中変更拒否が必要。
日本語パス/CP932/ロックの手動確認も再実行し、今回の結果を従来記録と区別する。
