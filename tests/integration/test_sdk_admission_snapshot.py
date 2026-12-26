"""Exact historical SDK results do not depend on projected event size."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from tests.fixtures.core_factory import loopback_server
from tests.integration.test_sdk_terminal_output import _answer, _client
from voidcode.sdk import RunAdmission


@pytest.mark.parametrize("remote", [False, True])
def test_historical_large_result_with_later_run(tmp_path: Path, remote: bool) -> None:
    # The direct result fits RPC's message limit, unlike the larger projection
    # that repeats this raw model output in a transcript event.
    raw = json.dumps({"value": "🧪" * 100_000}, ensure_ascii=False)
    with loopback_server([_answer(raw), _answer("later")]) as server, _client(tmp_path, server, remote) as client:

        async def exercise() -> None:
            async with client:
                session = await client.create_session("large")
                first = await session.run("large response")
                assert first.status == "completed" and first.output == raw
                assert isinstance(first.admission, RunAdmission)
                receipt = RunAdmission.from_payload(first.admission.as_payload())
                later = await session.run("later response")
                assert later.status == "completed" and later.output == "later"
                assert later.run_id != first.run_id
                assert (await session.info()).run_id == later.run_id
                historical = await session.attach_run(receipt)
                result = await historical.wait()
                assert result.run_id == first.run_id and result.admission == receipt
                assert result.revision_id == first.revision_id
                assert result.status == "completed" and result.output == raw

        asyncio.run(exercise())
        assert len(server.requests) == 2
