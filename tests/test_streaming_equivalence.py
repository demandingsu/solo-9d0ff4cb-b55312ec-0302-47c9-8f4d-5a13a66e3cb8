# -*- coding: utf-8 -*-
"""流式核对 check_sessions_streaming 与物化核对 check_all_numbered 的等价性。"""
import random
from datetime import date, timedelta

from app.models import GuidanceEntry, ScheduleEntry
from app.services import (
    check_all_numbered,
    check_sessions_streaming,
    iter_ordered_sessions,
    iter_sessions,
    validate_shapes,
)


def _rand_schedules(rng):
    start = date(2026, 1, 5)
    n = rng.randint(1, 5)
    out = []
    for i in range(n):
        span = rng.randint(1, 40)
        out.append(
            ScheduleEntry(
                campus=rng.choice(["朝阳校区", "海淀校区"]),
                course=rng.choice(["成人英语", "书法", "瑜伽"]),
                start_date=start + timedelta(days=rng.randint(0, 20)),
                end_date=start + timedelta(days=20 + span),
                weekdays=sorted(
                    rng.sample(range(1, 8), rng.randint(1, 4))
                ),
                suspended_dates=[
                    start + timedelta(days=rng.randint(0, 50))
                    for _ in range(rng.randint(0, 3))
                ],
            )
        )
    return out


def _rand_guidance(rng):
    start = date(2026, 1, 5)
    return [
        GuidanceEntry(
            no=f"G{i + 1}",
            campus=rng.choice(["朝阳校区", "海淀校区"]),
            course=rng.choice(["成人英语", "书法", "瑜伽"]),
            start_date=start + timedelta(days=rng.randint(0, 30)),
            end_date=start + timedelta(days=rng.randint(30, 70)),
            instruction="随机指引",
        )
        for i in range(rng.randint(1, 6))
    ]


def test_streaming_check_equivalent_to_materialized():
    rng = random.Random(20261208)
    for _ in range(300):
        schedules = _rand_schedules(rng)
        guidance = _rand_guidance(rng)
        try:
            numbered = validate_shapes(schedules, guidance)
        except Exception:  # noqa: BLE001
            # 结构非法（编号重复等）的样本两种核对都到不了，跳过
            continue

        ok1, total1, problem1, sessions1 = check_all_numbered(
            schedules, numbered
        )
        ok2, total2, problem2 = check_sessions_streaming(schedules, numbered)

        assert ok1 == ok2
        if problem1 is None:
            # 全部通过：场次总数严格一致
            assert problem2 is None
            assert total1 == total2
        else:
            assert problem2 is not None
            if problem1.conflict == problem2.conflict:
                # 同类型硬错误：问题场次、命中编号一致
                assert (
                    problem1.campus,
                    problem1.course,
                    problem1.date,
                ) == (problem2.campus, problem2.course, problem2.date)
                assert (
                    problem1.matched_guidance_no
                    == problem2.matched_guidance_no
                )
                if problem1.conflict != "duplicate_session":
                    # 指引类错误在完整计数之后才返回，total 严格一致；
                    # duplicate_session 流式在重复点提前返回，total 口径不同
                    assert total1 == total2
            else:
                # 仅可能：流式在相邻重复点先拦下 duplicate_session，
                # 物化版去重后继续走到后续指引问题——两者都拒绝生效。
                assert problem2.conflict == "duplicate_session"


def test_ordered_iterator_matches_sorted_expansion():
    rng = random.Random(42)
    for _ in range(100):
        schedules = _rand_schedules(rng)
        streamed = [
            (campus, course, day.isoformat())
            for campus, course, day in iter_ordered_sessions(schedules)
        ]
        # iter_sessions（条目顺序）归并后必须整体有序
        assert streamed == sorted(streamed)
        # 与物化展开（去重前的多重集）场次一致
        raw = [
            (campus, course, day.isoformat())
            for campus, course, day in iter_sessions(schedules)
        ]
        assert sorted(raw) == streamed
