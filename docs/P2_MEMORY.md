# P2読み込みメモリ比較（2026-11-15）

## 条件

- WSL2 / Linux 6.6.87.2-microsoft-standard-WSL2 x86_64 / glibc 2.39、Python 3.12.3。CPU AMD Ryzen 9 7940HS（16論理CPU）、WSLメモリ30,978 MiB、swap 8,192 MiB。開始時available約29,754 MiB。Windows実機の計測ではない。
- 各ケースを新規Pythonプロセスで4回、修正前20列→修正前100列→修正後read 20列→100列→stream 20列→100列の順に逐次実行。OSキャッシュは消去していない。初回を厳密なcold I/Oとは呼ばず、仕様のcold 1回/warm 3回の完全な代替とは扱わない。
- Linux resource.getrusage(RUSAGE_SELF).ru_maxrss / 1024のピークMiB（1 MiB=1,048,576 bytes）。入力bytesとモジュール/解析/全行消費を含む。データ生成は別プロセスで除外。SnapshotAcquirerの取得処理・旧入力併存・GUI・型付き行・出力は含まない。
- 時間は解析開始から全行消費まで。readではRawCsvを保持、streamでは1行ずつ件数/フィールド数/文字数だけ集計。両者の出力規模と入力SHA-256が全試行一致。値/追跡の同値性は別途回帰テストで検証。
- fixtureは今回専用の無作為名ディレクトリに排他的作成。実業務CSVを使用/変更しない。全ケースASCII、LF、非引用の合成入力であり、全Unicode/長大引用レコード等の最悪値保証ではない。

## 入力

| 入力 | bytes | データ行 | 列 | データ文字数 | SHA-256 |
| --- | ---: | ---: | ---: | ---: | --- |
| columns20.csv | 98,490,070 | 490,000 | 20 | 88,690,000 | a14825a62340aab46c00366dc8d3e552b5fe0412eda251b1553431305c2afb11 |
| columns100.csv | 98,490,390 | 328,300 | 100 | 65,660,000 | ccd804f1be9b9cd0d45f1503da6f4cea0b767627ddd8326642de9ff57033bb8b |

生成規則：ヘッダーはc0,c1,…をカンマ連結しLF。20列は先頭フィールド1234567890、残り19個123456789の行を490,000回（201 bytes/行）。100列は01を100個の行を328,300回（300 bytes/行）。各行LF、末尾もLF。生成は1,000行単位で書き込み、既存パスへ上書きしない。

## 結果

中央値と4試行の範囲。

| 列 | 経路 | ピークRSS中央値 MiB | 最小〜最大 MiB | 解析・消費時間中央値 秒 |
| --- | --- | ---: | --- | ---: |
| 20 | before/read | 1417.43 | 1417.31〜1417.43 | 15.384 |
| 100 | before/read | 2448.49 | 2448.43〜2448.67 | 17.244 |
| 20 | after/read | 1038.60 | 1038.51〜1038.61 | 14.024 |
| 100 | after/read | 2070.01 | 2069.98〜2070.10 | 15.343 |
| 20 | after/stream | 114.50 | 114.38〜114.62 | 10.520 |
| 100 | after/stream | 114.06 | 114.00〜114.12 | 10.866 |

20列では互換readのRSSが約26.7%、streamは修正前read比約91.9%減。100列では互換readが約15.5%、streamは約95.3%減。ただしstreamは全行保持という別の仕事を行わない。互換APIまで約114 MiBになったと解釈しない。

## 分析と残課題

- 修正前は固定bytes、デコード全文str、StringIO内部の全文バッファ、全RawRecord/SourceRef/フィールドstr/tupleが併存。ASCIIでもStringIOは大きな内部領域を持ち、この入力では除去により約379 MiB削減した。100列・短い値では文字本体より多数のPythonオブジェクトの費用が支配的になる。
- read/read_manyの全文・全行保持はAPI互換性のため残す。StringIOを物理行iteratorに置き換えても全行分の費用は除去できない。100列で約2,070 MiBの残存費用がある。
- streamは固定bytesを保持し、64 KiB単位の増分デコード/検査と標準csvの行供給で全文/全行を保持しない。全体の方式判定、構造検査、行供給の再走査を行い、原本は開き直さない。行をlist等へ溜め直す利用側では低メモリを保証できない。
- 型検証層は未実装。接続前に、複数入力合計の予算・一括不採用・暫定行の破棄・型付きデータ保有量・専用証跡を設計する。completedはEOFだけでありVALID証跡ではない。
- Windows/最大フィールド/非ASCII/旧新入力併存/型検証以降を含めた全工程の計測は未実施。P1のSandbox両形式ブロック、onefile問題、正式納品形式未決定は残す。

## 再実行と記録

