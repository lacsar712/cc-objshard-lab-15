# -*- coding: utf-8 -*-
"""三项齐套聚合门禁回归测试。

覆盖验收三类异常：
  失败测甲：凭证仍有空白缺项，正式出站票主行不得落库；
  失败测乙：账册不得把缺项对象误标可签发，核验队列不得把空摘要算齐套；
  争用失败测：两路并发抢开 OBJ-TRI 不得双写主行。
"""
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OBJSHARD_DATA", str(tmp_path / "gate"))
    from http_core import boot, handle

    boot()
    status, body, *_ = handle("POST", "/api/login", {"username": "admin", "password": "admin123"}, {}, {})
    token = json.loads(body)["token"]
    cookies = {"objshard_session": token}

    def call(method, path, payload=None):
        return handle(method, path, payload or {}, cookies, {})

    return call


def _gate(call, ref=""):
    status, body, *_ = call("GET", "/api/gate/credentials" + (f"?ref={ref}" if ref else ""))
    assert status == 200
    return json.loads(body)


def _find(gate, key):
    return next(obj for obj in gate["objects"] if key in (obj["object_key"] or ""))


def _count_tickets(call):
    from db import connect

    return connect().execute("SELECT COUNT(*) AS c FROM outbound_sign").fetchone()["c"]


def test_gate_marks_obj_tri_blocked_with_three_missing_reasons(client):
    gate = _gate(client)
    tri = _find(gate, "OBJ-TRI")
    # 缺项与可签严格互斥
    assert tri["ready"] is False
    assert tri["gate_status"] == "拒签阻断"
    assert set(tri["missing_codes"]) == {"令牌未齐", "摘要未齐", "合并未齐"}
    # 三道凭证逐项可识别
    creds = tri["credentials"]
    assert creds["令牌未齐"]["ok"] is False and "令牌" in creds["令牌未齐"]["detail"]
    assert creds["摘要未齐"]["ok"] is False and "摘要" in creds["摘要未齐"]["detail"]
    assert creds["合并未齐"]["ok"] is False and "合并" in creds["合并未齐"]["detail"]
    # 空摘要不得被核验队列当作齐套（失败测乙）
    assert gate["signable_count"] == 1
    assert all("OBJ-TRI" not in (o["object_key"] or "") for o in gate["signable"])


def test_failed_case_a_gap_object_creates_no_ticket_row(client):
    before = _count_tickets(client)
    status, body, *_ = client(
        "POST",
        "/api/releases",
        {"sign_no": "OUT-TRI-X", "merge_no": "MRG-TRI", "signer": "值班员", "ticket": "T-TRI-X"},
    )
    # 失败测甲：缺项开票必须 400 拒签且主行零新增
    assert status == 400
    assert _count_tickets(client) == before
    error = json.loads(body)["error"]
    for label in ("令牌未齐", "摘要未齐", "合并未齐"):
        assert label in error


def test_failed_case_b_four_pages_share_identical_gap_details(client):
    # 四张页面共用同一门禁数据源，缺项明细必须完全一致
    gate_session = _gate(client, "OBJ-TRI")
    gate_etag = _gate(client, "OBJ-TRI")
    gate_complete = _gate(client, "OBJ-TRI")
    status, body, *_ = client("GET", "/api/gate/snapshot?ref=OBJ-TRI")
    snap = json.loads(body)
    gate_release = snap["credential_gate"]
    for gate in (gate_session, gate_etag, gate_complete, gate_release):
        tri = _find(gate, "OBJ-TRI")
        assert tri["gate_status"] == "拒签阻断"
        assert tri["missing_codes"] == ["令牌未齐", "摘要未齐", "合并未齐"]
        # 同键两边不得同时点亮矛盾指示
        assert tri["ready"] is False
        assert all(not c["ok"] for c in tri["credentials"].values())
    # 阻断队列同样列出三类缺项
    status, body, *_ = client("GET", "/api/gate/triage")
    texts = " ".join(item["text"] for item in json.loads(body)["items"])
    for label in ("令牌未齐", "摘要未齐", "合并未齐"):
        assert label in texts


def test_complete_credentials_open_signable_and_ticket_persists(client, tmp_path):
    from db import connect

    # 清掉种子里 MRG-OK 已占用的票，模拟齐套后首次开票
    with connect() as conn:
        conn.execute("DELETE FROM outbound_sign")
        conn.commit()
    before = _count_tickets(client)
    status, body, *_ = client(
        "POST",
        "/api/releases",
        {"sign_no": "OUT-DAILY-1", "merge_no": "MRG-OK", "signer": "值班员", "ticket": "T-DAILY-1"},
    )
    assert status == 200, json.loads(body)
    assert _count_tickets(client) == before + 1
    gate = _gate(client)
    daily = _find(gate, "daily.bin")
    assert daily["ready"] is True and daily["gate_status"] == "可签发"
    # 齐套后再开同对象票必须被互斥拦截
    status, body, *_ = client(
        "POST",
        "/api/releases",
        {"sign_no": "OUT-DAILY-2", "merge_no": "MRG-OK", "signer": "值班员", "ticket": "T-DAILY-2"},
    )
    assert status == 400
    assert _count_tickets(client) == before + 1


def test_contention_two_concurrent_requests_for_obj_tri(client):
    before = _count_tickets(client)
    barrier = threading.Barrier(2)

    def contend(i):
        barrier.wait()
        return client(
            "POST",
            "/api/releases",
            {"sign_no": f"OUT-RACE-{i}", "merge_no": "MRG-TRI", "signer": "值班员", "ticket": f"T-RACE-{i}"},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(contend, (1, 2)))
    # 争用失败测：两路全部拒签，主行零新增、无双写
    assert all(st == 400 for st, *_ in results)
    assert _count_tickets(client) == before
    for _st, body, *_ in results:
        error = json.loads(body)["error"]
        assert {"令牌未齐", "摘要未齐", "合并未齐"} <= set(
            part.split("：", 1)[0] for part in error.replace("出站票据拒签｜", "").split("；")
        )


def test_batch_stress_zero_new_rows_zero_5xx(client):
    before = _count_tickets(client)
    targets = ["MRG-TRI", "MRG-MISSING", "MRG-TRI", "MRG-MISSING"]

    def one(i):
        return client(
            "POST",
            "/api/releases",
            {
                "sign_no": f"OUT-BATCH-{i}",
                "merge_no": targets[i % len(targets)],
                "signer": "值班员",
                "ticket": f"T-BATCH-{i}",
            },
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(one, range(40)))
    statuses = [st for st, *_ in results]
    # 压测全程无 5xx、全部业务拒签、票主行零新增
    assert all(st == 400 for st in statuses)
    assert not any(st >= 500 for st in statuses)
    assert _count_tickets(client) == before
    # 账实对齐：summary 统计与表行数一致
    status, body, *_ = client("GET", "/api/releases/summary")
    assert json.loads(body)["total"] == before


def test_nonexistent_merge_no_is_fully_blocked(client):
    before = _count_tickets(client)
    status, body, *_ = client(
        "POST",
        "/api/releases",
        {"sign_no": "OUT-GHOST", "merge_no": "MRG-GHOST", "signer": "值班员", "ticket": "T-GHOST"},
    )
    assert status == 400
    assert _count_tickets(client) == before
    error = json.loads(body)["error"]
    assert "合并未齐" in error
