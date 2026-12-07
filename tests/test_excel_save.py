from datetime import date
from decimal import Decimal, localcontext
import errno
import os
from threading import Event
from xml.etree import ElementTree
from zipfile import ZipFile
import unittest

try:
    import pytest
except ModuleNotFoundError as error:
    if error.name != "pytest":
        raise
    raise unittest.SkipTest("Excel保存検証にはpytestが必要です") from error

pytest.importorskip("openpyxl")

from openpyxl import load_workbook
from openpyxl.cell import _writer as cell_writer

from csv_automation import excel, saving
from csv_automation.contracts import AggregateResult, Generation, InputSnapshot
from csv_automation.excel import OpenpyxlExcelWriter
from csv_automation.state import Cancellation


@pytest.fixture
def result():
    return AggregateResult(
        Generation(1, 1), ("=見出し", "架空値"),
        (
            ("=1+1", Decimal("0.1")),
            ("+1", Decimal("0.000001")),
            ("-1", Decimal("999999999999999")),
            ("@SUM(A1)", Decimal("1234567890.123456")),
            ("001", Decimal("1000000000000000")),
            ("#REF!", Decimal("-0")),
            (date(1, 1, 1), Decimal("-0.1")),
            ("架空", Decimal("999999999999999.000001")),
            ("空欄", None),
            ("件数", 10),
            ("補助列", True),
            ("小さい値", Decimal("0.0000009")),
            ("大きい合計", Decimal("499999999999999999999.500000")),
        ), 13, 13,
    )


@pytest.fixture
def pending(tmp_path, result):
    return OpenpyxlExcelWriter().prepare(
        result, tmp_path / "fiction.xlsx", (), Cancellation(Event())
    )


@pytest.mark.parametrize(("value", "over_limit"), [
    ("😀" * 32_767, True),
    ("😀" * 16_383 + "a", False),
    ("😀" * 16_383 + "ab", True),
    ("界" * 32_767, False),
    ("界" * 32_768, True),
], ids=[
    "astral-over", "astral-exact", "astral-plus-one", "bmp-exact", "bmp-plus-one",
])
def test_writer_text_limit_in_utf16_code_units(tmp_path, value, over_limit):
    result = AggregateResult(Generation(1, 1), ("架空値",), ((value,),), 1, 1)
    target = tmp_path / "fiction.xlsx"
    writer = OpenpyxlExcelWriter()
    cancel = Cancellation(Event())
    if over_limit:
        with pytest.raises(ValueError, match="Excelの文字列長"):
            writer.prepare(result, target, (), cancel)
        assert list(tmp_path.iterdir()) == []
    else:
        assert writer.prepare(result, target, (), cancel).commit().committed
        workbook = load_workbook(target)
        try:
            assert workbook.active["A2"].value == value
        finally:
            workbook.close()


def test_verified_excel_round_trip(tmp_path, pending):
    target = tmp_path / "fiction.xlsx"
    assert not target.exists()
    temporary, = tmp_path.iterdir()
    assert temporary.name.startswith(".csv-automation-")
    assert pending.commit().committed
    assert list(tmp_path.iterdir()) == [target]
    assert [(notice.column, notice.count) for notice in pending.numeric_text_notices] == [
        ("架空値", 5),
    ]

    ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with ZipFile(target) as archive:
        assert not any("externalLink" in name or "vbaProject" in name
                       for name in archive.namelist())
        document = ElementTree.fromstring(archive.read("xl/worksheets/sheet1.xml"))
    assert document.findall(".//s:f", ns) == []
    xml_numbers = {
        cell.get("r"): Decimal(cell.findtext("s:v", namespaces=ns))
        for cell in document.findall(".//s:c[@t='n']", ns)
    }
    assert xml_numbers == {
        "B2": Decimal("0.1"), "B3": Decimal("0.000001"),
        "B4": Decimal("999999999999999"), "B7": Decimal("0"),
        "B8": Decimal("-0.1"), "B11": Decimal("10"),
    }
    workbook = load_workbook(target)
    try:
        sheet = workbook.active
        for address, expected in xml_numbers.items():
            assert sheet[address].data_type == "n"
            assert Decimal(str(sheet[address].value)) == expected
        for address, expected in {
            "A1": "=見出し", "A2": "=1+1", "A3": "+1", "A4": "-1",
            "A5": "@SUM(A1)", "A6": "001", "A7": "#REF!", "A8": "0001-01-01",
            "B5": "1234567890.123456", "B6": "1000000000000000",
            "B9": "999999999999999.000001", "B13": "0.0000009",
            "B14": "499999999999999999999.500000",
        }.items():
            assert sheet[address].data_type == "s"
            assert sheet[address].value == expected
        assert sheet["B10"].value is None
        assert sheet["B12"].value is True
    finally:
        workbook.close()


