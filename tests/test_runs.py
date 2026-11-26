"""机上补印趟单测试。

覆盖：
- 最少换版（含机上当前版相同/不同、首趟版号选择、预计总换版次数）；
- 同版分趟（空白纸反面等正面确认、连续两趟同版不算换版）；
- 算单期间领纸（取锁后按新状态重算）；
- 每批至多一趟待确认、待印版号至多 6 个、同请求号重放、
  凭单号确认、重复确认只记一次、重启后仍可确认、签发失败不留单。
"""
from __future__ import annotations

import socket
import threading
import time

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from app import main as main_module
from app.main import create_app


def _sig(no, front, back):
    return {"signature_no": no, "front_plate": front, "back_plate": back}


def _sheet(no, plate=None):
    return {"sheet_no": no, "printed_plate": plate}


def _open_batch(client, signatures, sheets):
    resp = client.post("/batches", json={"signatures": signatures, "sheets": sheets})
    assert resp.status_code == 201, resp.text
    return resp.json()["batch_id"]


def _claim(client, batch_id, signature_no, sheet_no):
    return client.post(
        f"/batches/{batch_id}/claims",
        json={"signature_no": signature_no, "sheet_no": sheet_no},
    )


def _issue(client, batch_id, request_no, current_plate):
    return client.post(
        f"/batches/{batch_id}/runs",
        json={"request_no": request_no, "current_plate": current_plate},
    )


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "test.db"))
    with TestClient(app) as c:
        yield c


# ---------- 最少换版 ----------


def test_min_plate_changes_first_run_and_total(client):
    # 三张单面纸，待印版号 A/B/C，机上当前是 A
    bid = _open_batch(
        client,
        [_sig("S1", "A", "X"), _sig("S2", "Y", "B"), _sig("S3", "C", "Z")],
        [_sheet("P1", "X"), _sheet("P2", "Y"), _sheet("P3", "Z")],
    )
    assert _claim(client, bid, "S1", "P1").status_code == 200  # 补正面 A
    assert _claim(client, bid, "S2", "P2").status_code == 200  # 补反面 B
    assert _claim(client, bid, "S3", "P3").status_code == 200  # 补正面 C

    run = _issue(client, bid, "REQ-1", "A").json()
    assert run["plate"] == "A"  # 机上已是 A，首趟不换版
    assert run["total_plate_changes"] == 2  # A→B→C 共 2 次换版
    assert run["status"] == "pending" and run["replayed"] is False
    assert [(f["sheet_no"], f["side"], f["plate"]) for f in run["faces"]] == [
        ("P1", "正面", "A")
    ]
    assert run["sheet_no"] == "P1"


def test_min_plate_changes_when_press_plate_differs(client):
    bid = _open_batch(
        client,
        [_sig("S1", "A", "X"), _sig("S2", "Y", "B")],
        [_sheet("P1", "X"), _sheet("P2", "Y")],
    )
    _claim(client, bid, "S1", "P1")
    _claim(client, bid, "S2", "P2")
    # 机上当前版 Z 与任何待印版都不同：第一趟必然换版，总换版 2 次
    run = _issue(client, bid, "REQ-1", "Z").json()
    assert run["total_plate_changes"] == 2
    assert run["plate"] in {"A", "B"}  # 版号序最小的最优选择
    assert run["press_plate"] == "Z"


def test_one_run_groups_all_available_faces_of_same_plate(client):
    # 两张纸都待印版号 A，应同一趟印完
    bid = _open_batch(
        client,
        [_sig("S1", "A", "X"), _sig("S2", "A", "Y")],
        [_sheet("P1", "X"), _sheet("P2", "Y")],
    )
    _claim(client, bid, "S1", "P1")
    _claim(client, bid, "S2", "P2")
    run = _issue(client, bid, "REQ-1", "A").json()
    assert run["plate"] == "A"
    assert run["total_plate_changes"] == 0
    assert sorted(f["sheet_no"] for f in run["faces"]) == ["P1", "P2"]
    assert run["sheet_no"] is None  # 多纸同趟时不单列纸号


