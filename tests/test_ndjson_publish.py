# -*- coding: utf-8 -*-
"""POST /api/publish?format=ndjson 的逐场流式清单测试。"""
import json
import threading
import tracemalloc
from datetime import date, timedelta

from app.models import GuidanceEntry, PublishRequest, ScheduleEntry
from app.services import iter_sessions


def base_schedules():
    """朝阳校区 成人英语：12/07-12/13，周一/三/六上课，12/09 停课。"""
    return [
        ScheduleEntry(
            campus="朝阳校区",
            course="成人英语",
            start_date=date(2026, 12, 7),
            end_date=date(2026, 12, 13),
            weekdays=[1, 3, 6],
            suspended_dates=[date(2026, 12, 9)],
        )
    ]


def base_guidance():
    return [
        GuidanceEntry(
            no="G1",
            campus="朝阳校区",
            course="成人英语",
            start_date=date(2026, 12, 7),
            end_date=date(2026, 12, 13),
            instruction="调课后请到 3 号教学楼 302 教室，提前 10 分钟签到。",
        )
    ]


def payload(schedules=None, guidance=None):
    return PublishRequest(
        schedules=base_schedules() if schedules is None else schedules,
        guidance=base_guidance() if guidance is None else guidance,
    ).model_dump(mode="json")


def parse_ndjson(text):
    lines = [ln for ln in text.splitlines() if ln.strip()]
    return [json.loads(ln) for ln in lines]


# ---------------------------------------------------------------------------
# 基本契约：媒体类型、行数、顺序与默认 JSON 一致
# ---------------------------------------------------------------------------
def test_ndjson_happy_path_matches_json_sessions(client):
    r = client.post("/api/publish?format=ndjson", json=payload())
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("application/x-ndjson")
    assert r.headers["x-total-sessions"] == "2"
    assert r.headers["x-active-version"] == "1"

    rows = parse_ndjson(r.text)
    assert [row["date"] for row in rows] == ["2026-12-07", "2026-12-12"]
    assert [row["seq"] for row in rows] == [1, 2]
    assert all(row["total"] == 2 for row in rows)
    assert all(row["guidance_no"] == "G1" for row in rows)
    assert all("302" in row["instruction"] for row in rows)
    # 每行都能独立解析，且字段完整
    assert set(rows[0]) == {
        "seq", "total", "campus", "course", "date",
        "guidance_no", "instruction",
    }

    # 与默认 JSON 的场次总数和顺序完全一致
    rj = client.post("/api/publish", json=payload())
    js = rj.json()
    assert js["total_sessions"] == 2
    assert [s["date"] for s in js["sessions"]] == [row["date"] for row in rows]
    assert [
        (s["campus"], s["course"], s["date"]) for s in js["sessions"]
    ] == [(row["campus"], row["course"], row["date"]) for row in rows]


def test_ndjson_streaming_chunk_order(client):
    """用 stream() 验证服务端是逐块下发而不是整包返回。"""
    with client.stream("POST", "/api/publish?format=ndjson", json=payload()) as resp:
        assert resp.status_code == 200
        chunks = []
        for chunk in resp.iter_lines():
            if chunk:
                chunks.append(json.loads(chunk))
    assert [c["seq"] for c in chunks] == [1, 2]


def test_default_json_call_unchanged(client):
    r = client.post("/api/publish", json=payload())
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/json")
    body = r.json()
    assert body["status"] == "published" and body["applied"] is True
    assert body["total_sessions"] == 2


def test_invalid_format_rejected(client):
    r = client.post("/api/publish?format=xml", json=payload())
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# 核对失败 / 写入失败：照常报错，原版保留
# ---------------------------------------------------------------------------
def test_ndjson_check_failure_returns_json_422_and_keeps_original(client):
    # 先发布一套有效数据（默认 JSON）
    assert client.post("/api/publish", json=payload()).status_code == 200

    bad_guidance = [
        GuidanceEntry(
            no="Z1",
            campus="朝阳校区",
            course="成人英语",
            start_date=date(2026, 12, 7),
            end_date=date(2026, 12, 7),
            instruction="只覆盖周一",
        )
    ]
    r = client.post(
        "/api/publish?format=ndjson", json=payload(guidance=bad_guidance)
    )
    # 流尚未开始，错误是普通 JSON
    assert r.status_code == 422
    assert r.headers["content-type"].startswith("application/json")
    detail = r.json()["detail"]
    assert detail["code"] == "guidance_missed"
    assert detail["problem"]["date"] == "2026-12-12"

    # 版本不变、原版仍可查
    assert client.get("/health").json()["active_version"] == 1
    g = client.get(
        "/api/guidance",
        params={"campus": "朝阳校区", "course": "成人英语", "date": "2026-12-12"},
    )
    assert g.status_code == 200 and g.json()["guidance_no"] == "G1"