def test_candidate_decision_does_not_round_using_active_context():
    with localcontext() as ctx:
        ctx.prec = 3
        assert excel._numeric_candidate(Decimal("999999999999999")) == 999999999999999
        assert excel._numeric_candidate(Decimal("999999999999999.000001")) is None


@pytest.mark.parametrize("fail_retry", [False, True])
def test_numeric_xml_mismatch_falls_back_and_reverifies(tmp_path, result, monkeypatch, fail_retry):
    real_safe_string = cell_writer.safe_string
    save_attempts = []
    real_write = excel._write

    def corrupt_numeric_string(value):
        if value == 0.1 or (fail_retry and len(save_attempts) == 2 and value == 10):
            return "0.2"
        return real_safe_string(value)

    def track_write(stream, result, forced_text, cancel):
        save_attempts.append(forced_text.copy())
        return real_write(stream, result, forced_text, cancel)

    monkeypatch.setattr(cell_writer, "safe_string", corrupt_numeric_string)
    monkeypatch.setattr(excel, "_write", track_write)
    target = tmp_path / "fiction.xlsx"
    writer = OpenpyxlExcelWriter()
    cancel = Cancellation(Event())
    if fail_retry:
        with pytest.raises(ValueError, match="再検証"):
            writer.prepare(result, target, (), cancel)
        assert list(tmp_path.iterdir()) == []
    else:
        prepared = writer.prepare(result, target, (), cancel)
        assert prepared.commit().committed
        assert any(notice.count == 1 and "往復検証" in notice.reason
                   for notice in prepared.numeric_text_notices)
        workbook = load_workbook(target)
        try:
            assert workbook.active["B2"].data_type == "s"
            assert workbook.active["B2"].value == "0.1"
        finally:
            workbook.close()
    assert save_attempts == [set(), {(2, 2)}]


def test_cancel_after_preparation_discards_only_its_temporary_file(tmp_path, pending):
    unrelated = tmp_path / ".csv-automation-unrelated.tmp"
    unrelated.write_bytes(b"unrelated")
    pending.discard()
    pending.discard()
    assert list(tmp_path.iterdir()) == [unrelated]
    assert unrelated.read_bytes() == b"unrelated"
    with pytest.raises(RuntimeError):
        pending.commit()


def test_cancel_during_preparation_removes_temporary_file(tmp_path):
    event = Event()
    target = tmp_path / "fiction.xlsx"

    def write(stream):
        assert len(list(tmp_path.iterdir())) == 1
        stream.write(b"synthetic")
        event.set()

    with pytest.raises(saving.SaveCancelled):
        saving.prepare_save(target, (), Cancellation(event), write)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX link fault injection")
def test_link_unsupported_stops_and_cleans_up(tmp_path, pending, monkeypatch):
    def unsupported(source, target):
        raise OSError(errno.EOPNOTSUPP, "injected")

    monkeypatch.setattr(os, "link", unsupported)
    outcome = pending.commit()
    assert not outcome.committed
    assert outcome.diagnostics.errors[0].code == "save_commit"
    assert not outcome.cleanup_warning
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX unlink fault injection")
def test_unlink_failure_after_commit_keeps_final_and_reports_warning(tmp_path, pending, monkeypatch):
    temporary, = tmp_path.iterdir()
    target = tmp_path / "fiction.xlsx"

    def fail_unlink(path, *args, **kwargs):
        assert path == temporary
        assert target.samefile(temporary)
        raise PermissionError("injected")

    with monkeypatch.context() as patch:
        patch.setattr(type(temporary), "unlink", fail_unlink)
        outcome = pending.commit()
    assert outcome.committed
    assert outcome.diagnostics.total_errors == 0
    assert str(temporary) in outcome.cleanup_warning
    pending.discard()
    assert target.samefile(temporary)
    assert target.read_bytes().startswith(b"PK")