# ---------- 同版分趟：空白纸反面约束 + 连续同版不算换版 ----------


def test_blank_sheet_back_waits_for_front_and_same_plate_runs(client):
    # 空白纸 P1：正面、反面都是版号 A（正反面同版）；另有 P2 待印 B
    bid = _open_batch(
        client,
        [_sig("S1", "A", "A"), _sig("S2", "Y", "B")],
        [_sheet("P1"), _sheet("P2", "Y")],
    )
    _claim(client, bid, "S1", "P1")
    _claim(client, bid, "S2", "P2")

    first = _issue(client, bid, "REQ-1", "A").json()
    # 第一趟只能印 P1 正面 A；P1 反面 A 被正面完工约束挡住
    assert [(f["sheet_no"], f["side"]) for f in first["faces"]] == [("P1", "正面")]
    # 最优序列 A（正面）→ A（反面）→ B：连续同版不换版，只在 A→B 换 1 次
    assert first["total_plate_changes"] == 1

    # 正面未确认前不能领下一趟（每批至多一趟待确认）
    blocked = _issue(client, bid, "REQ-2", "A")
    assert blocked.status_code == 409 and "待确认" in blocked.json()["detail"]

    confirm = client.post(f"/runs/{first['run_id']}/confirm")
    assert confirm.status_code == 200 and confirm.json()["already_confirmed"] is False

    # 正面完工，反面 A 解锁：第二趟还是 A（连续同版，不算换版）
    second = _issue(client, bid, "REQ-2", "A").json()
    assert second["plate"] == "A"
    assert [(f["sheet_no"], f["side"]) for f in second["faces"]] == [("P1", "反面")]
    assert second["total_plate_changes"] == 1  # 只剩 A→B 一次
    client.post(f"/runs/{second['run_id']}/confirm")

    third = _issue(client, bid, "REQ-3", "A").json()
    assert third["plate"] == "B"
    assert third["total_plate_changes"] == 1
    client.post(f"/runs/{third['run_id']}/confirm")

    # 全部印完，再领应 409 且不落单
    empty = _issue(client, bid, "REQ-4", "A")
    assert empty.status_code == 409 and "没有待印面" in empty.json()["detail"]
    runs = client.get(f"/batches/{bid}/runs").json()["runs"]
    assert [r["request_no"] for r in runs] == ["REQ-1", "REQ-2", "REQ-3"]


def test_blocked_back_does_not_block_other_sheets_same_plate(client):
    # P1 空白：正面 A、反面 B（反面被挡）；P2 单面补印 B（随时可印）
    bid = _open_batch(
        client,
        [_sig("S1", "A", "B"), _sig("S2", "X", "B")],
        [_sheet("P1"), _sheet("P2", "X")],
    )
    _claim(client, bid, "S1", "P1")
    _claim(client, bid, "S2", "P2")
    first = _issue(client, bid, "REQ-1", "A").json()
    assert first["plate"] == "A" and [f["sheet_no"] for f in first["faces"]] == ["P1"]
    client.post(f"/runs/{first['run_id']}/confirm")
    # P1 反面解锁后与 P2 的 B 面同一趟印完
    second = _issue(client, bid, "REQ-2", "A").json()
    assert second["plate"] == "B"
    assert sorted(f["sheet_no"] for f in second["faces"]) == ["P1", "P2"]


# ---------- 请求号重放与确认幂等 ----------


def test_same_request_no_replays_original_run(client):
    bid = _open_batch(client, [_sig("S1", "A", "X")], [_sheet("P1", "X")])
    _claim(client, bid, "S1", "P1")
    first = _issue(client, bid, "REQ-1", "A").json()
    again = _issue(client, bid, "REQ-1", "Z").json()  # 版号变了也取回原单
    assert again["replayed"] is True
    assert again["run_id"] == first["run_id"]
    assert again["faces"] == first["faces"]
    assert again["press_plate"] == "A"  # 原单保留签发时的机上版号
    assert len(client.get(f"/batches/{bid}/runs").json()["runs"]) == 1


