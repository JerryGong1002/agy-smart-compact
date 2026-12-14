"""Offline end-to-end lifecycle on one growing synthetic transcript, no model calls."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import math
import statistics

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.benchmark_v4 import synthetic, score, tokens


def run(directory, plugin):
    work = Path(tempfile.mkdtemp(prefix="cycles-", dir=directory))
    path = work / "transcript.jsonl"
    rows = []
    step = previous = 0

    def append(kind, text, source, usage=None):
        nonlocal step
        row = dict(type=kind, source=source, content=text, step_index=step, status="DONE")
        if usage is not None:
            row["input_tokens"] = usage
        with path.open("ab") as fh:
            fh.write(json.dumps(row, ensure_ascii=False).encode("utf-8") + b"\n")
        step += 1

    def invoke(event="PreInvocation"):
        request = dict(conversationId="synthetic-10", workspacePaths=[str(work)],
                       transcriptPath=str(path), hookEventName=event)
        cmd = ["python", "-S", "-X", "utf8", "./hooks/auto_compact_hook.py", "--event", event,
               "--store-dir", str(work / "store"), "--export-dir", str(work/"exports")]
        start = time.perf_counter()
        result = subprocess.run(cmd, cwd=plugin, input=json.dumps(request).encode(),
                                capture_output=True, check=True, timeout=15)
        elapsed = round(1000 * (time.perf_counter() - start), 2)
        if result.stderr:
            raise RuntimeError("Hook stderr was not empty")
        steps = json.loads(result.stdout).get("injectSteps", [])
        text = steps[0]["systemMessage"]["systemMessage"] if steps else ""
        return text, elapsed

    for i, (size, records) in enumerate(synthetic(), 1):
        new = [r for r in records[previous:-1] if r.branch_state=="ACTIVE"]
        previous = len(records)
        mid = len(new) * 2 // 3
        for r in new[:mid]:
            append(r.step_type, r.content, r.source)
        append("PLANNER_RESPONSE","","MODEL",270000)
        brief, prep_ms = invoke()
        if not brief or tokens(brief)>400:
            raise ValueError("Missing or oversized preparation")
        append("SYSTEM_MESSAGE", brief, "SYSTEM")
        extra, stable_ms = invoke()
        if extra:
            raise ValueError("Repeated preparation")
        for r in new[mid:]:
            append(r.step_type, r.content, r.source)
        append("PLANNER_RESPONSE","","MODEL",460000)
        update, update_ms = invoke()
        if tokens(update)>300:
            raise ValueError("Oversized update")
        if update:
            append("SYSTEM_MESSAGE",update,"SYSTEM")
        if invoke("Stop")[0]:
            raise ValueError("Unexpected stop injection")
        append("CHECKPOINT",records[-1].content,"SYSTEM")
        body, elapsed = invoke()
        if not body or tokens(body)>2400:
            raise ValueError("Missing or oversized recovery")
        rows.append(dict(cycle=i, nominal_tokens=size, transcript_bytes=path.stat().st_size,
                         prepared=tokens(brief), update=tokens(update), recovered=tokens(body),
                         preparation_ms=prep_ms, stable_ms=stable_ms, update_check_ms=update_ms,
                         recovery_ms=elapsed, coverage=score(body + records[-1].content)))
        append("SYSTEM_MESSAGE", body, "SYSTEM")
        append("PLANNER_RESPONSE","继续。","MODEL",25000)
        if invoke()[0]:
            raise ValueError("Duplicate during cooldown")
    sealed = len(list((work/"store").glob("hf_*/PUBLISHED.seal")))
    if sealed != len(rows):
        raise ValueError("Expected exactly one archive per checkpoint")
    return {"scope":"Synthetic compact-only growing transcript, scripted checkpoints, no model calls.",
            "sealed_packages":sealed, "cycles":rows,
            "recovery_p95_ms": sorted(r["recovery_ms"] for r in rows)[math.ceil(0.95*len(rows))-1],
            "recovery_median_ms":statistics.median(r["recovery_ms"] for r in rows)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir",required=True,type=Path)
    parser.add_argument("--plugin",type=Path,default=ROOT/"templates/plugins/agy-smart-compact")
    args = parser.parse_args()
    print(json.dumps(run(args.work_dir.resolve(),args.plugin.resolve()),indent=2))
