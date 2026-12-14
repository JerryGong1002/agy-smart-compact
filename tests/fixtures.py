"""Generate paired transcripts without consulting host data."""
from pathlib import Path
import json

from tests import make_test_run_dir


def paired_logs(*, reset: bool = False) -> Path:
    path = make_test_run_dir("reset" if reset else "crossing") / ".system_generated" / "logs"
    path.mkdir(parents=True)
    compact, full = [], []
    # Two epochs, both starting at zero. The second is the active branch.
    for epoch, count in enumerate((23, 32) if reset else (8, 13)):
        for step in range(count):
            kind, source = "PLANNER_RESPONSE", "MODEL"
            message = f"Batch {epoch} sample {step}"
            if step == 0:
                kind, source = "USER_INPUT", "USER_EXPLICIT"
                message = f"目标是核对模拟站点 {epoch}，必须保留风速表。"
            elif step == 4:
                kind = "LIST_DIRECTORY"
            elif step == 5:
                kind, source = "CHECKPOINT", "SYSTEM"
                message = f"Checkpoint {epoch}. Sensor check in progress."
            row = dict(step_index=step, source=source, type=kind, status="DONE",
                       created_at=f"2026-01-01T00:0{epoch}:{step:02d}Z", content=message)
            short = row.copy()
            if epoch and not reset and step in (7, 9, 12):
                gaps = {"content": {7: 10043, 9: 12274, 12: 8186}[step]}
                if step == 12:
                    gaps["thinking"] = 3343
                short["truncated_fields"] = list(gaps)
                for field, size in gaps.items():
                    body = f"校准样本 {field} {step} "
                    if step == 7:
                        body += "校验编号 IRIS-420 模拟站点匹配成功 "
                    body += "x" * (size - 2 - len(body.encode()))
                    row[field] = f"begin\n{body}\nend"
                    short[field] = f"begin\n<truncated {size} bytes>\nend"
            compact.append(short)
            full.append(row)
    if not reset:
        # Exercise adjacent out-of-order records in the full stream.
        full[11], full[12] = full[12], full[11]
    for name, rows in (("transcript", compact), ("transcript_full", full)):
        (path / (name + ".jsonl")).write_bytes(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows).encode()
        )
    return path