def test_replay_works_after_confirmation_too(client):
    bid = _open_batch(client, [_sig("S1", "A", "X")], [_sheet("P1", "X")])
    _claim(client, bid, "S1", "P1")
    run = _issue(client, bid, "REQ-1", "A").json()
    client.post(f"/runs/{run['run_id']}/confirm")
    again = _issue(client, bid, "REQ-1", "A").json()
    assert again["replayed"] is True and again["status"] == "confirmed"


def test_duplicate_confirm_recorded_once(client):
    bid = _open_batch(client, [_sig("S1", "A", "X")], [_sheet("P1", "X")])
    _claim(client, bid, "S1", "P1")
    run_id = _issue(client, bid, "REQ-1", "A").json()["run_id"]
    c1 = client.post(f"/runs/{run_id}/confirm").json()
    c2 = client.post(f"/runs/{run_id}/confirm").json()
    c3 = client.post(f"/runs/{run_id}/confirm").json()
    assert c1["already_confirmed"] is False
    assert c2["already_confirmed"] is True and c3["already_confirmed"] is True
    assert c2["confirmed_at"] == c1["confirmed_at"]  # 确认时间不被覆盖
    fetched = client.get(f"/runs/{run_id}").json()
    assert fetched["status"] == "confirmed"


# ---------- 6 个待印版号上限 ----------


def test_more_than_six_pending_plates_rejected(client):
    sigs = [_sig(f"S{i}", f"P{i}", f"Q{i}") for i in range(7)]
    # 每张纸已印 Q_i → 补正面 P_i，共 7 个不同待印版号
    sheets = [_sheet(f"Sh{i}", f"Q{i}") for i in range(7)]
    bid = _open_batch(client, sigs, sheets)
    for i in range(7):
        _claim(client, bid, f"S{i}", f"Sh{i}")
    resp = _issue(client, bid, "REQ-1", "P0")
    assert resp.status_code == 409 and "上限" in resp.json()["detail"]
    # 被拒不留单；同请求号随后（状态不变）仍是同样的 409
    assert _issue(client, bid, "REQ-1", "P0").status_code == 409
    assert client.get(f"/batches/{bid}/runs").json()["runs"] == []


def test_six_pending_plates_allowed(client):
    sigs = [_sig(f"S{i}", f"P{i}", f"Q{i}") for i in range(6)]
    sheets = [_sheet(f"Sh{i}", f"Q{i}") for i in range(6)]
    bid = _open_batch(client, sigs, sheets)
    for i in range(6):
        _claim(client, bid, f"S{i}", f"Sh{i}")
    resp = _issue(client, bid, "REQ-1", "P0")
    assert resp.status_code == 201, resp.text


# ---------- 算单期间有新领纸：按新状态重算 ----------


@pytest.fixture()
def live_server(tmp_path, monkeypatch):
    """在后台线程跑真实 uvicorn，并用规划钩子模拟“算单期间”的时间窗。"""
    monkeypatch.setattr(main_module, "PLANNING_DELAY_SECONDS", 0.5)
    app = create_app(str(tmp_path / "live.db"))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(250):
        if server.started:
            break
        time.sleep(0.02)
    else:
        pytest.fail("服务未启动")
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=10) as c:
        yield c
    server.should_exit = True
    thread.join(timeout=10)


