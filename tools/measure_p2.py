"""LinuxでP2の取得・確認準備・型検証を計測し、JSON Linesを出力する。"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory, gettempdir
from threading import Event
from time import perf_counter
from unittest.mock import patch

from csv_automation.confirmation import prepare_confirmation
from csv_automation.reading import InputReadError, ReadCancelled, SnapshotAcquirer, StrictDecoder
from csv_automation.state import Cancellation, Controller, InputRequest
from csv_automation.validation import StreamingValidator
from tools.p2_fixtures import CASES, Input, conditions_for, generate


def proc_fields(path):
    with Path(path).open() as stream:
        return {key.strip(): value.strip() for key, _, value in
                (line.partition(":") for line in stream if ":" in line)}


def environment():
    memory = proc_fields("/proc/meminfo")
    cpu = proc_fields("/proc/cpuinfo")
    cgroup_limit = Path("/sys/fs/cgroup/memory.max")
    versions = {}
    for package in ("openpyxl", "et-xmlfile", "pytest"):
        try:
            versions[package] = version(package)
        except PackageNotFoundError:
            versions[package] = None
    return {
        "platform": platform.platform(), "distribution": platform.freedesktop_os_release()["PRETTY_NAME"],
        "cpu": cpu.get("model name", "").strip(), "logical_cpus_available": len(os.sched_getaffinity(0)),
        "ram_total": memory["MemTotal"].strip(), "ram_available": memory["MemAvailable"].strip(),
        "cgroup_memory_max": cgroup_limit.read_text().strip() if cgroup_limit.exists() else None,
        "temp_free_bytes": shutil.disk_usage(gettempdir()).free, "python": platform.python_version(),
        "dependencies": versions, "application_dependencies": [],
        "measurement_sha256": {
            name: hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
            for name in ("measure_p2.py", "p2_fixtures.py")
        },
        "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
    }


def cancel_during_confirmation(worker, controller, request):
    first_chunk = Event()
    resume = Event()
    original_chunks = StrictDecoder._chunks

    def observed_chunks(decoder, snapshot, encoding, cancel):
        with_chunks = original_chunks(decoder, snapshot, encoding, cancel)
        try:
            for text in with_chunks:
                if not first_chunk.is_set():
                    first_chunk.set()
                    if not resume.wait(timeout=10):
                        raise TimeoutError("Cancellation was not requested")
                yield text
        finally:
            with_chunks.close()

    def run_until_cancelled():
        with patch.object(StrictDecoder, "_chunks", observed_chunks):
            try:
                prepare_confirmation(request)
            except ReadCancelled:
                return perf_counter()
        raise AssertionError("Confirmation finished before cancellation")

    future = worker.submit(run_until_cancelled)
    if not first_chunk.wait(timeout=10):
        future.result(timeout=0)
        raise TimeoutError("No decoded chunk before cancellation")
    requested_at = perf_counter()
    try:
        assert controller.request_cancel()
    finally:
        resume.set()
    stopped_after = future.result() - requested_at
    assert controller.finish_confirmation(request)
    return stopped_after


def measure(case, inputs):
    requests = tuple(InputRequest(item.path.stem, item.path) for item in inputs)
    controller = Controller()
    expected_code = {
        "files-101": "file_limit", "bytes-100000001": "byte_limit",
        "records-500001": "record_limit", "columns-101": "column_limit",
        "field-32768": "field_limit", "utf8-field-32768": "field_limit",
        "total-bytes-100000001": "byte_limit", "total-records-500001": "record_limit",
    }.get(case)
    timings = dict(acquisition=None, confirmation=None, validation=None)
    stopped_after = None
    status = "rejected"
    cancel_validation = case == "mixed-cancel"
    cancel_confirmation = case == "mixed-confirm-cancel"
    start = perf_counter()
    with ThreadPoolExecutor(max_workers=1) as worker:
        stage = perf_counter()
        if case == "files-101":
            # 通常の入口はワーカー発行前に拒否する。取得器の独立した防御も確認する。
            try:
                controller.begin_acquisition(requests)
            except ValueError:
                pass
            else:
                raise AssertionError("Controller accepted 101 files")
        else:
            operation = controller.begin_acquisition(requests)
            acquired = worker.submit(SnapshotAcquirer().acquire, requests, operation.cancel).result()
            assert controller.finish_acquisition(operation, acquired.snapshots, acquired.diagnostics)
        timings["acquisition"] = perf_counter() - stage

        if controller.view.inputs:
            stage = perf_counter()
            controller.set_conditions(conditions_for(case, inputs))
            confirmation = controller.begin_confirmation()
            if cancel_confirmation:
                stopped_after = cancel_during_confirmation(worker, controller, confirmation)
                status = "cancelled"
            else:
                try:
                    preview = worker.submit(prepare_confirmation, confirmation).result()
                except InputReadError as error:
                    assert controller.finish_confirmation(confirmation, diagnostics=error.diagnostics)
                else:
                    assert controller.finish_confirmation(confirmation, preview)
                    assert controller.confirm_mapping(preview)
            timings["confirmation"] = perf_counter() - stage

            if controller.mapping_confirmation is not None:
                stage = perf_counter()
                request = controller.begin_validation()
                validator = StreamingValidator()
                if cancel_validation:
                    first_row = Event()

                    def run_until_cancelled():
                        try:
                            validator.validate(request, on_row=lambda _: first_row.set())
                        except ReadCancelled:
                            return perf_counter()
                        raise AssertionError("Validation finished before cancellation")

                    future = worker.submit(run_until_cancelled)
                    if not first_row.wait(timeout=180):
                        future.result(timeout=0)
                        raise TimeoutError("No typed row before cancellation")
                    requested_at = perf_counter()
                    assert controller.request_cancel()
                    stopped_after = future.result() - requested_at
                    assert controller.finish_validation(request)
                    status = "cancelled"
                else:
                    outcome = worker.submit(validator.validate, request).result()
                    assert controller.finish_validation(request, outcome)
                    if controller.validation_evidence is not None:
                        assert sum(file.record_count for file in outcome.evidence.files) == sum(
                            item.rows for item in inputs)
                        status = "validated"
                timings["validation"] = perf_counter() - stage

    total = perf_counter() - start
    diagnostics = controller.view.diagnostics
    if case == "files-101":
        diagnostics = SnapshotAcquirer().acquire(requests, Cancellation(Event())).diagnostics

    if expected_code or cancel_confirmation:
        assert controller.confirmation_preview is None
        assert controller.mapping_confirmation is None
        assert controller.validation_evidence is None
        assert timings["validation"] is None
    if expected_code:
        assert status == "rejected" and diagnostics.total_errors == 1
        assert diagnostics.errors[0].code == expected_code, diagnostics
        if expected_code in {"file_limit", "byte_limit"}:
            assert not controller.view.inputs
            assert timings["confirmation"] is None
    elif case.startswith("errors-"):
        expected_errors = int(case.split("-")[1])
        assert status == "rejected" and diagnostics.total_errors == expected_errors
        assert len(diagnostics.errors) == min(expected_errors, 1000)
        assert all(error.code == "invalid_cell" for error in diagnostics.errors)
    else:
        assert not diagnostics.total_errors, diagnostics
        assert status == ("cancelled" if cancel_validation or cancel_confirmation else "validated")
    return {
        "seconds": timings, "total_seconds": total,
        "target_seconds": (timings["acquisition"] + timings["validation"]
                           if timings["validation"] is not None else None),
        "peak_rss_mib": int(proc_fields("/proc/self/status")["VmHWM"].split()[0]) / 1024,
        "stop_seconds": stopped_after, "errors": diagnostics.total_errors,
        "details": len(diagnostics.errors), "code": diagnostics.errors[0].code if diagnostics.errors else None,
        "status": status, "owner_state": controller.view.state.name,
    }


def manifest(inputs):
    files = []
    for item in inputs:
        with item.path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            os.fsync(stream.fileno())
            os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        files.append({"name": item.path.name, "sha256": digest, "bytes": item.path.stat().st_size,
                      "rows": item.rows, "columns": len(item.headers)})
    encoded = json.dumps(files, sort_keys=True, separators=(",", ":")).encode("ascii")
    return {"files": files, "manifest_sha256": hashlib.sha256(encoded).hexdigest()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=CASES, action="append")
    parser.add_argument("--worker-input", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not __debug__:
        parser.error("Run without Python optimization to keep measurement assertions active")
    if args.worker_input:
        case, inputs = json.loads(args.worker_input.read_text())
        print(json.dumps(measure(case, tuple(Input(Path(path), tuple(headers), rows)
                                            for path, headers, rows in inputs))))
        return

    print(json.dumps({"environment": environment()}), flush=True)
    for case in args.case or CASES:
        with TemporaryDirectory(prefix="p2-measure-") as tmp:
            directory = Path(tmp).resolve()
            inputs = generate(directory, case)
            metadata = manifest(inputs)
            print(json.dumps({"case": case, **metadata}), flush=True)
            descriptor = directory / "input.json"
            descriptor.write_text(json.dumps([case, [(str(item.path), item.headers, item.rows)
                                                    for item in inputs]]), encoding="ascii")
            for trial in ("cold", "warm1", "warm2", "warm3"):
                raw = subprocess.check_output(
                    [sys.executable, "-m", "tools.measure_p2", "--worker-input", str(descriptor)],
                    text=True,
                )
                print(json.dumps({"case": case, "trial": trial, **json.loads(raw)}), flush=True)


if __name__ == "__main__":
    main()
