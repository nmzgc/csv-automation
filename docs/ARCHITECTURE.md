# P1の共通契約と状態管理

`contracts.py`は凍結dataclassとtuple/bytesを使用し、利用者列の値とSourceRefを別フィールドで保持する。
欠損はNone、数値はDecimal、件数は整数。日付はdatetimeではなくdateとする。
文字列の先頭ゼロ・空白を勝手に変換しない。入力書式の15/6桁検証やCSV全件解析はP2の責務。

`Conditions`は共通列、ファイル別の元列位置/名前と共通列の対応、型、空欄、日付形式、
グループ、期間、指標、平均桁数を持つ。未知列・重複指標・合成/分配・不適合型を拒否する。
各入力ファイルの使用列と空欄不許可列の対応確認はbegin_run直前にも行う。
元CSVの実ヘッダーとの照合は `mapping.py`、利用者確認の準備と状態管理は `confirmation.py` と `state.py` が担う。GUIの入力プレビューはP5第1工程、列対応の明示確認の接続は後続工程で扱う。

`Controller`は作成スレッドに所有される。状態参照と更新の所有スレッド違反は例外とする。
GUIは必ずPythonメインスレッドで作り、更新する。P5第1工程では取得とプレビューをワーカーへ渡し、
Queueで受けた段階・完了通知をメインスレッドのafterハンドラで処理する。
ワーカーから Controller や Tk を直接操作しない。

| 契約 | 実装上の扱い |
| --- | --- |
| 6状態 | 入力なし・取得中・未検証・検証/集計中・結果有効・保存中 |
| 入力/条件世代 | 取得開始・選択解除・文字コード変更で入力世代増分。条件再設定/列対応解除で条件世代増分。古い結果を無効化 |
| 操作の識別 | 処理開始ごとのOperationオブジェクトをidentityで照合。同世代での再試行にも別トークン |
| 完了通知 | アクティブな操作・種別・世代と一致するものだけ適用。重複・他Controller・古い通知はFalseで無視 |
| 取得の一括採用 | 要求した全ID/パスと成功スナップショットが一致したときだけ更新。失敗/中断なら今回分を全不採用 |
| 出力適合性 | 成功boolは廃止。条件と結果の構造整合、同世代、診断0、独立したRunVerifierによる証跡確認が必要 |
| キャンセル | 要求後も操作を占有し、安全な区切りでの完了通知を待つ。成功通知でもキャンセルを優先 |
| 保存 | 同世代有効結果からだけ開始。失敗/確定前中断は同結果を保持。begin_commit後は中断禁止 |
| 終了 | 新規操作を拒否し、処理の安全な完了を待つ。確定区間なら中断せず完了を待つ |

OperationはファイルやJSONから読み込む値ではなく、プロセス内の内部操作の識別子。
RunOutcomeは候補結果と診断だけを持つ。Controllerに接続するRunVerifierは、現在の入力スナップショット・
条件・結果の同一性に結び付いた、全件検証・集計整合・全出力セル検証の証跡を照合する。
重い検証はワーカー側で行い、所有スレッドのverifyでは証跡を短時間で確認する契約。
証跡を持たない候補、別の入力/条件/結果の証跡を流用した候補は拒否する実装が必要。
P1には実検証器がなく、既定Controllerは結果有効化を拒否する。成功テストのAcceptingVerifierは
状態遷移用のスタブであり、製品に接続してはいけない。実証跡の発行・照合はP2〜P4で実装・統合する。
AggregateResult.validate_forは列名・順序、グループキー/指標の型、グループ数、全体集計の1行制約、
行数指標の合計整合を検査する。これだけでCSV全件検証や演算正当性を保証したとは扱わない。

開始要求/状態編集の不正引数は例外とし状態を維持する。現在の操作に不正な完了内容が届いた場合は、
失敗診断を保持して操作を解放する。finishのTrueは通知の適用・操作解放であり、処理成功とは限らない。
現在のトークンから異なる世代の結果が届いた場合も失敗確定する。古いトークンや種別違いはFalseで無視する。
ワーカー例外は、ワーカー停止後に所有スレッドでfail_operation(token, diagnostics)へ通知する。
同APIはidentityだけで現在の操作を照合し、古い操作では現在の処理や終了待ちを解放しない。
終了要求では安全な停止通知まで占有を維持する。無通知のハングをタイムアウトで成功扱いにしない。

