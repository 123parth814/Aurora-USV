"""SQLite event history, evidence index and retention."""
import os
import time

import pytest

from aurora.db import EventStore
from aurora.evidence import list_evidence, purge_evidence


@pytest.fixture
def store(tmp_path):
    s = EventStore(str(tmp_path / "data" / "aurora.db"))
    yield s
    s.close()


def test_store_persists_and_filters_events(store):
    assert store.available and not store.error
    now = time.time()
    human = store.add_event("detect", "CAM", "normal", "HUMAN DETECTED", 0.91, ts=now - 30)
    gun = store.add_event("gun", "AI", "detection", "POSSIBLE WEAPON AIMED AT THE CAMERA", 0.62, ts=now - 20)
    crit = store.add_event("sonar", "SONAR", "critical", "SONAR CRITICAL: 41 cm", ts=now - 10)
    assert human and gun and crit
    assert store.counts() == {"events": 3, "evidence": 0}

    recent = store.recent_events(limit=10)
    assert [e["description"] for e in recent][0].startswith("SONAR CRITICAL")
    assert recent[0]["severity"] == "critical" and recent[0]["source"] == "SONAR"

    detections = store.recent_events(severity="detection")
    assert len(detections) == 1 and detections[0]["confidence"] == 0.62
    assert detections[0]["meta"] == {}

    assert len(store.recent_events(etype="detect")) == 1
    assert len(store.recent_events(since=now - 25)) == 2
    assert len(store.recent_events(limit=1)) == 1


def test_store_indexes_evidence_and_purges_old_rows(store):
    old = time.time() - 40 * 86400
    store.add_event("detect", "CAM", "normal", "old event", ts=old)
    fresh = store.add_event("detect", "CAM", "normal", "fresh event")
    eid = store.add_evidence("human_detections", "human", "/tmp/human_x.jpg", event_id=fresh, confidence=0.8)
    store.add_evidence("human_detections", "human", "/tmp/human_old.jpg", confidence=0.7, ts=old)
    assert eid
    rows = store.recent_evidence()
    assert rows[0]["category"] == "human_detections" and rows[0]["path"].endswith(".jpg")
    removed = store.purge_older_than(30)
    assert removed == 2                     # one old event + one old evidence row
    left = store.recent_events()
    assert len(left) == 1 and left[0]["description"] == "fresh event"
    assert len(store.recent_evidence()) == 1


def test_unavailable_database_degrades_instead_of_crashing(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    s = EventStore(str(blocker / "aurora.db"))
    assert not s.available and s.error
    assert s.add_event("system", "SYSTEM", "normal", "still logged?") == 0
    assert s.recent_events() == [] and s.counts() == {"events": 0, "evidence": 0}
    assert s.purge_older_than(10) == 0
    s.close()


def test_evidence_files_and_retention(tmp_path):
    for cat in ("human_detections", "firearm_detections", "system_alerts"):
        os.makedirs(tmp_path / cat)
    old = tmp_path / "human_detections" / "human_old.jpg"
    new = tmp_path / "firearm_detections" / "firearm_new.jpg"
    alert = tmp_path / "system_alerts" / "alert_new.json"
    old.write_bytes(b"a" * 2048)
    new.write_bytes(b"b" * 1024)
    alert.write_bytes(b"{}")
    past = time.time() - 10 * 86400
    os.utime(old, (past, past))

    items = list_evidence(str(tmp_path))
    assert len(items) == 3
    assert items[0]["category"] in ("system_alerts", "firearm_detections")

    res = purge_evidence(str(tmp_path), days=5)
    assert res["deleted"] == 1 and res["freed_bytes"] == 2048
    assert not old.exists() and new.exists()

    res = purge_evidence(str(tmp_path), days=0, max_total_mb=0.0005)   # ~524 bytes
    assert res["deleted"] >= 1
    assert sum(i["size"] for i in list_evidence(str(tmp_path))) <= 600
    assert os.path.isdir(tmp_path / "human_detections")
