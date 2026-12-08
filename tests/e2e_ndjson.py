# -*- coding: utf-8 -*-
"""对运行中的 uvicorn 做 NDJSON 端到端验证（只依赖标准库，含真实断连）。

用法：先启动服务
  APP_DB_PATH=... uvicorn app.main:app --port 8000
再运行：python tests/e2e_ndjson.py
"""
import http.client
import json
import socket
import time
import urllib.parse

BASE_HOST = "127.0.0.1"
BASE_PORT = 8000

GOOD = {
    "schedules": [
        {
            "campus": "朝阳校区", "course": "成人英语",
            "start_date": "2026-12-07", "end_date": "2026-12-13",
            "weekdays": [1, 3, 6],
            "suspended_dates": ["2026-12-09"],
        }
    ],
    "guidance": [
        {
            "no": "G1",
            "campus": "朝阳校区", "course": "成人英语",
            "start_date": "2026-12-07", "end_date": "2026-12-13",
            "instruction": "调课后到 3 号教学楼 302，提前 10 分钟签到。",
        }
    ],
}


def request(method, path, body=None, headers=None, read_all=True):
    conn = http.client.HTTPConnection(BASE_HOST, BASE_PORT, timeout=10)
    conn.request(
        method, path,
        body=json.dumps(body).encode() if body is not None else None,
        headers=headers or {"Content-Type": "application/json"},
    )
    resp = conn.getresponse()
    data = resp.read() if read_all else None
    return conn, resp, data


def show(title, **kw):
    print(f"== {title}")
    for k, v in kw.items():
        print(f"   {k}: {v}")
    print()


# 0. 健康检查 / 初始版本
_, resp, data = request("GET", "/health")
health0 = json.loads(data)
show("初始健康检查", status=resp.status, body=health0)
assert resp.status == 200 and health0["active_version"] == 0

# 1. 默认 JSON 调用照旧
_, resp, data = request("POST", "/api/publish", GOOD)
json_body = json.loads(data)
show("默认 JSON 发布", status=resp.status, content_type=resp.getheader("content-type"),
     total=json_body["total_sessions"], dates=[s["date"] for s in json_body["sessions"]])
assert resp.status == 200
assert resp.getheader("content-type").startswith("application/json")
assert json_body["total_sessions"] == 2
json_dates = [s["date"] for s in json_body["sessions"]]

# 2. NDJSON 发布：媒体类型、逐行可解析、场次与 JSON 完全一致
_, resp, data = request("POST", "/api/publish?format=ndjson", GOOD)
lines = [ln for ln in data.decode().splitlines() if ln.strip()]
rows = [json.loads(ln) for ln in lines]
show(
    "NDJSON 发布",
    status=resp.status,
    content_type=resp.getheader("content-type"),
    x_total=resp.getheader("x-total-sessions"),
    x_version=resp.getheader("x-active-version"),
    rows=rows,
)
assert resp.status == 200
assert resp.getheader("content-type").startswith("application/x-ndjson")
assert resp.getheader("x-total-sessions") == "2"
assert [r["date"] for r in rows] == json_dates  # 顺序与默认 JSON 一致
assert [r["seq"] for r in rows] == [1, 2]
assert all(r["total"] == 2 for r in rows)
assert all(set(r) == {
    "seq", "total", "campus", "course", "date", "guidance_no", "instruction"
} for r in rows)

# 3. 核对失败：NDJSON 也返回普通 JSON 422，且原版保留
missed = json.loads(json.dumps(GOOD))
missed["guidance"][0]["start_date"] = "2026-12-07"
missed["guidance"][0]["end_date"] = "2026-12-07"
missed["guidance"][0]["no"] = "Z1"
_, resp, data = request("POST", "/api/publish?format=ndjson", missed)
err = json.loads(data)
show("NDJSON 核对失败（应 422 JSON，原版保留）",
     status=resp.status, content_type=resp.getheader("content-type"),
     code=err["detail"]["code"], problem_date=err["detail"]["problem"]["date"])
assert resp.status == 422
assert resp.getheader("content-type").startswith("application/json")
assert err["detail"]["code"] == "guidance_missed"
assert err["detail"]["problem"]["date"] == "2026-12-12"

_, resp, data = request("GET", "/health")
assert json.loads(data)["active_version"] == 2  # 两次成功发布，版本 2
q = urllib.parse.urlencode(
    {"campus": "朝阳校区", "course": "成人英语", "date": "2026-12-12"}
)
_, resp, data = request("GET", f"/api/guidance?{q}")
assert resp.status == 200 and json.loads(data)["guidance_no"] == "G1"

# 4. 非法 format
_, resp, data = request("POST", "/api/publish?format=xml", GOOD)
show("非法 format（应 422）", status=resp.status)
assert resp.status == 422

