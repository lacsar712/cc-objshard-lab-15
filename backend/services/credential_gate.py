# -*- coding: utf-8 -*-
"""三项齐套聚合门禁。

出站票据只有在同一对象的三道核心凭证全部齐备时才允许签发：
  1. 令牌未齐 —— 分片会话详情里的有效会话令牌（shard_session.session_token）
  2. 摘要未齐 —— ETag链核验队列里核验通过的组合摘要（etag_chain.composite_etag）
  3. 合并未齐 —— 合并完成卡片里已收口的字节流合并记录（merge_complete）

四张页面（分片会话 / ETag链核验 / 合并完成 / 出站签发）统一从本模块取数，
保证同一对象的缺项明细与可签/拒签指示严格一致、绝不并写矛盾标记。
"""
from __future__ import annotations

import threading
from typing import Any

from db import connect

# 三类缺项的固定编码与说明，供四页与拒绝原因共用
REASON_TOKEN = "令牌未齐"
REASON_DIGEST = "摘要未齐"
REASON_MERGE = "合并未齐"
REASON_LABELS = (REASON_TOKEN, REASON_DIGEST, REASON_MERGE)

# 视为凭证已关闭/阻断的状态
CLOSED_STATUS = {"已中止", "已过期", "缺口", "摘要不符", "尺寸越界", "失败"}
# 视为核验通过、记录收口的状态
VERIFIED_STATUS = {"已核对", "已合并", "已完成", "已签发", "待出站"}

# 出站开票互斥锁：进程内串行化“门禁判定 + 主行落库”，杜绝并发双写
SIGN_LOCK = threading.RLock()


def _nonempty(value: Any) -> bool:
    return value is not None and str(value).strip() != ""


def _positive_number(value: Any) -> bool:
    try:
        return float(value) > 0
    except (TypeError, ValueError):
        return False


def _load_chains(conn) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for row in conn.execute("SELECT * FROM etag_chain").fetchall():
        item = dict(row)
        out.setdefault(str(item.get("session_no") or ""), item)
    return out


def _load_merges(conn) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for row in conn.execute("SELECT * FROM merge_complete").fetchall():
        item = dict(row)
        out[str(item.get("chain_no") or "")] = item
    return out


def _token_ok(session: dict[str, Any]) -> tuple[bool, str]:
    token = str(session.get("session_token") or "").strip()
    status = str(session.get("status") or "")
    if not token:
        return False, "有效会话令牌为空"
    if status in CLOSED_STATUS:
        return False, f"会话状态为{status}，令牌已关闭"
    return True, token


def _digest_ok(chain: dict[str, Any] | None) -> tuple[bool, str]:
    if not chain:
        return False, "ETag链核验队列缺少组合摘要记录"
    etag = str(chain.get("composite_etag") or "").strip()
    if not etag:
        return False, "二进制组合摘要为空"
    status = str(chain.get("status") or "")
    if status in CLOSED_STATUS:
        return False, f"组合摘要核验状态为{status}"
    if status not in VERIFIED_STATUS:
        return False, f"组合摘要尚未核验通过（状态：{status or '空白'}）"
    # 组合摘要必须带片数后缀且与登记片数一致，空摘要/假摘要不得算齐套
    if "-" not in etag:
        return False, "组合摘要缺少片数后缀"
    suffix = etag.rsplit("-", 1)[-1]
    try:
        recorded = int(float(chain.get("part_count") or 0))
    except (TypeError, ValueError):
        recorded = -1
    if suffix.isdigit() and int(suffix) != recorded:
        return False, "组合摘要片数后缀与登记片数不一致"
    return True, etag


def _merge_ok(merge: dict[str, Any] | None, chain: dict[str, Any] | None) -> tuple[bool, str]:
    if not merge:
        return False, "字节流合并记录缺失"
    etag = str(merge.get("object_etag") or "").strip()
    if not etag:
        return False, "字节流合并记录的对象摘要为空"
    if not _positive_number(merge.get("merged_bytes")):
        return False, "字节流合并记录的合并字节为空白"
    status = str(merge.get("status") or "")
    if status in CLOSED_STATUS:
        return False, f"合并记录状态为{status}，未收口"
    if status not in VERIFIED_STATUS:
        return False, f"字节流合并尚未收口（状态：{status or '空白'}）"
    if chain and _nonempty(chain.get("composite_etag")) and etag != str(chain.get("composite_etag")).strip():
        return False, "合并对象摘要与组合摘要对不上"
    return True, f"{merge.get('merge_no')}@{int(float(merge.get('merged_bytes') or 0))}B"


