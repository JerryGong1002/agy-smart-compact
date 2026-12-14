"""Compatibility diagnostic API for callers requesting a full one-off scan."""
from __future__ import annotations
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
import json

@dataclass
class TranscriptScanResult:
    """Summary of complete `\n`-terminated lines in a live session `transcript.jsonl`."""

    compact_path: Path
    full_path: Optional[Path]
    total_lines: int
    consumed_bytes: int
    checkpoint_count: int
    latest_checkpoint_line: Optional[int]
    latest_checkpoint_step_index: Optional[int]
    latest_checkpoint_created_at: str
    pre_checkpoint_lines: int
    pre_checkpoint_bytes: int
    latest_total_tokens: Optional[int]


def scan_transcript_state(
    compact_path: Path, full_path: Optional[Path] = None
) -> Optional[TranscriptScanResult]:
    """Scan complete `\n`-closed lines in `compact_path` for `CHECKPOINT` steps and token usage."""
    try:
        raw_bytes = compact_path.read_bytes()
    except OSError:
        return None

    last_lf = raw_bytes.rfind(b"\n")
    if last_lf < 0:
        return None
    closed_bytes = raw_bytes[: last_lf + 1]
    raw_lines = closed_bytes.split(b"\n")[:-1]

    total_lines = 0
    byte_cursor = 0
    checkpoint_count = 0
    latest_ckpt_line: Optional[int] = None
    latest_ckpt_step: Optional[int] = None
    latest_ckpt_created_at = ""
    pre_ckpt_lines = 0
    pre_ckpt_bytes = 0
    latest_total_tokens: Optional[int] = None

    for idx, line_bytes in enumerate(raw_lines, 1):
        line_len_with_lf = len(line_bytes) + 1
        stripped = line_bytes.strip()
        if not stripped:
            byte_cursor += line_len_with_lf
            continue
        try:
            obj = json.loads(stripped.decode("utf-8"))
        except Exception:
            byte_cursor += line_len_with_lf
            continue
        if not isinstance(obj, dict):
            byte_cursor += line_len_with_lf
            continue

        total_lines += 1
        step_type = str(obj.get("type") or "")
        if step_type == "CHECKPOINT":
            checkpoint_count += 1
            latest_ckpt_line = idx
            step_idx_val = obj.get("step_index")
            latest_ckpt_step = (
                step_idx_val
                if isinstance(step_idx_val, int) and not isinstance(step_idx_val, bool)
                else None
            )
            latest_ckpt_created_at = str(obj.get("created_at") or "")
            pre_ckpt_lines = total_lines - 1
            pre_ckpt_bytes = byte_cursor

        if step_type == "PLANNER_RESPONSE":
            in_tok = obj.get("input_tokens")
            cache_tok = obj.get("cache_read_tokens")
            has_in = isinstance(in_tok, int) and not isinstance(in_tok, bool)
            has_cache = isinstance(cache_tok, int) and not isinstance(cache_tok, bool)
            if has_in or has_cache:
                latest_total_tokens = (int(in_tok) if has_in else 0) + (
                    int(cache_tok) if has_cache else 0
                )

        byte_cursor += line_len_with_lf

    return TranscriptScanResult(
        compact_path=compact_path,
        full_path=full_path,
        total_lines=total_lines,
        consumed_bytes=len(closed_bytes),
        checkpoint_count=checkpoint_count,
        latest_checkpoint_line=latest_ckpt_line,
        latest_checkpoint_step_index=latest_ckpt_step,
        latest_checkpoint_created_at=latest_ckpt_created_at,
        pre_checkpoint_lines=pre_ckpt_lines,
        pre_checkpoint_bytes=pre_ckpt_bytes,
        latest_total_tokens=latest_total_tokens,
    )


