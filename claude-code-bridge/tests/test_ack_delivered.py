import json, time, sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import bridge as b

def test_interrupt_and_alert(tmp_path, monkeypatch):
    monkeypatch.setattr(b, "WORK", tmp_path)
    (tmp_path / "PROJ-N").mkdir()
    posted, sent, alerts = [], [], []
    monkeypatch.setattr(b, "comment", lambda g, t: posted.append(t))
    monkeypatch.setattr(b, "list_comments", lambda g: [])
    monkeypatch.setattr(b, "tmux_session_exists", lambda n: True)
    monkeypatch.setattr(b, "tmux_send", lambda n, t, press_enter=True: sent.append(t))
    monkeypatch.setattr(b.subprocess, "call", lambda *a, **k: 0)
    monkeypatch.setattr(b.time, "sleep", lambda s: None)
    monkeypatch.setattr(b, "_push_alert", lambda g, w: alerts.append(w))
    b._note_delivery("PROJ-N", ["77"], "do it", "to the live session")
    assert posted[0].startswith("[DELIVERED] Got comment 77")
    b._check_ack_pending("PROJ-N")            # too early
    assert not sent
    st = json.loads((tmp_path / "PROJ-N/ack_pending.json").read_text()); st["ts"] -= 200
    (tmp_path / "PROJ-N/ack_pending.json").write_text(json.dumps(st))
    b._check_ack_pending("PROJ-N")
    assert "TOP PRIORITY" in sent[0] and alerts == ["PROJ-N: no ACK for comment 77"]
    b._check_ack_pending("PROJ-N"); assert len(sent) == 1   # only once