@pytest.mark.parametrize("kind", ["file", "directory", "link"])
@pytest.mark.parametrize("when", ["before_prepare", "before_commit"])
def test_conflicting_target_is_preserved(tmp_path, result, kind, when):
    target = tmp_path / "fiction.xlsx"
    writer = OpenpyxlExcelWriter()
    cancel = Cancellation(Event())
    if when == "before_commit":
        prepared = writer.prepare(result, target, (), cancel)
    if kind == "file":
        target.write_bytes(b"existing")
    elif kind == "directory":
        target.mkdir()
    else:
        try:
            target.symlink_to("missing-destination")
        except OSError as error:
            if os.name != "nt":
                raise
            pytest.skip(f"symlink unavailable: {error}")

    if when == "before_prepare":
        with pytest.raises(FileExistsError):
            writer.prepare(result, target, (), cancel)
    else:
        outcome = prepared.commit()
        assert not outcome.committed
        if os.name == "posix" or kind == "file":
            assert outcome.diagnostics.errors[0].code == "save_conflict"
    assert list(tmp_path.iterdir()) == [target]
    if kind == "file":
        assert target.read_bytes() == b"existing"
    elif kind == "directory":
        assert target.is_dir()
    else:
        assert str(target.readlink()) == "missing-destination"


@pytest.mark.parametrize("alias", ["same_path", "hard_link", "symbolic_link"])
def test_output_matching_input_identity_is_rejected(tmp_path, result, alias):
    if os.name != "posix" and alias != "same_path":
        pytest.skip("POSIX links")
    target = tmp_path / "fiction.xlsx"
    source = target if alias == "same_path" else tmp_path / "fiction.csv"
    content = b"fiction\n1\n"
    source.write_bytes(content)
    if alias == "hard_link":
        target.hardlink_to(source)
    elif alias == "symbolic_link":
        target.symlink_to(source)
    snapshot = InputSnapshot("fiction", source, content)
    with pytest.raises(ValueError, match="同じ実体"):
        OpenpyxlExcelWriter().prepare(result, target, (snapshot,), Cancellation(Event()))
    assert target.samefile(source)
    assert source.read_bytes() == content
    assert not list(tmp_path.glob(".csv-automation-*.tmp"))


def test_fsync_failure_leaves_no_output(tmp_path, result, monkeypatch):
    def fail_fsync(descriptor):
        assert os.fstat(descriptor).st_size > 0
        raise OSError(errno.ENOSPC, "injected")

    monkeypatch.setattr(os, "fsync", fail_fsync)
    with pytest.raises(OSError) as failure:
        OpenpyxlExcelWriter().prepare(
            result, tmp_path / "fiction.xlsx", (), Cancellation(Event())
        )
    assert failure.value.errno == errno.ENOSPC
    assert list(tmp_path.iterdir()) == []


def test_replaced_temporary_entry_is_neither_published_nor_deleted(tmp_path, pending):
    temporary, = tmp_path.iterdir()
    moved = tmp_path / "moved"
    temporary.rename(moved)
    temporary.write_bytes(b"other owner")
    outcome = pending.commit()
    assert not outcome.committed
    assert outcome.diagnostics.total_errors == 2
    assert temporary.read_bytes() == b"other owner"
    assert moved.read_bytes().startswith(b"PK")
    assert not (tmp_path / "fiction.xlsx").exists()


def test_result_with_trailing_blank_row_preserves_dimensions(tmp_path):
    result = AggregateResult(Generation(1, 1), ("架空",), ((None,),), 1, 1)
    target = tmp_path / "fiction.xlsx"
    prepared = OpenpyxlExcelWriter().prepare(result, target, (), Cancellation(Event()))
    assert prepared.commit().committed
    workbook = load_workbook(target, read_only=True)
    try:
        assert list(workbook.active.values) == [("架空",), (None,)]
    finally:
        workbook.close()
