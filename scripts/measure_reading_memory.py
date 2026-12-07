"""Linux専用の単発RSS計測。入力を変更せず、各計測は新規プロセスで実行する。"""

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import platform
import resource
import sys
import time


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("input", type=Path)
    parser.add_argument("--implementation", type=Path)
    parser.add_argument("--mode", choices=("read", "stream"), default="read")
    args = parser.parse_args()
    if args.implementation:
        name = "csv_automation._memory_baseline"
        spec = importlib.util.spec_from_file_location(name, args.implementation)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    else:
        import csv_automation.reading as module
    from csv_automation.contracts import InputSnapshot

    class Cancel:
        is_cancelled = False

    start = time.perf_counter()
    path = args.input.resolve(strict=True)
    snapshot = InputSnapshot("benchmark", path, path.read_bytes())
    sha = hashlib.sha256(snapshot.content).hexdigest()
    reader = module.CsvReader()
    rows = fields = chars = 0
    parse_start = time.perf_counter()
    if args.mode == "read":
        retained = reader.read(snapshot, Cancel())
        for record in retained.records:
            rows += 1
            fields += len(record.values)
            chars += sum(map(len, record.values))
    else:
        with reader.stream(snapshot, Cancel()) as records:
            for record in records:
                rows += 1
                fields += len(record.values)
                chars += sum(map(len, record.values))
            assert records.completed
    result = {
        "input": path.name, "bytes": len(snapshot.content), "sha256": sha,
        "mode": args.mode, "records": rows, "fields": fields, "characters": chars,
        "peak_rss_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 2),
        "parse_consume_seconds": round(time.perf_counter() - parse_start, 3),
        "total_seconds": round(time.perf_counter() - start, 3),
        "python": platform.python_version(), "platform": platform.platform(),
    }
    print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