ADDは追加、RELOADは指定した既存ID・同パスだけ更新、REPLACE_ALLは明示的な全置換。
ADDは未取得IDへの事前設定も含む列対応を保持する。設定再利用時にConditionsを先に設定し、
入力を後から単独/複数回/一括で取得しても条件世代を変更しない。入力世代は各取得開始時に1増える。
保持した列対応は、確認準備時に実ヘッダーと照合し、利用者が明示的に確認する。
旧replace=TrueはRELOADとし、要求していない入力を保持する。失敗/中断ではどのモードも操作前入力を保持。
成功した再読込・文字コード変更では対象の列対応を解除し、全置換では旧入力の列対応を解除する。
remove_inputsは選択した登録と列対応だけを解除し、原本ファイルに触れない。
set_encodingは固定バイト列を保持して再デコードが必要な未検証状態に戻す。同じ指定は何もしない。

入力パスは取得層でresolve済みの絶対パスを渡す。P1では絶対性と字句的な正規化だけを確認し、
シンボリックリンクの実体確認・取得前後の変更確認・原本読込はP2の責務とする。
SPECのファイル数/合計バイト数は状態機械で検査し、行/列/グループやExcelセル適合性は
各層が検証する。結果セルの型・有限性・行幅・グループ数は結果契約でも確認する。
100MBの状態検査は取得後の防御。取得前のサイズ・合計検査と読込中の増大に対する制限付き読込は `reading.py` が担う。

保存メソッドは状態契約だけで、実際の保存や非置換確定操作を行わない。
Excel/JSON保存部品が確定成功を確認してからfinish_save(committed=True)を通知する。


### ワーカー・保存Protocol（2026-11-15）

- Operation.cancelはCancelTokenを満たすEvent照会ハンドル。キャンセル要求はControllerだけが行い、
  ワーカーはis_cancelledを安全な区切りで確認する。旧操作のフラグは新しい操作に共有しない。
- AcquirerはAcquisitionOutcomeを返す。失敗診断がある場合はsnapshotsを空にする。
  所有スレッドでfinish_acquisition(token, outcome.snapshots, outcome.diagnostics)へ渡す。
- ExcelWriter.prepareは保存先・入力・cancelを受け、内容検証/flush/fsync/close済みの自前一時ファイルを
  所有するPreparedSaveを返す。Controller.begin_commit成功後だけcommitを呼び、確定中はキャンセルしない。
- commitは非置換操作の成功をSaveOutcome.committedで返す。確定後の一時名解除失敗は成功と警告で分ける。
  所有スレッドでfinish_saveへ各フィールドを渡す。失敗/中断のdiscardは自前一時ファイルだけを対象にする。
- 確定中に例外が起き実際の確定結果が不明ならfail_operationで「保存確定結果が不明」と通知し、
  保存成功も巻き戻しも主張しない。既存ファイルや確定済み最終名を削除しない。

上記はP1で定義したインターフェースと状態契約。型検証、集計、製品Excel生成・保存をP4までにヘッドレス経路へ接続した。

再読込では対象入力で選択済みの文字コードを保持し、新しいバイト列に対する再確認を必要とする。


### 保存確定のスレッド間受け渡し（N-2）

P4で同期ヘッドレス配送（`save_delivery.save_product_excel`、D-53）を実装済み。
専用ワーカーが一時ブックを準備し、所有スレッドは準備完了のFutureを受けて `begin_commit` を判定する。
同じ呼び出しの専用Futureで許可を返し、ワーカーの停止後に `finish_save` へ結果を渡す。
GUIの非同期保存配送はE4で実装予定。以下はその配送手順。

1. **ワーカー → 所有スレッド：準備完了**。
   begin_saveで発行した操作トークンをワーカーへ渡す。ワーカーはprepareを終え、
   `(prepared, token)`を通知して許可待ちに入る。PreparedSaveと自前一時ファイルの所有は
   そのワーカーに残し、この通知だけではcommitしない。
2. **所有スレッド：確定可否の判定**。
   所有スレッドだけが`begin_commit(token)`を実行する。イベント受け手は、開始時に登録した
   操作トークンのidentity・準備したワーカー・専用返信経路の組を照合する。
   Trueが返った場合だけ、そのトークンに対応するワーカー専用Queueへ一度だけ許可を返す。
   False（古い/別操作/偽造トークン）やTransitionError（キャンセル済み/二重要求）では許可しない。
   同世代で再試行してもトークンの値比較や世代一致だけで許可してはいけない。
3. **許可されたワーカー：確定**。
   ワーカーは専用経路で同じトークンに対する許可を受けた場合だけ、自身のPreparedSaveのcommitを
   一度実行する。共有の「commit可」boolを別ワーカーへ流用しない。Controllerをワーカーから呼ばない。
   `begin_commit`成功時点を中断不可の境界とし、許可配送中も確定区間として扱う。
4. **ワーカー → 所有スレッド：確定結果**。
   commitの結果を`(finished, token, SaveOutcome)`として通知する。実行はワーカーに残し、
   所有スレッドをjoinやQueue待ちでブロックしない。GUIではafterで通知を取り出す。
