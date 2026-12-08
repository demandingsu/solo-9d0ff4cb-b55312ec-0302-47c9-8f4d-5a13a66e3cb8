# -*- coding: utf-8 -*-
"""核心领域逻辑：展开实际开课场次、匹配指引、整表核对。"""
from __future__ import annotations

import heapq
from collections import defaultdict
from datetime import date, timedelta
from typing import Dict, Iterator, List, Optional, Tuple

from .models import (
    GuidanceEntry,
    Problem,
    ScheduleEntry,
    WEEKDAY_MAX,
    WEEKDAY_MIN,
)


class ValidationError422(Exception):
    """请求本身结构 / 取值不合法（422 语义，由路由层转 HTTPException）。"""

    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


# ---------------------------------------------------------------------------
# 基础校验
# ---------------------------------------------------------------------------
def validate_shapes(
    schedules: List[ScheduleEntry], guidance: List[GuidanceEntry]
) -> List[GuidanceEntry]:
    """做结构性校验，并给缺省编号的指引补上 G1、G2 ... 编号。"""
    for s in schedules:
        if s.end_date < s.start_date:
            raise ValidationError422(
                "invalid_date_range",
                f"课表条目（{s.campus}/{s.course}）结束日期早于起始日期",
            )
        bad = [w for w in s.weekdays if not (WEEKDAY_MIN <= w <= WEEKDAY_MAX)]
        if bad:
            raise ValidationError422(
                "invalid_weekday",
                f"课表条目（{s.campus}/{s.course}）每周上课日须为 1-7，收到 {bad}",
            )
        if len(set(s.weekdays)) != len(s.weekdays):
            raise ValidationError422(
                "duplicate_weekday",
                f"课表条目（{s.campus}/{s.course}）每周上课日存在重复：{s.weekdays}",
            )

    if not schedules:
        raise ValidationError422("empty_schedules", "课表不能为空")
    if not guidance:
        raise ValidationError422("empty_guidance", "指引表不能为空")

    numbered: List[GuidanceEntry] = []
    seen_no: Dict[str, int] = {}
    auto = 0
    for g in guidance:
        if g.end_date < g.start_date:
            raise ValidationError422(
                "invalid_date_range",
                f"指引条目（{g.campus}/{g.course}）结束日期早于起始日期",
            )
        no = g.no
        if no is None or not str(no).strip():
            auto += 1
            no = f"G{auto}"
        if no in seen_no:
            raise ValidationError422(
                "duplicate_guidance_no", f"指引编号重复：{no}"
            )
        seen_no[no] = 1
        numbered.append(
            GuidanceEntry(
                no=no,
                campus=g.campus,
                course=g.course,
                start_date=g.start_date,
                end_date=g.end_date,
                instruction=g.instruction,
            )
        )
    return numbered


# ---------------------------------------------------------------------------
# 展开实际开课场次
# ---------------------------------------------------------------------------
def iter_sessions(
    schedules: List[ScheduleEntry],
):
    """惰性逐场产出实际开课 (campus, course, day)。

    生成器只持有课表本身与单场游标，不在内存里累积整张清单，
    供 NDJSON 流式下发使用：服务端额外内存只随输入表规模增长。
    产出顺序为“课表条目顺序、条目内日期升序”；同一天被多条条目覆盖时
    会重复产出，由整表核对（duplicate_session）在生效前拦截。
    """
    for s in schedules:
        weekdays = frozenset(s.weekdays)
        suspended = frozenset(s.suspended_dates)
        cur = s.start_date
        while cur <= s.end_date:
            if cur.isoweekday() in weekdays and cur not in suspended:
                yield s.campus, s.course, cur
            cur += timedelta(days=1)


def iter_ordered_sessions(
    schedules: List[ScheduleEntry],
) -> Iterator[Tuple[str, str, date]]:
    """按 (校区, 课程, 日期) 升序惰性产出全部实际开课场次。

    用堆对各课表条目（条目内日期天然升序）做归并：堆大小只等于
    课表条目数（输入表规模），不物化展开后的整张场次清单，
    因此额外内存只随输入表增长，与展开后的场次总数无关。
    同一天被多条条目覆盖时会相邻重复产出，由核对环节拦截。
    """
    streams = [iter_sessions([s]) for s in schedules]
    return heapq.merge(*streams)


def expand_sessions(
    schedules: List[ScheduleEntry],
) -> Tuple[List[dict], Optional[Problem]]:
    """把课表展开为去重后的实际开课场次（按校区/课程/日期升序）。

    同一天被多条课表条目覆盖属于课表自相矛盾，返回 duplicate_session 问题，
    调用方按“核对不通过、不生效”处理。
    """
    # key=(campus, course, iso_date) -> 场次
    sessions: Dict[Tuple[str, str, str], dict] = {}
    duplicate: Optional[Tuple[str, str, date]] = None

    for campus, course, cur in iter_ordered_sessions(schedules):
        key = (campus, course, cur.isoformat())
        if key in sessions and duplicate is None:
            duplicate = (campus, course, cur)
        sessions[key] = {
            "campus": campus,
            "course": course,
            "date": cur.isoformat(),
        }

    ordered = sorted(
        sessions.values(), key=lambda x: (x["campus"], x["course"], x["date"])
    )

    problem: Optional[Problem] = None
    if duplicate is not None:
        campus, course, d = duplicate
        problem = Problem(
            campus=campus,
            course=course,
            date=d,
            conflict="duplicate_session",
            matched_guidance_no=[],
            message=(
                f"{campus} 校区 {course} 在 {d.isoformat()} "
                f"被多条课表条目同时安排开课，课表自相矛盾"
            ),
        )
    return ordered, problem