# 5. 发送期间再次发布：本流仍是本次提交快照（用真实双连接）
haidian = {
    "schedules": [
        {
            "campus": "海淀校区", "course": "书法",
            "start_date": "2026-12-07", "end_date": "2026-12-13",
            "weekdays": [2],
        }
    ],
    "guidance": [
        {
            "no": "H1", "campus": "海淀校区", "course": "书法",
            "start_date": "2026-12-08", "end_date": "2026-12-08",
            "instruction": "书法课改到艺术中心 2 层。",
        }
    ],
}

conn = http.client.HTTPConnection(BASE_HOST, BASE_PORT, timeout=10)
conn.request(
    "POST", "/api/publish?format=ndjson",
    body=json.dumps(GOOD).encode(),
    headers={"Content-Type": "application/json"},
)
stream_resp = conn.getresponse()
assert stream_resp.status == 200
snapshot_rows = []
first = stream_resp.readline()  # 读到第一行后，另起连接发布新课表
snapshot_rows.append(json.loads(first))

conn2, resp2, _ = request("POST", "/api/publish", haidian)
assert resp2.status == 200
conn2.close()

for raw in stream_resp:
    raw = raw.strip()
    if raw:
        snapshot_rows.append(json.loads(raw))
conn.close()
show(
    "发送期间他人发布后本流内容（应仍是朝阳 2 场）",
    dates=[r["date"] for r in snapshot_rows],
    campuses=[r["campus"] for r in snapshot_rows],
)
assert [r["campus"] for r in snapshot_rows] == ["朝阳校区", "朝阳校区"]
assert [r["date"] for r in snapshot_rows] == ["2026-12-07", "2026-12-12"]

# 生效库已切到海淀
_, resp, data = request("GET", "/health")
show("并发后生效版本（应 +1）", body=json.loads(data))
q = urllib.parse.urlencode(
    {"campus": "海淀校区", "course": "书法", "date": "2026-12-08"}
)
_, resp, data = request("GET", f"/api/guidance?{q}")
assert resp.status == 200 and json.loads(data)["guidance_no"] == "H1"

# 6. 客户端断开：已生效的发布照常有效（大课表，只读一小块就断开，
#    保证断开时仍有大量场次未发送）。
big = {
    "schedules": [
        {
            "campus": "朝阳校区", "course": "成人英语",
            "start_date": "2025-01-06", "end_date": "2026-12-31",
            "weekdays": [1, 2, 3, 4, 5],
        }
    ],
    "guidance": [
        {
            "no": "G1", "campus": "朝阳校区", "course": "成人英语",
            "start_date": "2025-01-06", "end_date": "2026-12-31",
            "instruction": "大课表统一指引。",
        }
    ],
}

_, resp, data = request("GET", "/health")
version_before_abort = json.loads(data)["active_version"]

big_abort_body = json.dumps(big).encode()
sock = socket.create_connection((BASE_HOST, BASE_PORT), timeout=10)
req = (
    "POST /api/publish?format=ndjson HTTP/1.1\r\n"
    f"Host: {BASE_HOST}:{BASE_PORT}\r\n"
    "Content-Type: application/json\r\n"
    f"Content-Length: {len(big_abort_body)}\r\n"
    "Connection: close\r\n\r\n"
).encode() + big_abort_body
sock.sendall(req)
time.sleep(0.3)
sock.settimeout(2)
try:
    peek = sock.recv(256)  # 仅读到响应头/首块，远未收完 519 场
except socket.timeout:
    peek = b""
sock.close()  # 主动断开，剩余场次不再接收
time.sleep(0.8)
_, resp, data = request("GET", "/health")
health_after_abort = json.loads(data)
show("客户端断开后健康检查（大课表仅读 256B，版本应继续 +1，发布仍有效）",
     peeked_bytes=len(peek), health=health_after_abort)
assert health_after_abort["active_version"] == version_before_abort + 1
# 已生效数据可正常查询（大课表首场）
q = urllib.parse.urlencode(
    {"campus": "朝阳校区", "course": "成人英语", "date": "2025-01-06"}
)
_, resp, data = request("GET", f"/api/guidance?{q}")
assert resp.status == 200 and json.loads(data)["guidance_no"] == "G1"

# 7. 大课表：行数与顺序、与 JSON 总数一致（复用上面的 big）
_, resp, data = request("POST", "/api/publish?format=ndjson", big)
big_rows = [json.loads(ln) for ln in data.decode().splitlines() if ln.strip()]
keys = [(r["campus"], r["course"], r["date"]) for r in big_rows]
_, resp2, data2 = request("POST", "/api/publish", big)
big_json = json.loads(data2)
show("大课表",
     ndjson_lines=len(big_rows),
     json_total=big_json["total_sessions"],
     ordered=keys == sorted(keys),
     seq_ok=[r["seq"] for r in big_rows][:1] == [1]
     and big_rows[-1]["seq"] == len(big_rows))
assert len(big_rows) == big_json["total_sessions"]
assert keys == sorted(keys)
assert big_rows[-1]["seq"] == len(big_rows)

print("ALL NDJSON E2E CHECKS PASSED")