5. **所有スレッド：保存完了**。
   所有スレッドが対応するトークンで`finish_save`へ結果の各フィールドを渡す。
   古い完了通知は無視し、現在の別操作を終了させない。確定後の後始末警告は保存成功と分けて表示する。

**キャンセルと競合**：prepare中または準備完了からbegin_commit成功までにキャンセル/終了要求が
処理された場合はcommitを許可せず、準備したワーカーへ破棄指示を返す。ワーカーは自前の
一時ファイルだけをdiscardし、安全な停止結果を通知する。所有スレッドはその通知後に
finish_save(committed=False)を実行する。古い準備通知は現在のワーカーへ転送しない。
現在の操作の準備通知が重複して届いても、既に許可済みなら二重の許可やdiscardを送らない。

begin_commitが先に成功した場合、許可配送前・配送後・commit実行中のいずれもrequest_cancelは
Falseで拒否され、操作のCancelTokenはセットされない。終了要求は確定結果の通知まで待つ。
この順序は所有スレッドの直列イベント処理で決める。確定区間へ入った後の配送/ワーカー例外は
安全な停止を確認してfail_operationへ通知し、成否を確認できなければ確定結果不明として扱う。

E4のGUI配送部では、専用返信経路とトークン・ワーカーの対応を照合して無許可commitを防ぐ。


### P2初回の取得・読み込み（D-35）

reading.pyは既存のAcquirer/Decoder Protocolを実装する具体クラスを追加する。既存契約の引数や戻り値は変更しない。

- InputLimitsは既定100ファイル/100MB/50万レコード/100列/32,767文字を持つ不変設定。試験で小さい上限を注入できるが、既定上限を超える設定は拒否する。プレビュー用の制限とは別で、解析結果は全レコードを保持する。
- SnapshotAcquirer(existing, mode, limits)は操作前の入力tupleとモードを保持し、acquire(requests, cancel)でAcquisitionOutcomeを返す。RELOADでは旧文字コード指定も保持する。シンボリックリンク等のパス解決はbegin_acquisitionより前に行い、要求と返却のID/パスを同一にする。
- 本文は読み取り専用で開く。全件の事前サイズ確認、保持分を含む採用後予算、残り許容量+検出用1バイト、fstat/パスstatの識別/サイズ/mtime/ctime照合を行う。ファイルシステムが提供する情報での検知であり、あらゆる同時変更の完全検出は保証しない。
- InputReadErrorはsource_id/path/codeと既知ならrecord/physical_linesを保持。diagnosticsは既存Diagnosticsで、ファイル全体の障害はSourceRefを捏造せずIssue.source=Noneとする。本文値を診断へ埋め込まない。構造解析はfail-fastで、総件数は検出した障害件数であり未検査範囲の全エラー数ではない。
- ReadCancelledは中断専用例外。取得済みの一部を返さない。所有スレッドは自分が発行したOperationのキャンセル要求と停止通知を照合してfinishへ渡す。予期しないワーカー例外は停止後にfail_operationへ通知する。
- StrictDecoder.decodeはstr、decode_detailedはDecodedInput(snapshot, text, adopted_encoding)を返す。AUTOは保持したバイト列を全件UTF-8、失敗時CP932で厳密デコードする。採用方式は判定結果だけであり、利用者確認の証跡ではない。
- CsvReader.readはRawCsv（デコード情報、ヘッダー、RawRecordのtuple）を返す。RawRecordは生文字列tupleとSourceRefを持つ。read_manyは全入力の合計サイズ/レコード上限を検査し、1件でも不正なら部分結果を返さない。原本を開き直さない。

接続時は所有スレッドで操作前入力を取得してSnapshotAcquirerを構築し、begin_acquisitionで発行した
Operationとcancelをワーカーへ渡す。成功/失敗時はQueueでAcquisitionOutcomeを返し、所有スレッドが
finish_acquisition(token, outcome.snapshots, outcome.diagnostics)を呼ぶ。ReadCancelledならワーカー停止を
通知し、元の操作のキャンセル完了として扱う。P5第1工程の `input_delivery.py` がトークンと世代を照合して配送する。

RawCsvとDecodedInputは不変の解析データであり、列対応・型検証・利用者確認・検証証跡ではない。
ControllerをVALIDへ遷移させたり、保存処理を開始したりする権限は持たない。


### P2レビュー後の逐次消費経路

```python
with CsvReader().stream(snapshot, cancel) as records:
    headers = records.headers
    encoding = records.encoding
    for record in records:
        consume_provisional(record)  # 後続層はまだ未実装
    assert records.completed         # EOFのみ。検証証跡ではない
```

streamは全件文字コード判定/NUL検査、増分の構造検査、標準csvによる行供給を順に行う。
固定bytesを再利用し、OSファイルの再読込と全文str/全行tupleの常駐を避ける。
列数不一致・空レコード・件数超過も事前の全レコード走査で拒否する（D-38）。例外/中断/早期終了で成果を破棄し、後続処理へ確定結果として公開しない。
コンテキスト終了でバッファとiteratorを閉じる。採用文字コードは利用者確認ではない。

