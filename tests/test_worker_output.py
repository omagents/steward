"""Pi RPC JSONL output text extraction (worker stdout -> published text)."""
from __future__ import annotations

import json
from pathlib import Path

from steward.orchestrator import _worker_output_text


def _write(tmp_path: Path, lines: list[dict | str]) -> Path:
    path = tmp_path / "stdout.log"
    path.write_text(
        "\n".join(line if isinstance(line, str) else json.dumps(line) for line in lines) + "\n",
        encoding="utf-8",
    )
    return path


def test_rpc_stream_extracts_last_assistant_message(tmp_path):
    path = _write(
        tmp_path,
        [
            {"id": "prompt-1", "type": "response", "command": "prompt", "success": True},
            {"type": "agent_start"},
            {"type": "message_end", "message": {"role": "user", "content": [{"type": "text", "text": "question"}]}},
            {"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": "first"}]}},
            {"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "final answer"}},
            {"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": "final answer"}]}},
            {"type": "agent_settled", "aborted": False},
        ],
    )
    assert _worker_output_text(path) == "final answer"


def test_rpc_stream_falls_back_to_streamed_deltas(tmp_path):
    path = _write(
        tmp_path,
        [
            {"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "hel"}},
            {"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "lo"}},
            {"type": "agent_settled", "aborted": False},
        ],
    )
    assert _worker_output_text(path) == "hello"


def test_plain_text_and_single_json_object_are_preserved(tmp_path):
    plain = tmp_path / "plain.log"
    plain.write_text("plain result\n")
    assert _worker_output_text(plain) == "plain result"
    single = tmp_path / "single.log"
    payload = {"verdict": "comment", "summary": "ok"}
    single.write_text(json.dumps(payload) + "\n")
    assert json.loads(_worker_output_text(single)) == payload


def test_rpc_string_content_and_multi_block_text(tmp_path):
    path = _write(tmp_path, [{"type": "message_end", "message": {"role": "assistant", "content": "  done  "}}])
    assert _worker_output_text(path) == "done"
    path2 = tmp_path / "blocks.log"
    path2.write_text(
        json.dumps(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "part1 "},
                        {"type": "tool_call", "name": "read"},
                        {"type": "text", "text": "part2"},
                    ],
                },
            }
        )
        + "\n"
    )
    assert _worker_output_text(path2) == "part1 part2"
