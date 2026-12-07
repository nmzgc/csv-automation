"""SPEC §12 の架空入力。ファイルへ逐次書き込み、実データを参照しない。"""

import csv
from dataclasses import dataclass
from pathlib import Path

from csv_automation.contracts import ColumnBinding, CommonColumn, Conditions, DataType, Metric, MetricKind


@dataclass(frozen=True)
class Input:
    path: Path
    headers: tuple[str, ...]
    rows: int


A_HEADERS = ("注文日", "注文番号", "商品コード", "商品名", "数量", "単価", "売上金額", "店舗")
B_HEADERS = ("店舗", "受注日", "注文ID", "品番", "品名", "個数", "単価円", "金額円")
A_ROWS = (
    ("2024-01-01", "0001", "001", "架空ペン", "2", "100", "200", "東"),
    ("2024-01-02", "0002", "001", "架空ペン", "1", "100", "100", "東"),
    ("2024-02-29", "0003", "002", "架空帳面", "0", "250", "0", "西"),
)
B_ROWS = (
    ("東", "2024/01/03", "0004", "001", "架空ペン", "-1", "100", "-100"),
    ("西", "2025/01/01", "0005", "002", "架空帳面", "3", "250", "750"),
    ("東", "2024/01/04", "0006", "003", "架空定規", "1", "50", ""),
)
CASES = (
    "ab", "files-100", "files-101", "bytes-100000000", "bytes-100000001",
    "records-500000", "records-500001", "columns-100", "columns-101",
    "field-32767", "field-32768", "errors-1000", "errors-1001",
    "mixed", "mixed-cancel", "utf8-bom", "cp932", "japanese",
    "quoted-long", "quoted-newline", "decimal", "date", "errors-1005",
    "total-bytes-100000001", "total-records-500001",
    "utf8-field-32767", "utf8-field-32768", "mixed-confirm-cancel",
)


def write_csv(path, headers, rows, count, *, encoding="utf-8", newline="\n",
              quoting=csv.QUOTE_MINIMAL):
    with path.open("x", encoding=encoding, newline="") as stream:
        writer = csv.writer(stream, lineterminator=newline, quoting=quoting)
        writer.writerow(headers)
        writer.writerows(rows)
    return Input(path, headers, count)


def generate_ab(directory):
    return (
        write_csv(directory / "A.csv", A_HEADERS, A_ROWS, 3, encoding="utf-8-sig", newline="\r\n"),
        write_csv(directory / "B.csv", B_HEADERS, B_ROWS, 3, encoding="cp932"),
    )


def ab_conditions():
    types = (DataType.DATE, DataType.TEXT, DataType.TEXT, DataType.TEXT,
             DataType.NUMBER, DataType.NUMBER, DataType.NUMBER, DataType.TEXT)
    columns = tuple(CommonColumn(name, dtype, name == "売上金額")
                    for name, dtype in zip(A_HEADERS, types, strict=True))
    ordered_b = A_HEADERS[-1:] + A_HEADERS[:-1]
    bindings = tuple(
        ColumnBinding(source, header, index, name, date_format if name == "注文日" else None)
        for source, headers, names, date_format in (
            ("A", A_HEADERS, A_HEADERS, "YYYY-MM-DD"),
            ("B", B_HEADERS, ordered_b, "YYYY/MM/DD"),
        )
        for index, (header, name) in enumerate(zip(headers, names, strict=True))
    )
    return Conditions(columns, bindings, (), (Metric(MetricKind.ROW_COUNT, "件数"),))


