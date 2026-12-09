from pathlib import Path

import pytest

from homewatch.events import EventStore


def test_round_trip_and_paging(tmp_path):
    s = EventStore(tmp_path)
    a = s.add("person", "depth", {"area": 5}, b"\xff\xd8jpg")
    b = s.add("voice", "audio")
    assert a["has_snapshot"] and not b["has_snapshot"]
    got = s.list()
    assert [e["id"] for e in got] == [b["id"], a["id"]]
    assert got[1]["detail"] == {"area": 5} and got[1]["ts"].endswith("+00:00")
    assert [e["id"] for e in s.list(limit=1, before=b["id"])] == [a["id"]]
    assert s.snapshot_path(a["id"]).read_bytes() == b"\xff\xd8jpg"
    assert s.snapshot_path(b["id"]) is None and s.snapshot_path(999) is None


def test_prune_removes_rows_and_files(tmp_path):
    s = EventStore(tmp_path)
    ids = [s.add("person", "rgb", jpeg=b"x", keep=2)["id"] for _ in range(4)]
    assert [e["id"] for e in s.list()] == ids[:1:-1]
    assert len(list(s.captures.iterdir())) == 2
    assert s.snapshot_path(ids[0]) is None


def test_no_path_traversal(tmp_path):
    s = EventStore(tmp_path)
    s.add("person", "rgb", jpeg=b"x")
    s._db.execute("UPDATE events SET snapshot = '../events.db'")
    # ids are ints; a bad id string never reaches the filesystem
    assert s.snapshot_path("../events.db") is None
    names = {p.name for p in s.captures.iterdir()}
    assert all(n.endswith(".jpg") and len(n) == 36 for n in names)


def test_generated_names_unique(tmp_path):
    s = EventStore(tmp_path)
    for _ in range(5):
        s.add("person", "rgb", jpeg=b"x")
    assert len(list(s.captures.iterdir())) == 5


@pytest.mark.parametrize("name", ["../events.db", "not-a-hash.jpg", "a" * 32 + ".png"])
def test_snapshot_rejects_invalid_database_filename(tmp_path, name):
    s = EventStore(tmp_path)
    event = s.add("person", "rgb", jpeg=b"x")
    s._db.execute("UPDATE events SET snapshot = ? WHERE id = ?", (name, event["id"]))
    assert s.snapshot_path(event["id"]) is None


def test_add_unlinks_snapshot_when_database_insert_fails(tmp_path, monkeypatch):
    s = EventStore(tmp_path)
    monkeypatch.setattr(s, "_insert", lambda *args: (_ for _ in ()).throw(RuntimeError("db")))
    with pytest.raises(RuntimeError, match="db"):
        s.add("person", "rgb", jpeg=b"x")
    assert list(s.captures.iterdir()) == []


def test_prune_file_error_does_not_fail_committed_add(tmp_path, monkeypatch, caplog):
    s = EventStore(tmp_path)
    old = s.add("person", "rgb", jpeg=b"old")
    old_path = s.snapshot_path(old["id"])
    real_unlink = Path.unlink

    def fail_old_snapshot(path, *args, **kwargs):
        if path == old_path:
            raise PermissionError("snapshot busy")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_old_snapshot)
    event = s.add("person", "rgb", jpeg=b"new", keep=1)

    events = s.list()
    assert events == [event]
    assert s.snapshot_path(event["id"]).read_bytes() == b"new"
    assert old_path.name in caplog.text
    assert str(old_path.parent) not in caplog.text


def test_startup_sweeps_orphan_snapshots(tmp_path):
    captures = tmp_path / "captures"
    captures.mkdir()
    orphan = captures / ("a" * 32 + ".jpg")
    unrelated = captures / "keep.txt"
    orphan.write_bytes(b"x")
    unrelated.write_bytes(b"x")
    EventStore(tmp_path).close()
    assert not orphan.exists() and unrelated.exists()