def test_ndjson_structural_error_before_write(client):
    r = client.post(
        "/api/publish?format=ndjson",
        json={"schedules": [], "guidance": []},
    )
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "empty_schedules"
    assert client.get("/health").json()["active_version"] == 0


def test_ndjson_write_failure_rolls_back_and_keeps_original(client, monkeypatch):
    # 先有一套生效数据
    assert client.post("/api/publish?format=ndjson", json=payload()).status_code == 200
    assert client.get("/health").json()["active_version"] == 1

    from app import database

    def boom(*args, **kwargs):
        raise RuntimeError("disk full simulated")

    monkeypatch.setattr(database, "replace_active_set", boom)

    r = client.post("/api/publish?format=ndjson", json=payload())
    assert r.status_code == 500
    # 原版继续可用
    assert client.get("/health").json()["active_version"] == 1
    g = client.get(
        "/api/guidance",
        params={"campus": "朝阳校区", "course": "成人英语", "date": "2026-12-07"},
    )
    assert g.status_code == 200 and g.json()["guidance_no"] == "G1"


# ---------------------------------------------------------------------------
# 发送期间再次发布：本次流仍按提交时的快照发送
# ---------------------------------------------------------------------------
def test_ndjson_snapshot_isolated_from_concurrent_republish(client):
    """发送期间别人发布新课表：本次流仍按提交时的快照发送剩余场次。

    TestClient 只有一个事件循环线程，外层流式读取会占满它，无法在同进程
    嵌套第二个 HTTP 请求；这里在流到第一场时，由工作线程对同一个 SQLite
    做一次真实的整组替换（等价于另一连接上的并发发布），验证流内容不受
    生效库切换影响。
    """
    from app import database

    haidian_req = PublishRequest(
        schedules=[
            ScheduleEntry(
                campus="海淀校区",
                course="书法",
                start_date=date(2026, 12, 7),
                end_date=date(2026, 12, 13),
                weekdays=[2],
            )
        ],
        guidance=[
            GuidanceEntry(
                no="H1",
                campus="海淀校区",
                course="书法",
                start_date=date(2026, 12, 8),
                end_date=date(2026, 12, 8),
                instruction="书法课改到艺术中心 2 层。",
            )
        ],
    )
    replace_error = {}

    def concurrent_republish():
        # 与 /api/publish 写入路径完全相同的事务化整组替换，仅在另一线程执行
        try:
            database.replace_active_set(
                haidian_req.schedules, haidian_req.guidance
            )
        except BaseException as exc:  # noqa: BLE001
            replace_error["error"] = repr(exc)

    with client.stream(
        "POST", "/api/publish?format=ndjson", json=payload()
    ) as resp:
        assert resp.status_code == 200
        seen = []
        triggered = False
        for line in resp.iter_lines():
            if not line:
                continue
            row = json.loads(line)
            seen.append(row)
            if row["seq"] == 1 and not triggered:
                triggered = True
                t = threading.Thread(target=concurrent_republish)
                t.start()
                t.join(timeout=10)
                assert not t.is_alive(), "并发替换线程卡死"

    assert replace_error == {}, replace_error

    # 本流剩余场次仍是这次提交的朝阳内容，顺序/总数不变
    assert [r["campus"] for r in seen] == ["朝阳校区", "朝阳校区"]
    assert [r["date"] for r in seen] == ["2026-12-07", "2026-12-12"]
    assert [r["seq"] for r in seen] == [1, 2]

    # 生效库确实已被别人换成海淀（版本 1 -> 2）
    assert client.get("/health").json()["active_version"] == 2
    g = client.get(
        "/api/guidance",
        params={"campus": "海淀校区", "course": "书法", "date": "2026-12-08"},
    )
    assert g.status_code == 200 and g.json()["guidance_no"] == "H1"