単独streamに加え、stream_manyが全入力の件数/容量/総レコード上限と供給前の全構造検査を保証する。
後続層は型検証を含む一括不採用と入力・条件・結果に結び付く専用証跡を保証する必要がある。既存Validator Protocolへの接続、列対応、型検証は今回実装しない。

注記（D-42） この記述はCSV逐次読み込み導入時の実装範囲を示す。D-42でValidator Protocolを全行tuple返却から任意の行単位コールバックと検証結果に変更し、確認済みの固定スナップショットを対象に全レコードの型検証を実装した。

read/read_many/RawCsvの全件保持契約は互換用に残す。上記D-35節の「全レコードを保持」はこの経路を指す。
単純なlist(records)で全行を溜め直すとstreamのメモリ上の利点を失う。


### 複数入力の事前検査と残件数（D-38）

```python
with reader.stream_many(snapshots, cancel) as streams:
    for records in streams:
        for record in records:
            consume_provisional(record)
    assert all(records.completed for records in streams)
# 全入力の消費と後続の型検証等の成功後にのみ成果を確定する。
```

stream_manyは全入力の構造検査後にtupleを供給する。各入力のrecord_count（ヘッダーを除く）だけ
残件数を減らし、次の検査へ渡す。事前走査は行を蓄積しない。供給用バッファは最大入力数分で有界。
同じ固定bytesに対する「方式判定→引用状態検査→標準csv全件検査→供給」の再走査が必要になる。

単独streamを手動で連続使用する場合は`remaining_records=remaining`を渡し、
`remaining -= records.record_count`で引き継ぐ。早期終了でも未消費分を予算から戻さない。
複数入力処理は全件構造検査を先に保証するstream_manyを優先する。record_count/completedは専用証跡ではない。
read/read_manyは互換用に全文strと全生行を保持し、streamと同じ低メモリを保証しない。


### Windowsのstat/fstat比較（D-39）

SnapshotAcquirerのfingerprintは(dev, ino, size, mtime_ns, ctime_ns)の5項目。
パスstatと開いたfdのfstatを比較するときは先頭4項目で照合する。Windows Python 3.12では
両APIのctimeがそれぞれ作成時刻/変更時刻となり得るため、横断比較へ含めない。
読込前のfstatの5項目を保存し、読込後のfstatと全項目比較する。パスstat同士は従来どおり
事前/読込後/バッチ完了時の5項目を比較する。種類検査、残容量+1バイトの制限付き読込、
実読込サイズ検査、失敗時の全要求不採用、キャンセル/操作トークン境界は維持する。
これは通常の変更検出であり、外部のあらゆる同時変更の完全検出を保証するものではない。


### 列対応の確認準備と明示確認（D-40）

1. 所有スレッドが`request = controller.begin_confirmation()`を発行する（RUNNING）。
2. ワーカーが`preview = prepare_confirmation(request)`を実行し、不変データを配送する。
3. 所有スレッドが`finish_confirmation(request, preview)`を呼び、停止通知を確定する（UNVALIDATED）。
4. `controller.confirmation_preview`が採用された情報。GUI等の利用者確認フローは未実装。
5. 明示確認時に所有スレッドが`confirm_mapping(preview)`を呼ぶ。成功時だけ`mapping_confirmation`に残る。

prepare_confirmationは全入力の構造検査を終えてからFileReviewを構成し、固定bytesの参照だけを保持する。
ファイルID/スナップショット/採用方式/ヘッダー照合/件数と条件・世代を保持し、CSV本文の型検証はしない。
全ファイルの照合診断が0件でなければ明示確認は拒否する。新しい確認要求・別Controller・複製通知の流用を拒否する。

ReadCancelledなら停止後に`finish_confirmation(request)`、InputReadErrorなら
`finish_confirmation(request, diagnostics=error.diagnostics)`を所有スレッドへ配送する。
予期しない例外は停止後に`fail_operation(request.operation, diagnostics)`を使う。
中断要求だけでOperationを解放せず、終了要求も停止通知まで待つ。旧通知は現在の要求を解放しない。
finish_confirmationのTrueは通知の確定であり、利用者確認成功ではない。不正通知は診断付きで安全に操作を終了する。

入力/条件変更で準備情報と全確認が失効する。既存begin_run等が開始されると確認待ち通知も破棄し、遅延採用を防ぐ。
既に成立した確認は同じ入力/条件の実行中も参照可能だが、結果の検証を代用しない。
`begin_run` の列対応確認ゲートは実装済み（D-41）。現在の入力・条件・世代に対する明示確認と、ほかの開始条件を満たす場合に実行状態へ遷移する。