def check_sessions_streaming(
    schedules: List[ScheduleEntry], numbered: List[GuidanceEntry]
) -> Tuple[bool, int, Optional[Problem]]:
    """流式整表核对：不在内存里累积场次清单，额外内存只随输入表规模增长。

    分两遍扫描同一个归并流（堆大小仅等于课表条目数，O(1) 游标）：
    - 第一遍只计数并检出 duplicate_session（全局有序，相同场次必然相邻）；
    - 无重复后第二遍逐场做指引匹配，问题场次与 check_all_numbered 一致，
      且此时场次总数已确定，guidance_missed / guidance_ambiguous 的 total
      与物化版完全相同。
    返回 (是否通过, 场次总数, 首场问题)。
    """
    index = build_guidance_index(numbered)

    # 第一遍：O(k) 内存的重复排课检查 + 去重场次计数
    total = 0
    prev: Optional[Tuple[str, str, date]] = None
    for campus, course, day in iter_ordered_sessions(schedules):
        if prev is not None and (campus, course, day) == prev:
            return (
                False,
                total,
                Problem(
                    campus=campus,
                    course=course,
                    date=day,
                    conflict="duplicate_session",
                    matched_guidance_no=[],
                    message=(
                        f"{campus} 校区 {course} 在 {day.isoformat()} "
                        f"被多条课表条目同时安排开课，课表自相矛盾"
                    ),
                ),
            )
        prev = (campus, course, day)
        total += 1

    # 第二遍：逐场指引匹配（无重复，场次与物化版一一对应）
    for campus, course, day in iter_ordered_sessions(schedules):
        hits = [
            g
            for g in index.get((campus, course), [])
            if g.start_date <= day <= g.end_date
        ]
        if len(hits) == 0:
            return (
                False,
                total,
                Problem(
                    campus=campus,
                    course=course,
                    date=day,
                    conflict="guidance_missed",
                    matched_guidance_no=[],
                    message=(
                        f"{campus} 校区 {course} {day.isoformat()} "
                        f"的课没有命中任何指引"
                    ),
                ),
            )
        if len(hits) > 1:
            nos = [g.no for g in hits]
            return (
                False,
                total,
                Problem(
                    campus=campus,
                    course=course,
                    date=day,
                    conflict="guidance_ambiguous",
                    matched_guidance_no=nos,
                    message=(
                        f"{campus} 校区 {course} {day.isoformat()} "
                        f"的课同时命中 {len(nos)} 条指引：{', '.join(nos)}"
                    ),
                ),
            )

    return True, total, None


# ---------------------------------------------------------------------------
# 指引匹配
# ---------------------------------------------------------------------------
def build_guidance_index(
    guidance: List[GuidanceEntry],
) -> Dict[Tuple[str, str], List[GuidanceEntry]]:
    """按 (校区, 课程) 建指引索引；同组内按起始日期、编号排序，命中顺序稳定。"""
    idx: Dict[Tuple[str, str], List[GuidanceEntry]] = defaultdict(list)
    for g in guidance:
        idx[(g.campus, g.course)].append(g)
    # 同组内按起始日期、编号排序，保证命中顺序稳定可复现
    for key in idx:
        idx[key].sort(key=lambda g: (g.start_date, g.no or ""))
    return idx


def _guidance_index(
    guidance: List[GuidanceEntry],
) -> Dict[Tuple[str, str], List[GuidanceEntry]]:
    return build_guidance_index(guidance)


def match_guidance(
    campus: str, course: str, day: date, guidance: List[GuidanceEntry]
) -> List[GuidanceEntry]:
    """返回一场课命中的全部指引（同校区、同课程、日期段含首尾）。"""
    hits = []
    for g in _guidance_index(guidance).get((campus, course), []):
        if g.start_date <= day <= g.end_date:
            hits.append(g)
    return hits


def check_all(
    schedules: List[ScheduleEntry], guidance: List[GuidanceEntry]
) -> Tuple[bool, int, Optional[Problem], List[dict]]:
    """整表核对：每场实际开课必须恰好命中一条指引。

    返回 (ok, 场次总数, 首场问题, 场次列表)。发现的第一场问题即返回，
    未命中报 guidance_missed，命中多条报 guidance_ambiguous。
    """
    numbered = validate_shapes(schedules, guidance)
    return check_all_numbered(schedules, numbered)


def check_all_numbered(
    schedules: List[ScheduleEntry], numbered: List[GuidanceEntry]
) -> Tuple[bool, int, Optional[Problem], List[dict]]:
    """同 check_all，但使用已完成结构校验与编号补全的指引列表。"""
    sessions, dup_problem = expand_sessions(schedules)
    if dup_problem is not None:
        return False, len(sessions), dup_problem, sessions

    for sess in sessions:
        day = date.fromisoformat(sess["date"])
        hits = match_guidance(sess["campus"], sess["course"], day, numbered)
        if len(hits) == 0:
            problem = Problem(
                campus=sess["campus"],
                course=sess["course"],
                date=day,
                conflict="guidance_missed",
                matched_guidance_no=[],
                message=(
                    f"{sess['campus']} 校区 {sess['course']} "
                    f"{sess['date']} 的课没有命中任何指引"
                ),
            )
            return False, len(sessions), problem, sessions
        if len(hits) > 1:
            nos = [g.no for g in hits]
            problem = Problem(
                campus=sess["campus"],
                course=sess["course"],
                date=day,
                conflict="guidance_ambiguous",
                matched_guidance_no=nos,
                message=(
                    f"{sess['campus']} 校区 {sess['course']} "
                    f"{sess['date']} 的课同时命中 {len(nos)} 条指引：{', '.join(nos)}"
                ),
            )
            return False, len(sessions), problem, sessions

    return True, len(sessions), None, sessions
