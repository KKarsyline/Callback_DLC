"""Bound a rebuild using the host's own factory (module:callable returning AssocIndex)."""
import argparse
import asyncio
import fcntl
import importlib
import json
from assoc_plans import refresh_plan_states


async def _emptied(index, selected):
    """(moment_id, bucket_id) of processed, unchanged fragments left without cues, oldest attempt first."""
    rows = await index._moment_source(selected)
    buckets = await index._live_buckets()

    def find():
        with index._connect() as db:
            states = {r["moment_id"]: r for r in db.execute("SELECT * FROM assoc_state")}
            cued = db.execute("SELECT moment_id,bucket_id FROM assoc_cues").fetchall()
        moments, events = {r[0] for r in cued}, {r[1] for r in cued}
        found = []
        for m in rows():
            mid, bid = m["moment_id"], m.get("bucket_id")
            state, bucket = states.get(mid), buckets.get(bid)
            if (not state or mid in moments or (selected and bid not in selected)
                    or (m.get("section") != "body" and bid in events)
                    or len(str(m.get("text") or "").strip()) < 35):
                continue
            if bucket and index._eligible(m, bucket) and index._snapshot(m, bucket) == state["evidence_version"]:
                found.append((state["indexed_at"], mid, bid))
        return [(mid, bid) for _, mid, bid in sorted(found)]

    return await asyncio.to_thread(find)


async def retry_empty(index, limit, buckets, plan_only=False):
    """Forget the processed mark of at most limit emptied fragments, then rebuild their buckets."""
    selected, busy = set(buckets), False
    if plan_only:
        found = await _emptied(index, selected)
        chosen = found[:limit]
        return {"retry": len(chosen), "retry_remaining": len(found) - len(chosen)}
    with open(index.db_path + ".index.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            busy = True
        found = await _emptied(index, selected)
        chosen = [] if busy else found[:limit]
        with index._connect() as db:
            db.executemany("DELETE FROM assoc_state WHERE moment_id=?", [(mid,) for mid, _ in chosen])
    result = (await index.rebuild(limit, bucket_ids=sorted({bid for _, bid in chosen})) if chosen else
              {"scanned": 0, "indexed": 0, "unchanged": 0, "ineligible": 0, "failed": 0,
               "stale_removed": 0, "complete": not found, **({"busy": True} if busy else {})})
    return {**result, "retry": len(chosen), "retry_remaining": len(found) - len(chosen)}


async def run(factory, limit, buckets, plans, retry=False, plan_only=False):
    module, name = factory.split(":", 1)
    index = getattr(importlib.import_module(module), name)()
    if retry:
        return await retry_empty(index, limit, buckets, plan_only)
    if plans:
        return await refresh_plan_states(index, limit)
    return await index.rebuild(limit, bucket_ids=buckets)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("factory")
    parser.add_argument("--limit", type=int, default=12)
    parser.add_argument("--bucket", action="append", default=[])
    parser.add_argument("--plans", action="store_true")
    parser.add_argument("--plan-only", action="store_true")
    parser.add_argument("--retry-empty", action="store_true")
    args = parser.parse_args()
    if args.limit < 0 or (args.plans and (args.bucket or args.retry_empty)):
        parser.error("negative limit, or bucket filter or --retry-empty with --plans")
    result = ({"limit": args.limit, "mode": "plans" if args.plans else "cues", "buckets": args.bucket}
              if args.plan_only else {})
    if args.retry_empty or not args.plan_only:
        result.update(asyncio.run(run(args.factory, args.limit, args.bucket, args.plans,
                                      args.retry_empty, args.plan_only)))
    print(json.dumps(result))
    raise SystemExit(int(bool(result.get("failed"))))