計測器はscripts/measure_reading_memory.py（Linux標準ライブラリのみ）。例：

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python3 -B scripts/measure_reading_memory.py .benchmarks/p2-memory-eks9ymph/columns20.csv --mode stream
```

修正前は同コマンドに`--implementation .benchmarks/p2-memory-eks9ymph/reading_before.py --mode read`を指定。今回の修正前コピーSHA-256は`564dd58cb9453c985bd69f931783fd44b05100a2691412b82241cb7fdf1287c0`。初回P2の未コミットreading.pyを変更前に複製したものでHEADのP1コードではない。fixture/コピー/元JSONLはローカルの同ディレクトリに保持し、.gitignoreで除外する。次の表に全24回の測定値を残す。

| stage | mode | 入力 | 回 | RSS MiB | 解析・消費 秒 | 読込等込み 秒 |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| before | read | columns20.csv | 1 | 1417.31 | 16.800 | 16.945 |
| before | read | columns20.csv | 2 | 1417.43 | 15.408 | 15.519 |
| before | read | columns20.csv | 3 | 1417.43 | 15.361 | 15.498 |
| before | read | columns20.csv | 4 | 1417.43 | 15.184 | 15.287 |
| before | read | columns100.csv | 1 | 2448.56 | 17.393 | 17.535 |
| before | read | columns100.csv | 2 | 2448.67 | 17.095 | 17.215 |
| before | read | columns100.csv | 3 | 2448.43 | 16.927 | 17.029 |
| before | read | columns100.csv | 4 | 2448.43 | 17.790 | 17.894 |
| after | read | columns20.csv | 1 | 1038.60 | 13.720 | 13.855 |
| after | read | columns20.csv | 2 | 1038.60 | 14.246 | 14.359 |
| after | read | columns20.csv | 3 | 1038.61 | 13.803 | 13.909 |
| after | read | columns20.csv | 4 | 1038.51 | 14.394 | 14.501 |
| after | read | columns100.csv | 1 | 2070.00 | 15.248 | 15.370 |
| after | read | columns100.csv | 2 | 2070.02 | 15.263 | 15.368 |
| after | read | columns100.csv | 3 | 2069.98 | 15.502 | 15.616 |
| after | read | columns100.csv | 4 | 2070.10 | 15.422 | 15.527 |
| after | stream | columns20.csv | 1 | 114.38 | 10.555 | 10.685 |
| after | stream | columns20.csv | 2 | 114.50 | 10.735 | 10.851 |
| after | stream | columns20.csv | 3 | 114.62 | 10.458 | 10.570 |
| after | stream | columns20.csv | 4 | 114.50 | 10.484 | 10.587 |
| after | stream | columns100.csv | 1 | 114.00 | 10.844 | 10.956 |
| after | stream | columns100.csv | 2 | 114.12 | 10.812 | 10.927 |
| after | stream | columns100.csv | 3 | 114.00 | 10.979 | 11.092 |
| after | stream | columns100.csv | 4 | 114.12 | 10.888 | 11.002 |

## N-1/N-2再レビュー後の事前検査追加（2026-11-15）

前節はM-1/M-2修正時点の履歴。N-1/N-2では供給前に標準csvによる全レコード検査を追加した。固定bytesからの再走査であり、全行保持は追加していない。stream_manyはこの検査を全入力について完了し、合計件数予算を引き継いでから各入力のstreamを供給する。追加メモリは入力数分のメタデータ・ヘッダー・供給バッファで、全データ行数に比例する保有は行わない。

同じ2入力fixtureを使い、同じ環境・計測器で**単独stream**を修正前後それぞれ2回、新規プロセスで逐次実行した。cache消去なし。各回の値と記録ファイルは下表。今回の時間は短い比較の参考値で、他プロセス/キャッシュ等の変動を排除した性能保証ではない。複数入力の最大ヘッダー/100本同時バッファを含む最悪ケースの実測は未実施。

| 入力 | 前RSS中央値 MiB | 後RSS中央値 MiB | 前解析・消費 秒 | 後解析・消費 秒 |
| --- | ---: | ---: | ---: | ---: |
| columns20.csv | 114.56 | 114.56 | 10.040 | 10.915 |
| columns100.csv | 114.19 | 114.12 | 10.091 | 11.452 |

RSSは約114〜115 MiBの範囲を維持した。再走査による時間増を確認。全件保持APIは今回も全文str/全行tupleを持ち、以前の20列約1,039 MiB・100列約2,070 MiBという制約を解消したとは扱わない。今回read/read_manyは再計測していない。

修正前コピーは同ディレクトリのreading_before_n_review.py、SHA-256は`cdbab6614d3396d1e010cb7093dd1174a8fe05de9fbf16745f713f689e8290f5`。計測コマンドは前節と同じで、--implementationをこのコピーへ変更する。元JSONLはn-review-measurements.jsonlとしてローカルに保持する。

| stage | 入力 | 回 | RSS MiB | 解析・消費 秒 | 読込等込み 秒 |
| --- | --- | ---: | ---: | ---: | ---: |
| before | columns20.csv | 1 | 114.50 | 10.231 | 10.426 |
| before | columns20.csv | 2 | 114.62 | 9.848 | 9.958 |
| before | columns100.csv | 1 | 114.12 | 10.131 | 10.296 |
| before | columns100.csv | 2 | 114.25 | 10.052 | 10.155 |
| after | columns20.csv | 1 | 114.50 | 10.920 | 11.012 |
| after | columns20.csv | 2 | 114.62 | 10.910 | 11.000 |
| after | columns100.csv | 1 | 114.12 | 11.442 | 11.528 |
| after | columns100.csv | 2 | 114.12 | 11.462 | 11.561 |

## 取得から型検証結果の受領までのLinux比較記録（2026-11-21）

### 判定

- SPEC §12.1の主評価は対象Windowsセッションで実施する。今回のクラウドLinuxの値は比較値。P2は継続中。
- 混合負荷は100ファイル・100,000,000バイト・500,000データ行・各100列・最長32,767文字を同時に適用。60秒判定の4試行最大は、取得＋デコード込み型検証で **41.105秒**、確認準備の再デコード・構造検査も含めた全体で **58.710秒**。いずれもLinux比較条件で60秒以内。SPEC §12.1の「取得＋デコード＋検証」を厳密に適用する場合は全体の58.710秒が判定値となり、余裕は1.290秒（約2%）で、対象Windowsセッションでの主評価では超過する可能性がある。
- ピークRSSは混合負荷で最大 **121.89 MiB**、取得から型検証までの全計測ケースの最大は単一ファイル100 MBケースで **207.50 MiB**。Linux比較条件で2 GiB以内。
- 検証中のキャンセル要求からワーカー停止までの最大は **0.000710秒**。暫定目標2秒をこの停止位置で達成。画面応答250msは未測定で、GUI接続後に評価する。
- ファイル数・バイト数・行数・列数・フィールド長は上限ちょうどで検証証跡を受領し、1超過で拒否。型エラー1,000・1,001・1,005件は全て型検証失敗。詳細は各1,000件で、総件数は各入力と一致した。
- §12.2のA/Bは同じ操作で取得し、別名・列順・日付形式、採用文字コード、6行の型付き値、空欄件数、出典、診断0件を固定期待値と照合した。独立期待値の集計照合はP3。自動テスト1件（複数の観点を同一テスト内で検証）は `tests/test_spec_acceptance.py`。

### 環境と計測条件

- 測定対象の `src` は `aa8e15130d3dfb3d853728c18e83e43ac738ff91`。計測スクリプトと合成入力生成器は本ブランチの `18abdcc` で導入し、追加計測には独立レビュー対応で更新した版を使用した。
- 初回計測環境は Debian GNU/Linux 13 (trixie) / `Linux-6.18.57-x86_64-with-glibc2.41`、AMD EPYC 7763 64-Core Processor、x86_64、利用可能な論理CPU 3（CPU割当上限2コア相当）。可視RAM 10207480 kB、開始時MemAvailable 9585964 kB、cgroupメモリ上限 8,589,934,592バイト（8 GiB）。一時領域はoverlay、開始時空き 64,093,450,240バイト。
- Python 3.12.14。計測経路の実行時依存は標準ライブラリのみ。同環境の検証用依存はopenpyxl 3.1.5、et-xmlfile 2.0.0、pytest 8.4.2。
- 23ケースを順次実行し、各ケースでコールド相当1回＋ウォーム3回。毎回新規Pythonプロセスと新規Controllerを使用した。合成CSVをケースごとに一時領域に逐次生成し、SHA-256の計算後にfsyncし、Linuxの `POSIX_FADV_DONTNEED` でファイルのページキャッシュ破棄を要求した。カーネル・下位ストレージのキャッシュ残留は未確認。ウォームは同一ファイルへの連続試行でキャッシュ破棄を再要求しない。ファイル数・バイト数超過では本文を読まない。
- `perf_counter` で測定。取得は要求開始から `SnapshotAcquirer` のワーカー処理と所有スレッドでの受領まで。確認は条件の作成・設定、再デコード・構造検査・列照合、所有スレッドでの受領・確認操作。検証は型検証要求の開始から `StreamingValidator` の再デコード・構造検査・型変換と所有スレッドでの停止通知・受領まで。取得＋検証秒はこの2区間の合計。全体秒には確認区間と実行器の開始・終了も含む。60秒判定では完走したmixedについて両方を併記する。中断試行の値は停止・受領までの部分時間。入力生成・ハッシュ・プロセス起動・モジュール読み込みの時間は区間外。
- 101ファイルはControllerがワーカー発行前に拒否する。表の取得秒は要求拒否まで、診断コードは区間外に確認した取得器単体の防御による。列・フィールド・行の超過は確認準備中に停止する。型エラーは型検証で全件計数する。
- キャンセル測定ではワーカーが最初の型付き行を供給したことをイベントで知らせ、所有スレッドが中断を要求した。停止秒は要求直前からワーカーが `ReadCancelled` を捕捉するまで。検証区間にはその前の構造検査と、その後の所有スレッドの受領を含む。
- メモリはLinux `/proc/self/status` の `VmHWM`（ピークRSS）のMiB換算。プロセス起動・インポート・固定スナップショット・ワーカースレッドを含む。計測対象プロセスには子プロセスがなく、親の生成・ハッシュ処理は計測外。各試行は空のControllerから開始した。旧入力併存・GUI・集計・Excel処理は今回の範囲外。
- `validated` は所有スレッドによる型検証証跡の受領、`rejected` は上限または型エラーによる拒否、`cancelled` は中断受領を示す。状態欄は操作終了時のController状態。

### 再実行

リポジトリルートから実行する。全ケースが既定で、`--case` を繰り返して対象を指定できる。一時CSVは各ケース終了時に削除される。JSON Linesには、各入力ファイルのハッシュ・実サイズ・生成レコード数・列数と、全試行を出力する。

~~~sh
PYTHONPATH=src python3.12 -m tools.measure_p2 > /tmp/p2-measurements.jsonl
~~~

### 入力

バイト数はヘッダー・BOM・レコード終端を含む実ファイルサイズ。行数はヘッダーを除くデータレコード数、列数は1ファイル当たり。単一ファイルのSHA-256はCSV本文、複数ファイルは名前・ファイルSHA-256・バイト数・行数・列数を順序付きJSON（キー順ソート、空白なし、ASCII）にしたマニフェストのSHA-256。

混合負荷は各ファイル5,000行。全行に日付とDecimalを置き、残り98列は空欄を許可する。先頭ファイルの一部の行の第3列に最大32,767文字の埋め草を置き、総バイト数を100,000,000に合わせた。エラー件数のケースは1行に1個の不正数値を置いた。

| ケース | ファイル | bytes | 行 | 列 | SHA-256 |
| --- | ---: | ---: | ---: | ---: | --- |
| ab | 2 | 401 | 6 | 8 | `89968290fce92972969217a3e1c35699533b7c75d79aae1bb6611f45d40a865f` |
| files-100 | 100 | 500 | 100 | 1 | `c8b08ebf5f0bbfc72854ec9ffed808b4dbe775dcd48a68f68216256a55f2b2d6` |
| files-101 | 101 | 505 | 101 | 1 | `e7aafff08fce33776eda7cb31d16abeb8ce7f5ff40a063be551b4f4063bf25e4` |
| bytes-100000000 | 1 | 100,000,000 | 100,000 | 1 | `6aa93b9f238fbdfbaf735006cfb2a80d43e105984db39ce46819e744d2d83899` |
| bytes-100000001 | 1 | 100,000,001 | 100,000 | 1 | `c4e23b7494c8e1b9998ba19cd476d207c041ff799cb9487b7e0a36d34d86f57d` |
| records-500000 | 1 | 1,000,003 | 500,000 | 1 | `088946dade11ac3059f7018de7f57b64d698b7a17f721be7f80f05fffdc9a255` |
| records-500001 | 1 | 1,000,005 | 500,001 | 1 | `d8f9a60bdbb6b28b720b7e67184e5c2a40f33586aa6d2b41166dcf0de066b340` |
| columns-100 | 1 | 590 | 1 | 100 | `7ffdcf39bdba108f14c801c949206934523c62ea4886cfff70ce5ec1169c2e7e` |
| columns-101 | 1 | 597 | 1 | 101 | `4358ae505cc103a12eb98fa40f3b1c9a32281757dd66252664334d098bb2fe5b` |
| field-32767 | 1 | 32,771 | 1 | 1 | `9ebadb487d5e20ad4b403957dfaad07a86770b9efc73bda8090bce833c82532f` |
| field-32768 | 1 | 32,772 | 1 | 1 | `3f0e391246732fe1a831861ca858cf25e0dd696d8c16d320ee58848062c3ce56` |
| errors-1000 | 1 | 4,003 | 1,000 | 1 | `d2c6dce01591e2bbf9588409509f38014e867847dac6fde05b533f2c0fd7d279` |
| errors-1001 | 1 | 4,007 | 1,001 | 1 | `2eded57945bd644842580722a3126b41c349c2d32426ffb125d07b31f042accd` |
| mixed | 100 | 100,000,000 | 500,000 | 100 | `5cb73deb909b337d2fbe5bbacb5021330350ff36336cd2da7a8c56f6a5fa4f96` |
| mixed-cancel | 100 | 100,000,000 | 500,000 | 100 | `5cb73deb909b337d2fbe5bbacb5021330350ff36336cd2da7a8c56f6a5fa4f96` |
| utf8-bom | 1 | 8 | 1 | 1 | `ab708cba9a699fa2e5e74becc0ebb700bc6110ac8583ca2df3f25fd63395eca1` |
| cp932 | 1 | 8 | 1 | 1 | `a8cc12d8f06c7a4a7f751b435bd8ae0761a94125bd64070b9c75e2bf93ce591c` |
| japanese | 1 | 19 | 1 | 1 | `4903aeb8e40ca1e90a4cb3f93ad15101bb8696fedb550d3e04da1cdfed7c380c` |
| quoted-long | 1 | 32,775 | 1 | 1 | `0e18be17483431d324877a942044822fef6340c29e8b75052356b37d6077d4ed` |
| quoted-newline | 1 | 30 | 1 | 1 | `2411faf4c8ce13d7ff63483f54f51d37a1c0f915d3fba920da62e6bf21a41510` |
| decimal | 1 | 27 | 1 | 1 | `4b8eee3aa920dc497c13881b18d6ec3c261a73d087b1eb06972e2b74f7b2c9c3` |
| date | 1 | 14 | 1 | 1 | `d1a93be35672d6badf4e30676be324bd6509ddedfca416cc657ba15c1428e9be` |
| errors-1005 | 1 | 4,023 | 1,005 | 1 | `0a1d8caa581be6b5a3294794f29afe38f6b634a34951776a5b633b7dde32b6ad` |

- `A.csv` は 229バイト、3行、8列。SHA-256 `72cc4664b759cc524511c5e384fce3d826f26d2b35abc0597c3875eb07f19bff`。
- `B.csv` は 172バイト、3行、8列。SHA-256 `fd0cee9c51abd025041175c38fc3b3c0d7bec125cb0cf308a2887251c79afe2f`。

### 全試行と項目別最大値

単位は秒とMiB。— は到達しなかった区間または対象外の計測項目。最大行は各列を独立に集計した値。診断・終了・状態は各ケースで全試行一致。

| ケース | 試行 | 取得 秒 | 確認 秒 | 検証 秒 | 取得＋検証 秒 | 全体 秒 | RSS MiB | 停止 秒 | 診断総数 / 詳細 | 診断コード | 終了 / 状態 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- | --- |
| ab | cold | 0.001592 | 0.001893 | 0.000718 | 0.002309 | 0.004315 | 16.85 | — | 0 / 0 | — | validated / UNVALIDATED |
| ab | warm1 | 0.005670 | 0.001667 | 0.000664 | 0.006334 | 0.008476 | 16.86 | — | 0 / 0 | — | validated / UNVALIDATED |
| ab | warm2 | 0.000793 | 0.001774 | 0.000716 | 0.001509 | 0.003424 | 16.86 | — | 0 / 0 | — | validated / UNVALIDATED |
| ab | warm3 | 0.001042 | 0.001575 | 0.000684 | 0.001725 | 0.003455 | 16.85 | — | 0 / 0 | — | validated / UNVALIDATED |
| ab | 最大 | 0.005670 | 0.001893 | 0.000718 | 0.006334 | 0.008476 | 16.86 | — | 0 / 0 | — | validated / UNVALIDATED |
| files-100 | cold | 0.027490 | 0.007661 | 0.007009 | 0.034500 | 0.042519 | 18.05 | — | 0 / 0 | — | validated / UNVALIDATED |
| files-100 | warm1 | 0.008170 | 0.009623 | 0.014689 | 0.022859 | 0.032940 | 18.05 | — | 0 / 0 | — | validated / UNVALIDATED |
| files-100 | warm2 | 0.008262 | 0.009739 | 0.008839 | 0.017101 | 0.026987 | 18.05 | — | 0 / 0 | — | validated / UNVALIDATED |
| files-100 | warm3 | 0.006423 | 0.009916 | 0.010638 | 0.017061 | 0.027112 | 18.05 | — | 0 / 0 | — | validated / UNVALIDATED |
| files-100 | 最大 | 0.027490 | 0.009916 | 0.014689 | 0.034500 | 0.042519 | 18.05 | — | 0 / 0 | — | validated / UNVALIDATED |
| files-101 | cold | 0.000005 | — | — | — | 0.000050 | 16.57 | — | 1 / 1 | file_limit | rejected / EMPTY |
| files-101 | warm1 | 0.000006 | — | — | — | 0.000050 | 16.57 | — | 1 / 1 | file_limit | rejected / EMPTY |
| files-101 | warm2 | 0.000004 | — | — | — | 0.000043 | 16.57 | — | 1 / 1 | file_limit | rejected / EMPTY |
| files-101 | warm3 | 0.000005 | — | — | — | 0.000045 | 16.57 | — | 1 / 1 | file_limit | rejected / EMPTY |
| files-101 | 最大 | 0.000006 | — | — | — | 0.000050 | 16.57 | — | 1 / 1 | file_limit | rejected / EMPTY |
| bytes-100000000 | cold | 0.084831 | 17.386777 | 18.003961 | 18.088792 | 35.476194 | 207.38 | — | 0 / 0 | — | validated / UNVALIDATED |
| bytes-100000000 | warm1 | 0.297062 | 17.909028 | 18.027087 | 18.324149 | 36.233357 | 207.38 | — | 0 / 0 | — | validated / UNVALIDATED |
| bytes-100000000 | warm2 | 0.277847 | 16.630477 | 17.373096 | 17.650943 | 34.281623 | 207.50 | — | 0 / 0 | — | validated / UNVALIDATED |
| bytes-100000000 | warm3 | 0.316609 | 18.382362 | 18.847337 | 19.163945 | 37.546486 | 207.38 | — | 0 / 0 | — | validated / UNVALIDATED |
| bytes-100000000 | 最大 | 0.316609 | 18.382362 | 18.847337 | 19.163945 | 37.546486 | 207.50 | — | 0 / 0 | — | validated / UNVALIDATED |
| bytes-100000001 | cold | 0.000507 | — | — | — | 0.000632 | 16.55 | — | 1 / 1 | byte_limit | rejected / EMPTY |
| bytes-100000001 | warm1 | 0.000657 | — | — | — | 0.000788 | 16.55 | — | 1 / 1 | byte_limit | rejected / EMPTY |
| bytes-100000001 | warm2 | 0.000592 | — | — | — | 0.000874 | 16.55 | — | 1 / 1 | byte_limit | rejected / EMPTY |
| bytes-100000001 | warm3 | 0.000617 | — | — | — | 0.000754 | 16.55 | — | 1 / 1 | byte_limit | rejected / EMPTY |
| bytes-100000001 | 最大 | 0.000657 | — | — | — | 0.000874 | 16.55 | — | 1 / 1 | byte_limit | rejected / EMPTY |
| records-500000 | cold | 0.004164 | 1.259439 | 2.969350 | 2.973514 | 4.233209 | 18.25 | — | 0 / 0 | — | validated / UNVALIDATED |
| records-500000 | warm1 | 0.001543 | 1.166144 | 2.865509 | 2.867052 | 4.033396 | 18.25 | — | 0 / 0 | — | validated / UNVALIDATED |
| records-500000 | warm2 | 0.001663 | 1.229884 | 2.843648 | 2.845310 | 4.075418 | 18.25 | — | 0 / 0 | — | validated / UNVALIDATED |
| records-500000 | warm3 | 0.003735 | 1.190713 | 2.868526 | 2.872261 | 4.063259 | 18.25 | — | 0 / 0 | — | validated / UNVALIDATED |
| records-500000 | 最大 | 0.004164 | 1.259439 | 2.969350 | 2.973514 | 4.233209 | 18.25 | — | 0 / 0 | — | validated / UNVALIDATED |
| records-500001 | cold | 0.004297 | 1.151312 | — | — | 1.155719 | 18.25 | — | 1 / 1 | record_limit | rejected / UNVALIDATED |
| records-500001 | warm1 | 0.001991 | 1.160908 | — | — | 1.163081 | 18.25 | — | 1 / 1 | record_limit | rejected / UNVALIDATED |
| records-500001 | warm2 | 0.001718 | 1.169206 | — | — | 1.171168 | 18.25 | — | 1 / 1 | record_limit | rejected / UNVALIDATED |
| records-500001 | warm3 | 0.001463 | 1.299044 | — | — | 1.300710 | 18.25 | — | 1 / 1 | record_limit | rejected / UNVALIDATED |
| records-500001 | 最大 | 0.004297 | 1.299044 | — | — | 1.300710 | 18.25 | — | 1 / 1 | record_limit | rejected / UNVALIDATED |
| columns-100 | cold | 0.001082 | 0.001017 | 0.000512 | 0.001594 | 0.002721 | 16.75 | — | 0 / 0 | — | validated / UNVALIDATED |
| columns-100 | warm1 | 0.000698 | 0.001073 | 0.000518 | 0.001216 | 0.002440 | 16.75 | — | 0 / 0 | — | validated / UNVALIDATED |
| columns-100 | warm2 | 0.000667 | 0.001074 | 0.000551 | 0.001218 | 0.002402 | 16.74 | — | 0 / 0 | — | validated / UNVALIDATED |
| columns-100 | warm3 | 0.000941 | 0.001155 | 0.000566 | 0.001507 | 0.002798 | 16.74 | — | 0 / 0 | — | validated / UNVALIDATED |
| columns-100 | 最大 | 0.001082 | 0.001155 | 0.000566 | 0.001594 | 0.002798 | 16.75 | — | 0 / 0 | — | validated / UNVALIDATED |
| columns-101 | cold | 0.001066 | 0.000622 | — | — | 0.001839 | 16.64 | — | 1 / 1 | column_limit | rejected / UNVALIDATED |
| columns-101 | warm1 | 0.000860 | 0.000811 | — | — | 0.001787 | 16.64 | — | 1 / 1 | column_limit | rejected / UNVALIDATED |
| columns-101 | warm2 | 0.001502 | 0.000987 | — | — | 0.002600 | 16.64 | — | 1 / 1 | column_limit | rejected / UNVALIDATED |
| columns-101 | warm3 | 0.000894 | 0.000726 | — | — | 0.001729 | 16.63 | — | 1 / 1 | column_limit | rejected / UNVALIDATED |
| columns-101 | 最大 | 0.001502 | 0.000987 | — | — | 0.002600 | 16.64 | — | 1 / 1 | column_limit | rejected / UNVALIDATED |
| field-32767 | cold | 0.001262 | 0.007565 | 0.006026 | 0.007289 | 0.014990 | 16.96 | — | 0 / 0 | — | validated / UNVALIDATED |
| field-32767 | warm1 | 0.000743 | 0.005701 | 0.005443 | 0.006186 | 0.012016 | 16.96 | — | 0 / 0 | — | validated / UNVALIDATED |
| field-32767 | warm2 | 0.000717 | 0.005482 | 0.005375 | 0.006091 | 0.011699 | 16.96 | — | 0 / 0 | — | validated / UNVALIDATED |
| field-32767 | warm3 | 0.000893 | 0.005953 | 0.005725 | 0.006618 | 0.012692 | 16.96 | — | 0 / 0 | — | validated / UNVALIDATED |
| field-32767 | 最大 | 0.001262 | 0.007565 | 0.006026 | 0.007289 | 0.014990 | 16.96 | — | 0 / 0 | — | validated / UNVALIDATED |
| field-32768 | cold | 0.000982 | 0.004948 | — | — | 0.006043 | 16.70 | — | 1 / 1 | field_limit | rejected / UNVALIDATED |
| field-32768 | warm1 | 0.000784 | 0.005306 | — | — | 0.006201 | 16.69 | — | 1 / 1 | field_limit | rejected / UNVALIDATED |
| field-32768 | warm2 | 0.000736 | 0.005089 | — | — | 0.005935 | 16.69 | — | 1 / 1 | field_limit | rejected / UNVALIDATED |
| field-32768 | warm3 | 0.000641 | 0.005427 | — | — | 0.006319 | 16.69 | — | 1 / 1 | field_limit | rejected / UNVALIDATED |
| field-32768 | 最大 | 0.000982 | 0.005427 | — | — | 0.006319 | 16.70 | — | 1 / 1 | field_limit | rejected / UNVALIDATED |
| errors-1000 | cold | 0.001253 | 0.004042 | 0.011579 | 0.012832 | 0.017263 | 17.14 | — | 1000 / 1000 | invalid_cell | rejected / UNVALIDATED |
| errors-1000 | warm1 | 0.000882 | 0.003302 | 0.008318 | 0.009199 | 0.012628 | 17.14 | — | 1000 / 1000 | invalid_cell | rejected / UNVALIDATED |
| errors-1000 | warm2 | 0.000783 | 0.003079 | 0.008074 | 0.008858 | 0.012066 | 17.14 | — | 1000 / 1000 | invalid_cell | rejected / UNVALIDATED |
| errors-1000 | warm3 | 0.000799 | 0.003201 | 0.008090 | 0.008889 | 0.012214 | 17.14 | — | 1000 / 1000 | invalid_cell | rejected / UNVALIDATED |
| errors-1000 | 最大 | 0.001253 | 0.004042 | 0.011579 | 0.012832 | 0.017263 | 17.14 | — | 1000 / 1000 | invalid_cell | rejected / UNVALIDATED |
| errors-1001 | cold | 0.001205 | 0.003387 | 0.007939 | 0.009144 | 0.012677 | 17.14 | — | 1001 / 1000 | invalid_cell | rejected / UNVALIDATED |
| errors-1001 | warm1 | 0.000883 | 0.003252 | 0.008554 | 0.009437 | 0.012855 | 17.14 | — | 1001 / 1000 | invalid_cell | rejected / UNVALIDATED |
| errors-1001 | warm2 | 0.000802 | 0.003990 | 0.012077 | 0.012879 | 0.017030 | 17.14 | — | 1001 / 1000 | invalid_cell | rejected / UNVALIDATED |
| errors-1001 | warm3 | 0.000844 | 0.003184 | 0.008112 | 0.008955 | 0.012272 | 17.15 | — | 1001 / 1000 | invalid_cell | rejected / UNVALIDATED |
| errors-1001 | 最大 | 0.001205 | 0.003990 | 0.012077 | 0.012879 | 0.017030 | 17.15 | — | 1001 / 1000 | invalid_cell | rejected / UNVALIDATED |
| mixed | cold | 0.312503 | 17.197674 | 35.522920 | 35.835423 | 53.033338 | 121.84 | — | 0 / 0 | — | validated / UNVALIDATED |
| mixed | warm1 | 0.084545 | 17.605159 | 41.020133 | 41.104677 | 58.710023 | 121.85 | — | 0 / 0 | — | validated / UNVALIDATED |
| mixed | warm2 | 0.162551 | 18.245150 | 36.590040 | 36.752591 | 54.997938 | 121.89 | — | 0 / 0 | — | validated / UNVALIDATED |
| mixed | warm3 | 0.075553 | 17.596595 | 35.737080 | 35.812634 | 53.409431 | 121.85 | — | 0 / 0 | — | validated / UNVALIDATED |
| mixed | 最大 | 0.312503 | 18.245150 | 41.020133 | 41.104677 | 58.710023 | 121.89 | — | 0 / 0 | — | validated / UNVALIDATED |
| mixed-cancel | cold | 0.523950 | 18.063106 | 17.248807 | 17.772756 | 35.836036 | 121.55 | 0.000514 | 0 / 0 | — | cancelled / UNVALIDATED |
| mixed-cancel | warm1 | 0.071332 | 17.726205 | 17.411377 | 17.482709 | 35.209700 | 121.55 | 0.000710 | 0 / 0 | — | cancelled / UNVALIDATED |
| mixed-cancel | warm2 | 0.148398 | 17.350086 | 17.617322 | 17.765720 | 35.115977 | 121.55 | 0.000528 | 0 / 0 | — | cancelled / UNVALIDATED |
| mixed-cancel | warm3 | 0.081969 | 17.608449 | 16.753878 | 16.835848 | 34.444477 | 121.54 | 0.000402 | 0 / 0 | — | cancelled / UNVALIDATED |
| mixed-cancel | 最大 | 0.523950 | 18.063106 | 17.617322 | 17.772756 | 35.836036 | 121.55 | 0.000710 | 0 / 0 | — | cancelled / UNVALIDATED |
| utf8-bom | cold | 0.001208 | 0.000600 | 0.000362 | 0.001570 | 0.002291 | 16.67 | — | 0 / 0 | — | validated / UNVALIDATED |
| utf8-bom | warm1 | 0.000746 | 0.000516 | 0.000520 | 0.001267 | 0.001892 | 16.68 | — | 0 / 0 | — | validated / UNVALIDATED |
| utf8-bom | warm2 | 0.000694 | 0.000491 | 0.000439 | 0.001133 | 0.001736 | 16.68 | — | 0 / 0 | — | validated / UNVALIDATED |
| utf8-bom | warm3 | 0.000668 | 0.000538 | 0.000290 | 0.000958 | 0.001651 | 16.67 | — | 0 / 0 | — | validated / UNVALIDATED |
| utf8-bom | 最大 | 0.001208 | 0.000600 | 0.000520 | 0.001570 | 0.002291 | 16.68 | — | 0 / 0 | — | validated / UNVALIDATED |
| cp932 | cold | 0.000991 | 0.001858 | 0.000299 | 0.001289 | 0.003256 | 16.81 | — | 0 / 0 | — | validated / UNVALIDATED |
| cp932 | warm1 | 0.000722 | 0.001521 | 0.000297 | 0.001020 | 0.002648 | 16.81 | — | 0 / 0 | — | validated / UNVALIDATED |
| cp932 | warm2 | 0.000600 | 0.001298 | 0.000629 | 0.001229 | 0.002652 | 16.80 | — | 0 / 0 | — | validated / UNVALIDATED |
| cp932 | warm3 | 0.000945 | 0.001170 | 0.000424 | 0.001369 | 0.002650 | 16.80 | — | 0 / 0 | — | validated / UNVALIDATED |
| cp932 | 最大 | 0.000991 | 0.001858 | 0.000629 | 0.001369 | 0.003256 | 16.81 | — | 0 / 0 | — | validated / UNVALIDATED |
| japanese | cold | 0.001481 | 0.000632 | 0.000394 | 0.001875 | 0.002635 | 16.68 | — | 0 / 0 | — | validated / UNVALIDATED |
| japanese | warm1 | 0.000653 | 0.000475 | 0.000419 | 0.001072 | 0.001657 | 16.68 | — | 0 / 0 | — | validated / UNVALIDATED |
| japanese | warm2 | 0.000814 | 0.000538 | 0.000314 | 0.001127 | 0.001775 | 16.68 | — | 0 / 0 | — | validated / UNVALIDATED |
| japanese | warm3 | 0.001028 | 0.000440 | 0.000404 | 0.001432 | 0.001976 | 16.67 | — | 0 / 0 | — | validated / UNVALIDATED |
| japanese | 最大 | 0.001481 | 0.000632 | 0.000419 | 0.001875 | 0.002635 | 16.68 | — | 0 / 0 | — | validated / UNVALIDATED |
| quoted-long | cold | 0.001316 | 0.004149 | 0.004391 | 0.005708 | 0.010011 | 16.97 | — | 0 / 0 | — | validated / UNVALIDATED |
| quoted-long | warm1 | 0.000784 | 0.004573 | 0.005037 | 0.005820 | 0.010551 | 16.96 | — | 0 / 0 | — | validated / UNVALIDATED |
| quoted-long | warm2 | 0.000884 | 0.004841 | 0.004708 | 0.005592 | 0.010748 | 16.96 | — | 0 / 0 | — | validated / UNVALIDATED |
| quoted-long | warm3 | 0.000802 | 0.004229 | 0.004499 | 0.005301 | 0.009660 | 16.96 | — | 0 / 0 | — | validated / UNVALIDATED |
| quoted-long | 最大 | 0.001316 | 0.004841 | 0.005037 | 0.005820 | 0.010748 | 16.97 | — | 0 / 0 | — | validated / UNVALIDATED |
| quoted-newline | cold | 0.001435 | 0.000558 | 0.000376 | 0.001812 | 0.002611 | 16.68 | — | 0 / 0 | — | validated / UNVALIDATED |
| quoted-newline | warm1 | 0.000770 | 0.000507 | 0.000366 | 0.001135 | 0.001771 | 16.68 | — | 0 / 0 | — | validated / UNVALIDATED |
| quoted-newline | warm2 | 0.000802 | 0.000492 | 0.000381 | 0.001183 | 0.001802 | 16.68 | — | 0 / 0 | — | validated / UNVALIDATED |
| quoted-newline | warm3 | 0.000850 | 0.000569 | 0.000340 | 0.001189 | 0.001893 | 16.68 | — | 0 / 0 | — | validated / UNVALIDATED |
| quoted-newline | 最大 | 0.001435 | 0.000569 | 0.000381 | 0.001812 | 0.002611 | 16.68 | — | 0 / 0 | — | validated / UNVALIDATED |
| decimal | cold | 0.001655 | 0.000453 | 0.000420 | 0.002075 | 0.002658 | 16.70 | — | 0 / 0 | — | validated / UNVALIDATED |
| decimal | warm1 | 0.000813 | 0.000437 | 0.000394 | 0.001208 | 0.001752 | 16.70 | — | 0 / 0 | — | validated / UNVALIDATED |
| decimal | warm2 | 0.000861 | 0.000476 | 0.000330 | 0.001191 | 0.001772 | 16.70 | — | 0 / 0 | — | validated / UNVALIDATED |
| decimal | warm3 | 0.000765 | 0.000568 | 0.000312 | 0.001077 | 0.001746 | 16.70 | — | 0 / 0 | — | validated / UNVALIDATED |
| decimal | 最大 | 0.001655 | 0.000568 | 0.000420 | 0.002075 | 0.002658 | 16.70 | — | 0 / 0 | — | validated / UNVALIDATED |
| date | cold | 0.001175 | 0.000427 | 0.000353 | 0.001527 | 0.002054 | 16.66 | — | 0 / 0 | — | validated / UNVALIDATED |
| date | warm1 | 0.000767 | 0.000427 | 0.000343 | 0.001110 | 0.001696 | 16.67 | — | 0 / 0 | — | validated / UNVALIDATED |
| date | warm2 | 0.000923 | 0.000535 | 0.000460 | 0.001384 | 0.002030 | 16.67 | — | 0 / 0 | — | validated / UNVALIDATED |
| date | warm3 | 0.001090 | 0.000516 | 0.000317 | 0.001407 | 0.002032 | 16.68 | — | 0 / 0 | — | validated / UNVALIDATED |
| date | 最大 | 0.001175 | 0.000535 | 0.000460 | 0.001527 | 0.002054 | 16.68 | — | 0 / 0 | — | validated / UNVALIDATED |
| errors-1005 | cold | 0.001168 | 0.003586 | 0.009421 | 0.010588 | 0.014288 | 17.16 | — | 1005 / 1000 | invalid_cell | rejected / UNVALIDATED |
| errors-1005 | warm1 | 0.000848 | 0.004330 | 0.009950 | 0.010798 | 0.015260 | 17.15 | — | 1005 / 1000 | invalid_cell | rejected / UNVALIDATED |
| errors-1005 | warm2 | 0.000682 | 0.003333 | 0.008313 | 0.008995 | 0.012454 | 17.15 | — | 1005 / 1000 | invalid_cell | rejected / UNVALIDATED |
| errors-1005 | warm3 | 0.000784 | 0.003226 | 0.008412 | 0.009196 | 0.012545 | 17.15 | — | 1005 / 1000 | invalid_cell | rejected / UNVALIDATED |
| errors-1005 | 最大 | 0.001168 | 0.004330 | 0.009950 | 0.010798 | 0.015260 | 17.16 | — | 1005 / 1000 | invalid_cell | rejected / UNVALIDATED |


### 独立レビュー対応の追加計測

- 測定対象の `src` は初回と同じ `aa8e151`。追加計測に使用したスクリプトのSHA-256は `measure_p2.py` が `de7581111be07612ed606584081c7a7c94d4f62d1e03a608bdc63c1c7927a460`、`p2_fixtures.py` が `28cf92b5c1908a05015858f1802f567fda0f727a4135789871451bb08c91891f`。
- Debian 13 / `Linux-6.18.57-x86_64-with-glibc2.41`、AMD EPYC 9V74、利用可能な論理CPU 3（割当上限2コア相当）、cgroupメモリ上限8 GiB、Python 3.12.14。各ケースをコールド相当1回＋ウォーム3回、新規プロセスで逐次実行。時間とピークRSSの計測方法は前節と同じ。
- バイト超過は99ファイル×1,000,000バイトと最後の1,000,001バイトの合計。取得時の事前検査でバッチ全体を拒否し、採用入力は0件。レコード超過は99ファイル×5,000行と最後の5,001行の合計。取得済みスナップショットを保持した状態で確認準備全体を停止し、確認プレビュー・列対応の確定・型検証証跡のいずれも生成されないことを確認した。
- UTF-8の「架」（1文字3バイト）を1フィールドに反復した。32,767文字（フィールド部分98,301バイト）は型検証証跡を受領し、32,768文字（同98,304バイト）は確認準備で拒否した。
- 確認準備のキャンセルには混合負荷を使用。計測スクリプトでデコーダーをラップし、最初のチャンクの再デコード直後にワーカーを同期させた。所有スレッドがキャンセルを要求してワーカーを再開し、要求直前からワーカーが `ReadCancelled` を捕捉するまでを計測した。4試行ともプレビューや型検証証跡を残さずに停止した。停止時間はこの同期位置での応答を示す。デコード呼び出しの実行中やGUI操作からの応答は測定範囲外。

~~~sh
PYTHONPATH=src python3.12 -m tools.measure_p2 \
  --case total-bytes-100000001 --case total-records-500001 \
  --case utf8-field-32767 --case utf8-field-32768 \
  --case mixed-confirm-cancel > /tmp/p2-review-measurements.jsonl
~~~

| ケース | ファイル | bytes | データ行 | 列 | SHA-256 |
| --- | ---: | ---: | ---: | ---: | --- |
| total-bytes-100000001 | 100 | 100,000,001 | 100,000 | 1 | `089d2f516c472a88af0a4a89d892638ab63a95701d6fb16d13d3ea8646599008` |
| total-records-500001 | 100 | 1,000,302 | 500,001 | 1 | `d4a065b1906040c8a55620fd3b73ec460ebd5df22ca5c85425051e46e9b28455` |
| utf8-field-32767 | 1 | 98,305 | 1 | 1 | `b34d34565eaf87ea702098cf05a88e22905392172b7ee50f6bb95006089baeb3` |
| utf8-field-32768 | 1 | 98,308 | 1 | 1 | `f2c73535e191ef7d5bfadc16e84060601a745db61923cb74b8ce8c3ecf0a3df7` |
| mixed-confirm-cancel | 100 | 100,000,000 | 500,000 | 100 | `5cb73deb909b337d2fbe5bbacb5021330350ff36336cd2da7a8c56f6a5fa4f96` |

| ケース | 試行 | 取得 秒 | 確認 秒 | 検証 秒 | 全体 秒 | RSS MiB | 停止 秒 | 診断コード | 終了 / 状態 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |
| total-bytes-100000001 | cold | 0.001911 | — | — | 0.002030 | 23.02 | — | byte_limit | rejected / EMPTY |
| total-bytes-100000001 | warm1 | 0.001626 | — | — | 0.001710 | 23.03 | — | byte_limit | rejected / EMPTY |
| total-bytes-100000001 | warm2 | 0.001740 | — | — | 0.001836 | 23.02 | — | byte_limit | rejected / EMPTY |
| total-bytes-100000001 | warm3 | 0.001962 | — | — | 0.002108 | 23.02 | — | byte_limit | rejected / EMPTY |
| total-records-500001 | cold | 0.022315 | 0.929243 | — | 0.951738 | 24.09 | — | record_limit | rejected / UNVALIDATED |
| total-records-500001 | warm1 | 0.004487 | 0.875048 | — | 0.879684 | 24.09 | — | record_limit | rejected / UNVALIDATED |
| total-records-500001 | warm2 | 0.004741 | 0.897268 | — | 0.902293 | 24.09 | — | record_limit | rejected / UNVALIDATED |
| total-records-500001 | warm3 | 0.004543 | 0.836862 | — | 0.841554 | 24.08 | — | record_limit | rejected / UNVALIDATED |
| utf8-field-32767 | cold | 0.001072 | 0.005846 | 0.005449 | 0.012500 | 23.52 | — | — | validated / UNVALIDATED |
| utf8-field-32767 | warm1 | 0.000653 | 0.005389 | 0.005311 | 0.011476 | 23.52 | — | — | validated / UNVALIDATED |
| utf8-field-32767 | warm2 | 0.000773 | 0.005494 | 0.005404 | 0.011762 | 23.52 | — | — | validated / UNVALIDATED |
| utf8-field-32767 | warm3 | 0.000657 | 0.005395 | 0.005820 | 0.011992 | 23.52 | — | — | validated / UNVALIDATED |
| utf8-field-32768 | cold | 0.000988 | 0.004850 | — | 0.005936 | 23.30 | — | field_limit | rejected / UNVALIDATED |
| utf8-field-32768 | warm1 | 0.000988 | 0.004787 | — | 0.005943 | 23.31 | — | field_limit | rejected / UNVALIDATED |
| utf8-field-32768 | warm2 | 0.000790 | 0.004714 | — | 0.005601 | 23.31 | — | field_limit | rejected / UNVALIDATED |
| utf8-field-32768 | warm3 | 0.000579 | 0.005224 | — | 0.005951 | 23.31 | — | field_limit | rejected / UNVALIDATED |
| mixed-confirm-cancel | cold | 0.094198 | 0.057931 | — | 0.152251 | 123.25 | 0.000046 | — | cancelled / UNVALIDATED |
| mixed-confirm-cancel | warm1 | 0.053873 | 0.055351 | — | 0.109337 | 123.25 | 0.000043 | — | cancelled / UNVALIDATED |
| mixed-confirm-cancel | warm2 | 0.051312 | 0.050885 | — | 0.102327 | 123.37 | 0.000047 | — | cancelled / UNVALIDATED |
| mixed-confirm-cancel | warm3 | 0.051048 | 0.052421 | — | 0.103607 | 123.25 | 0.000044 | — | cancelled / UNVALIDATED |
