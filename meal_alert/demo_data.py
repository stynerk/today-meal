"""Regenerate the two additional synthetic replay records for the homepage."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .demo_web import WEB
from .domain import MealEvent
from .export_traces import SCHEDULED_AT, reviewed_fixture, trace_entry
from .replay import CORRECTION_SAMPLE, SAMPLE, run_replay
from .state import Store

SCENARIOS = {"alternate": SAMPLE, "correction-once": CORRECTION_SAMPLE}


async def replay_record(scenario: str, sample: Path) -> dict[str, Any]:
    event = MealEvent.matching(SCHEDULED_AT)
    if event is None:
        raise ValueError("홈페이지 재생 시각이 유효하지 않습니다.")
    with TemporaryDirectory(prefix="meal-demo-") as directory:
        path = Path(directory)
        household = path / "synthetic-household.json"
        household.write_text(
            json.dumps(reviewed_fixture(sample), ensure_ascii=False), encoding="utf-8"
        )
        store = Store(path / "replay.sqlite3")
        if await run_replay(
            event, scenario, store, household=household, emit=lambda _: None
        ):
            raise ValueError(f"{scenario} 사례 재생이 실패했습니다.")
        return {
            "case": scenario,
            "source": "synthetic-replay",
            "discord": "simulated",
            "model": "synthetic-response",
            "trace": [trace_entry(row) for row in store.audit()],
        }


async def main() -> None:
    for scenario, sample in SCENARIOS.items():
        record = await replay_record(scenario, sample)
        (WEB / f"{scenario}.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )


if __name__ == "__main__":
    asyncio.run(main())