# ---------------------------------------------------------------------------
# 大课表：惰性生成器 + 流式内存只随输入表增长
# ---------------------------------------------------------------------------
def _big_payload(n_sessions):
    """构造约 n_sessions 个场次的课表（每天一场，单条长日期段 + 周一到周五）。"""
    days = max(1, n_sessions // 5 + 1)
    start = date(2026, 1, 5)  # 周一
    end = start + timedelta(days=days * 7)
    schedules = [
        ScheduleEntry(
            campus="朝阳校区",
            course="成人英语",
            start_date=start,
            end_date=end,
            weekdays=[1, 2, 3, 4, 5],
        )
    ]
    guidance = [
        GuidanceEntry(
            no="G1",
            campus="朝阳校区",
            course="成人英语",
            start_date=start,
            end_date=end,
            instruction="大课表调课指引。",
        )
    ]
    return PublishRequest(schedules=schedules, guidance=guidance).model_dump(
        mode="json"
    )


def test_iter_sessions_is_lazy_and_ordered():
    p = _big_payload(20)
    schedules = [ScheduleEntry(**s) for s in p["schedules"]]
    gen = iter_sessions(schedules)
    first = next(gen)  # 不展开全部就能取第一场
    assert first[0] == "朝阳校区"
    rest = list(gen)
    days = [d.isoformat() for _, _, d in [first, *rest]]
    assert days == sorted(days)
    # 与 expand_sessions 的去重排序口径一致
    from app.services import expand_sessions

    ordered, problem = expand_sessions(schedules)
    assert problem is None
    assert [s["date"] for s in ordered] == days


def test_ndjson_big_schedule_count_and_order(client):
    p = _big_payload(20000)
    r = client.post("/api/publish?format=ndjson", json=p)
    assert r.status_code == 200
    rows = parse_ndjson(r.text)
    assert r.headers["x-total-sessions"] == str(len(rows))
    assert rows[0]["seq"] == 1 and rows[-1]["seq"] == len(rows)
    keys = [(x["campus"], x["course"], x["date"]) for x in rows]
    assert keys == sorted(keys)

    rj = client.post("/api/publish", json=p)
    assert rj.json()["total_sessions"] == len(rows)


def test_streaming_manifest_memory_scales_with_input_not_sessions():
    """清单生成机制：流式逐场产出不随展开场次数增长，物化整表则线性增长。

    约束对象是服务端清单生成（NDJSON 走 iter_ordered_sessions 逐场产出，
    默认 JSON 走 expand_sessions 物化整表），故直接对比两者，排除 HTTP
    客户端缓冲等无关因素。
    """
    import tracemalloc

    from app.services import expand_sessions, iter_ordered_sessions

    def build(n_sessions):
        p = _big_payload(n_sessions)
        return (
            [ScheduleEntry(**s) for s in p["schedules"]],
            [GuidanceEntry(**g) for g in p["guidance"]],
        )

    material_peaks = []
    stream_peaks = []
    for n in (10000, 40000):
        schedules, guidance = build(n)

        # 流式：逐场消费、不保留，峰值不应随场次数增长
        tracemalloc.start()
        streamed = 0
        for _campus, _course, _day in iter_ordered_sessions(schedules):
            streamed += 1
        _, stream_peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        stream_peaks.append(stream_peak)

        # 物化：整表展开（默认 JSON 的 sessions 构造方式）
        tracemalloc.start()
        ordered, problem = expand_sessions(schedules)
        assert problem is None and len(ordered) == streamed
        _, material_peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        material_peaks.append(material_peak)

    # 物化峰值随行数近似线性翻倍；流式峰值保持在很低的常量水平
    assert material_peaks[1] > material_peaks[0] * 2.5
    assert max(stream_peaks) < material_peaks[0] * 0.1
    # 流式路径自身两次运行峰值几乎不随行数变化
    assert stream_peaks[1] < stream_peaks[0] * 3 + 100_000


def test_ndjson_uses_less_memory_than_full_json(client):
    """端到端冒烟：同样大课表，NDJSON 请求的进程内峰值不高于整包 JSON。"""
    p = _big_payload(30000)

    tracemalloc.start()
    r = client.post("/api/publish?format=ndjson", json=p)
    assert r.status_code == 200
    _, nd_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    nd_rows = len(parse_ndjson(r.text))

    tracemalloc.start()
    rj = client.post("/api/publish", json=p)
    assert rj.status_code == 200
    _, json_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert rj.json()["total_sessions"] == nd_rows
    assert nd_peak <= json_peak
