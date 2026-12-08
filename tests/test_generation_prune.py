"""Board generation retention: keep the live, previous and 10-day window; delete the rest whole."""
from __future__ import annotations

import io
import json
from datetime import datetime, timedelta, timezone

import pytest

from pipeline.publication import GENERATIONS_PREFIX, plan_generation_prune, prune_generations
from scripts import publish_r2

NAMES = ("manifest.json", "meta.json", "games_nfl.json", "games_cfb.json")
NEWEST = datetime(2026, 12, 2, 18, 0, tzinfo=timezone.utc)
OTHER_KEYS = (
    "raw/nfl/20261101T000000Z/manifest.json",
    "snapshots/nfl/2026/10/run.json",
    "paper/ledger.json",
    "board/meta.json",
    "board/games_nfl.json",
    "backtest/grid.parquet",
    "legacy/old.json",
    "board/generations/README.txt",
    "board/generations/not-a-generation/meta.json",
)


def gen(n: int) -> str:
    return f"{n:064x}"


class FakeS3:
    def __init__(self, page_size: int = 7):
        self.objects: dict[str, tuple[bytes, datetime]] = {}
        self.page_size = page_size
        self.delete_calls: list[list[str]] = []
        self.fail_list = False
        self.missing_meta = False

    def add_generation(self, generation: str, when: datetime) -> None:
        for i, name in enumerate(NAMES):
            # Objects of one generation land a few seconds apart.
            self.objects[f"{GENERATIONS_PREFIX}{generation}/{name}"] = (b"{}", when - timedelta(seconds=i))

    def point_meta(self, generation: str | None, body: bytes | None = None) -> None:
        if body is None:
            body = json.dumps({"run_id": "r", "publication": {"generation": generation}}).encode()
        self.objects["board/meta.json"] = (body, NEWEST)

    def get_object(self, Bucket, Key):
        if self.missing_meta or Key not in self.objects:
            raise KeyError(Key)
        return {"Body": io.BytesIO(self.objects[Key][0])}

    def list_objects_v2(self, Bucket, Prefix, ContinuationToken=None):
        if self.fail_list:
            raise ConnectionError("listing down")
        keys = sorted(k for k in self.objects if k.startswith(Prefix))
        start = int(ContinuationToken or 0)
        page = keys[start:start + self.page_size]
        out = {"Contents": [{"Key": k, "LastModified": self.objects[k][1]} for k in page],
               "IsTruncated": start + self.page_size < len(keys)}
        if out["IsTruncated"]:
            out["NextContinuationToken"] = str(start + self.page_size)
        return out

    def delete_objects(self, Bucket, Delete):
        keys = [item["Key"] for item in Delete["Objects"]]
        assert len(keys) <= 1000
        self.delete_calls.append(keys)
        for key in keys:
            self.objects.pop(key, None)
        return {}

    def generations(self) -> set[str]:
        return {k[len(GENERATIONS_PREFIX):].split("/", 1)[0] for k in self.objects
                if k.startswith(GENERATIONS_PREFIX) and len(k[len(GENERATIONS_PREFIX):].split("/", 1)[0]) == 64}


def bucket_with(days_back: list[float], pointed_index: int = 0) -> tuple[FakeS3, list[str]]:
    """Generation i published ``days_back[i]`` days before NEWEST."""
    s3 = FakeS3()
    ids = [gen(i + 1) for i in range(len(days_back))]
    for generation, back in zip(ids, days_back):
        s3.add_generation(generation, NEWEST - timedelta(days=back))
    for key in OTHER_KEYS:
        s3.objects.setdefault(key, (b"x", NEWEST - timedelta(days=400)))
    s3.point_meta(ids[pointed_index])
    return s3, ids


def test_keeps_pointed_previous_and_ten_day_window_and_deletes_older_whole():
    # 0 = newest (pointed), 1..3 inside 10 days, 4 = 10.5 days, 5..6 far older.
    s3, ids = bucket_with([0, 1, 5, 9.9, 10.5, 30, 60])
    before = dict(s3.objects)
    result = prune_generations(s3, "football-board", log=lambda _m: None)
    assert result["status"] == "pruned"
    assert s3.generations() == set(ids[:4])
    assert set(result["delete"]) == set(ids[4:])
    deleted = set(before) - set(s3.objects)
    assert deleted == {f"{GENERATIONS_PREFIX}{g}/{n}" for g in ids[4:] for n in NAMES}
    assert result["deleted"] == len(deleted)
    for key in OTHER_KEYS:
        assert key in s3.objects


def test_window_counts_from_newest_generation_not_today():
    # Everything is months older than "now", but the window is anchored on the newest publish.
    s3, ids = bucket_with([0, 2, 9, 11])
    prune_generations(s3, "b", log=lambda _m: None)
    assert s3.generations() == set(ids[:3])


def test_previous_generation_kept_even_when_outside_window():
    # Pointed is the newest; its predecessor is 20 days older.
    s3, ids = bucket_with([0, 20, 40])
    prune_generations(s3, "b", log=lambda _m: None)
    assert s3.generations() == {ids[0], ids[1]}


def test_rollback_pointer_keeps_its_predecessor_and_window_from_newest():
    # meta rolled back to a 30-day-old generation; keep it, its predecessor and the window.
    s3, ids = bucket_with([0, 3, 30, 35, 50], pointed_index=2)
    prune_generations(s3, "b", log=lambda _m: None)
    assert s3.generations() == {ids[0], ids[1], ids[2], ids[3]}