def evaluate_object(session: dict[str, Any], chain: dict[str, Any] | None,
                    merge: dict[str, Any] | None) -> dict[str, Any]:
    """对单个对象做三项齐套聚合判定，产出四页共用的统一明细。"""
    sno = str(session.get("session_no") or "")
    token_good, token_detail = _token_ok(session)
    digest_good, digest_detail = _digest_ok(chain)
    merge_good, merge_detail = _merge_ok(merge, chain)

    missing: list[dict[str, str]] = []
    if not token_good:
        missing.append({"code": REASON_TOKEN, "detail": f"{REASON_TOKEN}：会话{sno} {token_detail}"})
    if not digest_good:
        chain_ref = str(chain.get("chain_no")) if chain else "无链号"
        missing.append({"code": REASON_DIGEST, "detail": f"{REASON_DIGEST}：链{chain_ref} {digest_detail}"})
    if not merge_good:
        merge_ref = str(merge.get("merge_no")) if merge else "无合并号"
        missing.append({"code": REASON_MERGE, "detail": f"{REASON_MERGE}：合并{merge_ref} {merge_detail}"})

    ready = token_good and digest_good and merge_good
    return {
        "object_key": str(session.get("object_key") or ""),
        "session_no": sno,
        "chain_no": str(chain.get("chain_no") or "") if chain else "",
        "merge_no": str(merge.get("merge_no") or "") if merge else "",
        "ready": ready,
        # 互斥指示：可签发与拒签阻断严禁同键并写
        "gate_status": "可签发" if ready else "拒签阻断",
        "credentials": {
            REASON_TOKEN: {"ok": token_good, "detail": token_detail},
            REASON_DIGEST: {"ok": digest_good, "detail": digest_detail},
            REASON_MERGE: {"ok": merge_good, "detail": merge_detail},
        },
        "missing": missing,
        "missing_codes": [item["code"] for item in missing],
    }


def gate_bundle(ref: str = "") -> dict[str, Any]:
    """全量对象门禁视图，四张页面与出站账册共用同一数据源。"""
    with connect() as conn:
        sessions = [dict(row) for row in conn.execute("SELECT * FROM shard_session ORDER BY id").fetchall()]
        chains = _load_chains(conn)
        merges = _load_merges(conn)

    objects: list[dict[str, Any]] = []
    for session in sessions:
        sno = str(session.get("session_no") or "")
        chain = chains.get(sno)
        merge = merges.get(str(chain.get("chain_no") or "")) if chain else None
        objects.append(evaluate_object(session, chain, merge))

    if ref:
        key = str(ref).strip()
        objects = [
            item
            for item in objects
            if key in (item["object_key"], item["session_no"], item["chain_no"], item["merge_no"])
            or key in item["object_key"]
        ]

    blocked = [item for item in objects if not item["ready"]]
    signable = [item for item in objects if item["ready"]]
    # 互斥自检：同一对象绝不允许同时点亮两标记
    assert not any(item["ready"] and item["gate_status"] != "可签发" for item in objects)
    return {
        "title": "三项齐套聚合门禁",
        "ref": ref,
        "total": len(objects),
        "blocked_count": len(blocked),
        "signable_count": len(signable),
        "objects": objects,
        "blocked": blocked,
        "signable": signable,
        "reason_labels": list(REASON_LABELS),
    }


def gate_for_merge(merge_no: str) -> dict[str, Any]:
    """按合并号定位对象门禁，供出站签发入口做硬门禁判定。"""
    merge_no = str(merge_no or "").strip()
    bundle = gate_bundle()
    for item in bundle["objects"]:
        if item["merge_no"] == merge_no:
            return item
    # 合并号在合并完成册中根本不存在：三项凭证不可能齐套
    return {
        "object_key": "",
        "session_no": "",
        "chain_no": "",
        "merge_no": merge_no,
        "ready": False,
        "gate_status": "拒签阻断",
        "credentials": {
            REASON_TOKEN: {"ok": False, "detail": "未找到关联会话"},
            REASON_DIGEST: {"ok": False, "detail": "未找到关联组合摘要"},
            REASON_MERGE: {"ok": False, "detail": f"合并号{merge_no}不存在，字节流合并记录缺失"},
        },
        "missing": [
            {"code": REASON_TOKEN, "detail": f"{REASON_TOKEN}：合并号{merge_no} 无关联会话，有效会话令牌缺失"},
            {"code": REASON_DIGEST, "detail": f"{REASON_DIGEST}：合并号{merge_no} 无关联组合摘要"},
            {"code": REASON_MERGE, "detail": f"{REASON_MERGE}：合并号{merge_no} 不存在，字节流合并记录缺失"},
        ],
        "missing_codes": [REASON_TOKEN, REASON_DIGEST, REASON_MERGE],
    }


def reject_text(gate: dict[str, Any]) -> str:
    """把门禁缺项拼成出站账册可直接展示的拒绝原因（区分三类）。"""
    parts = [str(item.get("detail") or "") for item in gate.get("missing", [])]
    return "出站票据拒签｜" + "；".join(p for p in parts if p)