def write_repeated(stream, line, count):
    batch = min(1000, max(1, 1_000_000 // len(line)))
    blocks, remainder = divmod(count, batch)
    if blocks:
        block = line * batch
        for _ in range(blocks):
            stream.write(block)
    stream.write(line * remainder)


def write_sized_csv(path, size):
    rows, remainder = divmod(size - len(b"c0\n"), 1000)
    with path.open("xb") as stream:
        stream.write(b"c0\n")
        write_repeated(stream, b"x" * 999 + b"\n", rows)
        if remainder:
            stream.write(b"x" * (remainder - 1) + b"\n")
    assert path.stat().st_size == size
    return Input(path, ("c0",), rows + bool(remainder))


def generate(directory, case):
    if case == "ab":
        return generate_ab(directory)
    kind, _, number = case.partition("-")
    single = ("c0",)
    path = directory / "data.csv"
    if kind == "bytes":
        return (write_sized_csv(path, int(number)),)
    if case == "total-bytes-100000001":
        inputs = tuple(write_sized_csv(directory / f"data{index:03}.csv",
                                       1_000_000 + (index == 99))
                       for index in range(100))
        assert sum(item.path.stat().st_size for item in inputs) == 100_000_001
        return inputs
    if case == "total-records-500001":
        inputs = []
        for index in range(100):
            rows = 5000 + (index == 99)
            inputs.append(write_csv(directory / f"data{index:03}.csv", single,
                                    (("x",) for _ in range(rows)), rows))
        assert sum(item.rows for item in inputs) == 500_001
        return tuple(inputs)
    if case.startswith("utf8-field-"):
        value = "架" * int(case.rsplit("-", 1)[1])
        return (write_csv(path, single, [(value,)], 1),)
    if kind in {"files", "records", "columns", "errors", "field"}:
        value = int(number)
        files = value if kind == "files" else 1
        rows = value if kind in {"records", "errors"} else 1
        headers = tuple(f"c{i}" for i in range(value)) if kind == "columns" else single
        field = "bad" if kind == "errors" else "x" * (value if kind == "field" else 1)
        inputs = []
        for index in range(files):
            path = directory / f"data{index:03}.csv"
            with path.open("xb") as stream:
                stream.write((",".join(headers) + "\n").encode("ascii"))
                write_repeated(stream, (",".join([field] * len(headers)) + "\n").encode("ascii"), rows)
            inputs.append(Input(path, headers, rows))
        return tuple(inputs)
    if kind == "mixed":
        return generate_mixed(directory)
    special = {
        "utf8-bom": ("x", "utf-8-sig", csv.QUOTE_MINIMAL),
        "cp932": ("架空", "cp932", csv.QUOTE_MINIMAL),
        "japanese": ("架空の品目", "utf-8", csv.QUOTE_MINIMAL),
        "quoted-long": ("x" * 32_767, "utf-8", csv.QUOTE_ALL),
        "quoted-newline": ('架空,品名\n"引用"', "utf-8", csv.QUOTE_MINIMAL),
        "decimal": ("-123456789012345.123456", "utf-8", csv.QUOTE_MINIMAL),
        "date": ("2024-02-29", "utf-8", csv.QUOTE_MINIMAL),
    }
    value, encoding, quoting = special[case]
    return (write_csv(path, single, [(value,)], 1, encoding=encoding, quoting=quoting),)


def generate_mixed(directory):
    headers = tuple(f"c{i}" for i in range(100))
    header = (",".join(headers) + "\n").encode("ascii")
    # 日付・Decimal・空欄許可のテキスト列。残りの容量は先頭ファイルで埋める。
    line = b"2024-02-29,-1.25," + b"," * 97 + b"\n"
    padding = 100_000_000 - 100 * len(header) - 500_000 * len(line)
    full, remainder = divmod(padding, 32_767)
    inputs = []
    for index in range(100):
        path = directory / f"mixed{index:03}.csv"
        with path.open("xb") as stream:
            stream.write(header)
            regular = 5000
            if index == 0:
                prefix = b"2024-02-29,-1.25,"
                suffix = b"," * 97 + b"\n"
                assert full + bool(remainder) <= regular
                write_repeated(stream, prefix + b"x" * 32_767 + suffix, full)
                if remainder:
                    stream.write(prefix + b"x" * remainder + suffix)
                regular -= full + bool(remainder)
            write_repeated(stream, line, regular)
        inputs.append(Input(path, headers, 5000))
    assert sum(item.path.stat().st_size for item in inputs) == 100_000_000
    return tuple(inputs)


def conditions_for(case, inputs):
    if case == "ab":
        return ab_conditions()
    source_headers = inputs[0].headers
    # 101列のケースでも有効な設定を渡し、CSV側の列数制限まで到達する。
    headers = source_headers[:100]
    mixed = case.startswith("mixed")
    types = dict.fromkeys(headers, DataType.TEXT)
    if case == "date" or mixed:
        types["c0"] = DataType.DATE
    if case.startswith("errors-") or case == "decimal":
        types["c0"] = DataType.NUMBER
    if mixed:
        types["c1"] = DataType.NUMBER
    columns = tuple(CommonColumn(header, types[header], mixed and index >= 2)
                    for index, header in enumerate(headers))
    bindings = tuple(
        ColumnBinding(item.path.stem, header, index, header,
                      "YYYY-MM-DD" if types[header] is DataType.DATE else None)
        for item in inputs for index, header in enumerate(headers)
    )
    return Conditions(columns, bindings, (), (Metric(MetricKind.ROW_COUNT, "件数"),))
