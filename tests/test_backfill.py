"""--retry-empty revisits only fragments that were processed and left without cues."""
import asyncio
import fcntl
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from assoc_index import AssocIndex

LONG = "The exhibit label on the east wall was reprinted with the corrected catalogue number."


class Workshop:
    def __init__(self, root):
        self.moments, self.buckets, self.asked, self.productive = {}, {}, [], {"cued:body"}
        for mid, text in [("empty:body", LONG), ("cued:body", LONG), ("cued:fact", LONG),
                          ("short:body", "A short note."), ("bare:fact", LONG)]:
            bid, section = mid.split(":")
            self.moments[mid] = {"moment_id": mid, "bucket_id": bid, "section": section, "text": text}
            self.buckets[bid] = {"id": bid, "content": LONG + " A short note.", "metadata": {}}
        self.index = AssocIndex(
            {"state_dir": str(root)},
            SimpleNamespace(get=self.moments.get, list_all=lambda: list(self.moments.values())),
            SimpleNamespace(get=AsyncMock(side_effect=self.buckets.get),
                            list_all=AsyncMock(side_effect=lambda **kw: list(self.buckets.values()))),
            SimpleNamespace(), None, None)
        self.index._generate_cues = self.generate
        assert asyncio.run(self.index.rebuild(10))["indexed"] == 5
        self.asked.clear()

    async def generate(self, moment):
        self.asked.append(moment["moment_id"])
        if moment["moment_id"] not in self.productive:
            return []
        return [{"cue_text": "east wall label", "quote": "exhibit label", "cue_type": "detail"}]

    def dump(self):
        with self.index._connect() as db:
            return [list(map(tuple, db.execute(f"SELECT * FROM {t} ORDER BY rowid")))
                    for t in ("assoc_cues", "assoc_state")]

    def retry(self, limit=10, buckets=(), plan_only=False):
        from backfill import retry_empty
        return asyncio.run(retry_empty(self.index, limit, list(buckets), plan_only))


@pytest.fixture
def workshop(tmp_path):
    return Workshop(tmp_path)


def test_retries_only_emptied_fragments(workshop):
    workshop.productive |= {"empty:body", "bare:fact"}
    report = workshop.retry()
    assert (report["retry"], report["retry_remaining"], report["indexed"]) == (2, 0, 2)
    assert sorted(workshop.asked) == ["bare:fact", "empty:body"]
    report = workshop.retry()
    assert (report["retry"], report["indexed"], report["complete"]) == (0, 0, True)


def test_limit_and_bucket_bound_what_is_cleared(workshop):
    report = workshop.retry(limit=1)
    assert (report["retry"], report["retry_remaining"]) == (1, 1)
    assert len(workshop.dump()[1]) == 5
    first, = workshop.asked
    workshop.asked.clear()
    workshop.retry(limit=1)
    assert workshop.asked != [first]  # a later small run moves on
    workshop.asked.clear()
    report = workshop.retry(buckets=["bare", "cued"])
    assert (report["retry"], workshop.asked) == (1, ["bare:fact"])


def test_plan_only_and_busy_index_change_nothing(workshop):
    before = workshop.dump()
    assert workshop.retry(limit=1, plan_only=True) == {"retry": 1, "retry_remaining": 1}
    with open(workshop.index.db_path + ".index.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        report = workshop.retry()
    assert (report["busy"], report["retry"], report["retry_remaining"]) == (True, 0, 2)
    assert workshop.dump() == before
    assert workshop.asked == []


def test_retry_empty_rejects_plans():
    script = Path(__file__).resolve().parents[1] / "backfill.py"
    run = subprocess.run([sys.executable, str(script), "unused:factory", "--retry-empty", "--plans"],
                         capture_output=True, text=True)
    assert run.returncode == 2 and "--retry-empty with --plans" in run.stderr