def test_pre_run_generation_is_also_kept():
    s3, ids = bucket_with([0, 20, 40, 60])
    prune_generations(s3, "b", keep_also=[ids[3], gen(999)], log=lambda _m: None)
    assert s3.generations() == {ids[0], ids[1], ids[3]}


def test_deletes_in_chunks_of_1000():
    s3, ids = bucket_with([0, 1] + [20 + i for i in range(300)])
    s3.page_size = 1000
    result = prune_generations(s3, "b", log=lambda _m: None)
    assert result["deleted"] == 300 * len(NAMES)
    assert [len(c) for c in s3.delete_calls] == [1000, 200]
    assert s3.generations() == {ids[0], ids[1]}


@pytest.mark.parametrize("breakage", ["missing", "garbage", "no-publication", "bad-id", "absent-generation"])
def test_deletes_nothing_when_meta_unreadable_or_pointed_generation_missing(breakage):
    s3, ids = bucket_with([0, 20, 40])
    if breakage == "missing":
        s3.missing_meta = True
    elif breakage == "garbage":
        s3.point_meta(None, body=b"{not json")
    elif breakage == "no-publication":
        s3.point_meta(None, body=b'{"run_id":"r"}')
    elif breakage == "bad-id":
        s3.point_meta("abc")
    else:
        s3.point_meta(gen(4242))
    before = dict(s3.objects)
    messages: list[str] = []
    result = prune_generations(s3, "b", log=messages.append)
    assert result["status"] == "skipped"
    assert s3.objects == before and not s3.delete_calls
    assert any("skipped" in m for m in messages)


def test_deletes_nothing_when_listing_fails():
    s3, _ = bucket_with([0, 20, 40])
    s3.fail_list = True
    before = dict(s3.objects)
    assert prune_generations(s3, "b", log=lambda _m: None)["status"] == "skipped"
    assert s3.objects == before and not s3.delete_calls


def test_deletes_nothing_when_listing_truncated_without_token():
    s3, _ = bucket_with([0, 20, 40])
    original = s3.list_objects_v2

    def broken(**kwargs):
        page = original(**kwargs)
        page.pop("NextContinuationToken", None)
        return page

    s3.list_objects_v2 = broken
    before = dict(s3.objects)
    assert prune_generations(s3, "b", log=lambda _m: None)["status"] == "skipped"
    assert s3.objects == before


def test_dry_run_deletes_nothing_but_reports_plan():
    s3, ids = bucket_with([0, 1, 20, 40])
    before = dict(s3.objects)
    result = prune_generations(s3, "b", dry_run=True, log=lambda _m: None)
    assert result["status"] == "dry-run"
    assert set(result["delete"]) == {ids[2], ids[3]}
    assert result["objects"] == 2 * len(NAMES)
    assert s3.objects == before and not s3.delete_calls


def test_delete_errors_are_caught_and_reported():
    s3, _ = bucket_with([0, 1, 20, 40])

    def boom(**kwargs):
        raise ConnectionError("delete down")

    s3.delete_objects = boom
    result = prune_generations(s3, "b", log=lambda _m: None)
    assert result["status"] == "error" and result["deleted"] == 0


def test_plan_ignores_keys_outside_generation_layout():
    pointed = gen(1)
    objects = [(f"{GENERATIONS_PREFIX}{pointed}/meta.json", NEWEST),
               (f"{GENERATIONS_PREFIX}{gen(2)}/meta.json", NEWEST - timedelta(days=50)),
               (f"{GENERATIONS_PREFIX}{gen(3)}/meta.json", NEWEST - timedelta(days=60)),
               ("raw/x.json", NEWEST - timedelta(days=90)),
               (f"{GENERATIONS_PREFIX}loose.json", NEWEST - timedelta(days=90))]
    plan = plan_generation_prune(objects, pointed)
    assert plan["keep"] == [gen(2), pointed]
    assert list(plan["delete"]) == [gen(3)]


def test_publisher_prune_phase_never_fails_and_uses_prev_meta(tmp_path, monkeypatch):
    for var in ("CF_ACCOUNT_ID", "CLOUDFLARE_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"):
        monkeypatch.delenv(var, raising=False)
    publish_r2.reset_clients()
    # No S3 keys: skip, exit 0.
    assert publish_r2.prune_phase("b")["status"] == "skipped"
    assert publish_r2.main(["prune"]) == 0
    # The pre-run meta's generation is kept as the rollback target.
    s3, ids = bucket_with([0, 20, 40, 60])
    prev = tmp_path / "prev_meta.json"
    prev.write_text(json.dumps({"publication": {"generation": ids[2]}}), encoding="utf-8")
    result = publish_r2.prune_phase("b", client=s3, prev_meta=prev)
    assert result["status"] == "pruned"
    assert s3.generations() == {ids[0], ids[1], ids[2]}
    # A client that explodes outside the guarded calls still returns, never raises.

    class Exploding:
        def __getattr__(self, name):
            raise RuntimeError("boom")

    assert publish_r2.prune_phase("b", client=Exploding(), prev_meta=prev)["status"] in ("skipped", "error")


def test_dry_run_flag_only_for_prune():
    with pytest.raises(SystemExit):
        publish_r2.main(["meta", "--dry-run"])
