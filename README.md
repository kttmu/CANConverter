# CAN Format Converter

CAN / CAN FD のログを変換する Windows 向けのツールです。CANoe がない PC でも使えます。

- ASC、BLF、MF4 を相互に変換する
- DBC でデコードし、CSV または MAT に出力する
- 分割されたログを、1 回の走行として結合する

変換はすべて PC 内で行い、外部への通信はしません。

<img src="icon/screen1.png" alt="変換画面" width="560">

## 導入と起動

Python 3.10 以降が必要です。このフォルダーで PowerShell を開き、初回だけ次を実行します。

```powershell
py -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
```

起動するときは、次を実行します。

```powershell
.\.venv\Scripts\python .\src\main.py
```

## 使い方

1. **CAN ログ**を一覧にドロップします(複数可)。
2. CSV / MAT に変換するときは、**DBC** もドロップします。
3. **形式**を選び、**変換**を押します。

出力は、入力と同じフォルダーに `元の名前.csv` のように作られます。結果とフレーム数の内訳は、画面下の欄に表示されます。

### 時間軸(CSV / MAT)

| 選択肢 | 出力 |
|---|---|
| 一定周期(既定は 100 ms) | 各時刻に、直前に受信した値を入れた 1 つの表 |
| 全受信時刻(メッセージごとに別ファイル) | `元の名前` フォルダーに、メッセージごとの表 |
| 全受信時刻(1 つの表、前回値保持) | 1 フレームを 1 行にした表。受信していない信号には直前の値を入れる |
| 全受信時刻(1 つの表、未受信は空欄) | 1 フレームを 1 行にした表。受信した信号だけに値を入れる |

一度も受信していない信号は、CSV では空欄、MAT では NaN です。全受信時刻を 1 つの表にすると、信号が多いログでは巨大になります。

### チャンネルごとの DBC

複数の DBC で同じ ID の定義が異なる場合は、ログの ID と最も一致する DBC の割り当てが提案されます。確認して「はい」を押すと変換します。自分で選ぶときは「チャンネルごとの DBC...」を使います。この画面に出るのは、一覧の先頭のログにあるチャンネルだけです。

### ID の絞り込み

1 行目に `ID` と書いた XLSX をドロップします。値は 10 進数の数値か、`0x` で始まる 16 進数です。例は [target_id_sample.xlsx](target_id_sample.xlsx) にあります。信号数が多いログでは、絞り込むと速くなり、出力も小さくなります。

### 分割されたログの結合

ログのパスを 1 行に 1 つずつ書いたテキストファイル(`.txt`)を作り、ログの代わりにドロップします。

```text
# 2 回に分かれた走行
C:\logs\drive_001.blf
C:\logs\drive_002.blf
```

- 書いた順につなぎます。`#` で始まる行は無視します。
- 相対パスは、テキストファイルの場所が基準です。
- ログに記録開始日時がない場合は、前のファイルの直後に続けます。実際の空白時間は分からないため、警告が出ます。

### 注意

同名ファイルの設定を「上書き」にするときは、`drive.blf` と `drive.asc` のように、名前が同じで形式の違うログを一緒に変換しないでください。出力が、一覧にある別の入力ログを上書きすることがあります。既定の「別名で保存」では起きません。

## 起動や変換ができないとき

`module 'can' has no attribute ...` と出る場合は、名前の似た別のパッケージ `can` が `python-can` を壊しています。上の手順で `.venv` を作るか、次で直します。

```powershell
py -m pip uninstall can
py -m pip install --force-reinstall --no-deps python-can
```

## Python から使う

`src` を import の検索先に加えると、画面なしで変換できます。

```python
import sys
sys.path.insert(0, "src")
from canconv import Converter, Options

converter = Converter(Options(
    dbc_files=["vehicle.dbc", "body.dbc"],
    assignment={1: ["vehicle.dbc"], 2: ["body.dbc"]},  # チャンネルごとの DBC
    period_ms=100))
for name in ("drive_a", "drive_b"):
    result = converter.convert(f"{name}.blf", f"{name}.csv")
    print(result.summary())
```

変換の種類は、出力の拡張子で決まります。失敗すると `ConversionError` を送出します。進み具合の受け取り、中止、確認への応答が必要なときは、`Listener` を継承して `convert` の 3 番目の引数に渡します。設定の一覧は [options.py](src/canconv/options.py) にあります。

## 開発

### 構成

`main.py` は画面を開くだけです。画面(`gui`)は変換(`canconv`)を使いますが、`canconv` は画面に依存しません。

```text
src/
├─ main.py                 起動
├─ gui/                    画面
│  ├─ app.py               App: メイン画面
│  ├─ file_list.py         FileList: ファイルの一覧
│  ├─ output_panel.py      OutputPanel: 出力の設定欄
│  ├─ assignment_dialog.py AssignmentDialog: チャンネルごとの DBC
│  └─ worker.py            Worker: 変換スレッドと画面の連絡
└─ canconv/                変換
   ├─ converter.py         Converter: 変換の窓口
   ├─ options.py / result.py / listener.py / errors.py
   │                       設定、結果、変換中のやり取り、エラー
   ├─ pipelines.py         TranscodePipeline: ログ形式どうしの変換
   │                       DecodePipeline: DBC でデコードして表にする
   ├─ source.py            Source: 入力(1 本のログ、または分割ログ)
   ├─ id_list.py           ID リストの読み込み
   ├─ formats/             ASC / BLF / MF4 の読み書き(LogReader、LogWriter)
   ├─ frames.py            Batch: フレームの配列
   ├─ dbc.py               DBC の読み込み、割り当て、デコード
   ├─ layouts.py           TableLayout: 時間軸ごとの表の作り方
   ├─ tables.py            Table: CSV / MAT の書き出し
   └─ output.py            OutputTarget: 作業フォルダーと出力先
```

機能を増やすときは、次の場所に加えます。

| 増やすもの | 実装するクラス | 登録する場所 |
|---|---|---|
| ログ形式 | `LogReader`、`LogWriter` | [formats/\_\_init\_\_.py](src/canconv/formats/__init__.py) の `READERS`、`WRITERS` |
| 表の形式 | `Table` | [tables.py](src/canconv/tables.py) の `TABLES` |
| 時間軸 | `TableLayout` | [layouts.py](src/canconv/layouts.py) の `create_layout` |

画面から選べるようにするには、[output_panel.py](src/gui/output_panel.py) の `FORMATS`、`TABLE_FORMATS`、`AXES` と、[app.py](src/gui/app.py) の `LOG_TYPES` にも加えます。

### テスト

```powershell
.\.venv\Scripts\python -m pip install -r requirements-dev.txt
.\.venv\Scripts\python -m pytest tests
```

要求仕様は [docs/要求仕様書_USDM.md](docs/要求仕様書_USDM.md) にあります。実車のログと DBC は、リポジトリに入れないでください。

## お問い合わせ

不具合の報告や要望は GitHub の Issues へお寄せください。解説記事: https://qiita.com/kttmu/items/ec1c42dc840caa8cfcab