def test_run_recomputed_when_claim_arrives_during_planning(live_server):
    client = live_server
    # P1 已领待印 A；P2 尚未领，领走后待印 B
    bid = _open_batch(
        client,
        [_sig("S1", "A", "X"), _sig("S2", "Y", "B")],
        [_sheet("P1", "X"), _sheet("P2", "Y")],
    )
    assert _claim(client, bid, "S1", "P1").status_code == 200

    def issue():
        return _issue(client, bid, "REQ-1", "A")

    t = threading.Thread(target=issue)
    t.start()
    time.sleep(0.2)  # 等请求进入规划窗口（取写锁前的延迟）
    # 算单等待期间发生新领纸：P2 待印 B
    claim_resp = _claim(client, bid, "S2", "P2")
    assert claim_resp.status_code == 200
    t.join()

    # 趟单端点在取锁后才读取状态，因此按包含 P2 的新状态重算
    runs = client.get(f"/batches/{bid}/runs").json()["runs"]
    assert len(runs) == 1
    run = runs[0]
    assert run["plate"] == "A"
    # 新状态下序列为 A→B，预计总换版 1 次；旧状态（只有 A）本应为 0
    assert run["total_plate_changes"] == 1
    assert [f["sheet_no"] for f in run["faces"]] == ["P1"]


def test_run_rejects_unknown_batch_and_empty_request(client):
    assert _issue(client, 999, "REQ-1", "A").status_code == 404
    bid = _open_batch(client, [_sig("S1", "A", "X")], [_sheet("P1", "X")])
    # 还没有任何领纸 → 没有待印面
    resp = _issue(client, bid, "REQ-1", "A")
    assert resp.status_code == 409 and "没有待印面" in resp.json()["detail"]
    assert client.get(f"/batches/{bid}/runs").json()["runs"] == []
    # 请求号/版号为空串 → 422
    bad = client.post(
        f"/batches/{bid}/runs", json={"request_no": "  ", "current_plate": "A"}
    )
    assert bad.status_code == 422


# ---------- 持久化：重启后仍可确认已签发的单 ----------


def test_run_survives_restart_and_can_confirm(tmp_path):
    db_path = str(tmp_path / "persist.db")
    with TestClient(create_app(db_path)) as c1:
        bid = _open_batch(c1, [_sig("S1", "A", "X")], [_sheet("P1", "X")])
        _claim(c1, bid, "S1", "P1")
        run = _issue(c1, bid, "REQ-1", "A").json()
        run_id = run["run_id"]
    # 模拟服务重启：重新建 app，数据库文件不变
    with TestClient(create_app(db_path)) as c2:
        fetched = c2.get(f"/runs/{run_id}").json()
        assert fetched["status"] == "pending"
        assert fetched["request_no"] == "REQ-1"
        confirm = c2.post(f"/runs/{run_id}/confirm").json()
        assert confirm["already_confirmed"] is False
        assert c2.get(f"/runs/{run_id}").json()["status"] == "confirmed"


# ---------- 全流程：多趟把一批纸印完 ----------


def test_full_lifecycle_completes_all_faces(client):
    # 两张空白纸：S1(A/B)、S2(A/C)
    bid = _open_batch(
        client,
        [_sig("S1", "A", "B"), _sig("S2", "A", "C")],
        [_sheet("P1"), _sheet("P2")],
    )
    _claim(client, bid, "S1", "P1")
    _claim(client, bid, "S2", "P2")

    r1 = _issue(client, bid, "R1", "A").json()
    # 第一趟 A：两张空白纸的正面一起印
    assert sorted(f["sheet_no"] for f in r1["faces"]) == ["P1", "P2"]
    client.post(f"/runs/{r1['run_id']}/confirm")

    # 反面解锁：B、C 各一趟（按版号序 B 先），共 2 次换版
    r2 = _issue(client, bid, "R2", "A").json()
    assert r2["plate"] == "B" and [f["sheet_no"] for f in r2["faces"]] == ["P1"]
    client.post(f"/runs/{r2['run_id']}/confirm")
    r3 = _issue(client, bid, "R3", "B").json()
    assert r3["plate"] == "C" and [f["sheet_no"] for f in r3["faces"]] == ["P2"]
    assert r3["total_plate_changes"] == 1  # B→C
    client.post(f"/runs/{r3['run_id']}/confirm")

    assert _issue(client, bid, "R4", "C").status_code == 409
    detail = client.get(f"/batches/{bid}").json()
    assert detail["complete"] is True
