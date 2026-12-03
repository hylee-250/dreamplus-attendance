"""한 달에 한 번 쓰는 순보고서와 순원별 변화 기록."""

import re
from dataclasses import dataclass, field
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Attendance, Cell, CellReport, Member, MemberMonthNote, MonthlyReport
from .services import cell_members, name_key, today_kst

SECTION_MAX = 3000
MEMBER_NOTE_MAX = 300

# 레퍼런스용 질문. 꼭 채우지 않아도 되고, 예시는 모두 가명이에요.
SECTIONS = [
    (
        "situation",
        "순 상황",
        "요즘 순 분위기는 어땠나요? 모임은 어떻게 진행됐나요?",
        "예) 시험 기간이라 지친 순원이 많아 모임 인원은 적었지만, 지난달보다 분위기가 차분해져서 소수로 깊이 나눴어요.",
    ),
    (
        "prayer",
        "기도제목",
        "순 전체를 위해 함께 기도할 제목은 무엇인가요?",
        "예) 지친 순원들에게 새 힘을 주시고, 말씀을 사랑하며 순종하는 믿음을 허락해 주세요.",
    ),
    (
        "newcomers",
        "배정된 새가족의 상황",
        "새가족은 순에 잘 적응하고 있나요?",
        "예) 윤새봄 자매가 두 번째 순모임부터 먼저 나눔을 시작할 만큼 편해졌어요.",
    ),
    (
        "struggles",
        "어려움이 있는 지체",
        "마음·몸·형편이 어려운 순원이 있나요?",
        "예) 차은결 형제가 취업 준비로 지쳐서 예배에 나오는 걸 어려워하고 있어요.",
    ),
    (
        "intercession",
        "중보요청",
        "다락방장과 공동체에 중보를 부탁할 내용이 있나요?",
        "예) 차은결 형제가 하나님 안에서 쉼과 평안을 누리도록 기도 부탁드려요.",
    ),
    (
        "notes",
        "특이사항",
        "그 밖에 알릴 일이 있나요?",
        "예) 없습니다. / 다음 달 둘째 주에 순 MT를 계획하고 있어요.",
    ),
]
SECTION_KEYS = [key for key, *_ in SECTIONS]
SECTION_LABELS = {key: label for key, label, *_ in SECTIONS}


def month_start(d: date) -> date:
    return d.replace(day=1)


def next_month(m: date) -> date:
    return (m.replace(day=28) + timedelta(days=4)).replace(day=1)


def prev_month(m: date) -> date:
    return (m - timedelta(days=1)).replace(day=1)


def parse_month(raw: str | None) -> date:
    if raw:
        try:
            year, month = (int(x) for x in raw[:7].split("-"))
            return date(year, month, 1)
        except ValueError:
            pass
    return month_start(today_kst())


def fmt_month(m: date, with_year: bool = True) -> str:
    return f"{m.year}년 {m.month}월" if with_year else f"{m.month}월"


def report_for(session: Session, cell_id: int, month: date) -> MonthlyReport | None:
    return session.scalar(select(MonthlyReport).where(MonthlyReport.cell_id == cell_id, MonthlyReport.month == month))


def report_is_empty(report: MonthlyReport | None) -> bool:
    return report is None or not any((getattr(report, k) or "").strip() for k in SECTION_KEYS)


def month_members(session: Session, cell: Cell, month: date) -> list[Member]:
    """그 달 말일(이번 달이면 오늘) 기준 명단."""
    ref = min(next_month(month) - timedelta(days=1), today_kst())
    if cell.started_on and ref < cell.started_on:
        ref = cell.started_on
    return cell_members(session, cell.id, max(ref, month))


def meeting_days(session: Session, cell_id: int, month: date) -> list[date]:
    """출석 체크나 출결 보고가 있었던 날을 그 달의 모임으로 셉니다."""
    end = next_month(month)
    days = set(
        session.scalars(
            select(Attendance.day).where(Attendance.cell_id == cell_id, Attendance.day >= month, Attendance.day < end)
        )
    )
    days |= set(
        session.scalars(
            select(CellReport.day).where(CellReport.cell_id == cell_id, CellReport.day >= month, CellReport.day < end)
        )
    )
    return sorted(days)


def attendance_counts(session: Session, member_ids: list[int], start: date, end: date) -> dict[tuple[int, date], int]:
    """(member_id, 그 달 1일) -> 출석 횟수."""
    if not member_ids:
        return {}
    counts: dict[tuple[int, date], int] = {}
    for member_id, day in session.execute(
        select(Attendance.member_id, Attendance.day).where(
            Attendance.member_id.in_(member_ids), Attendance.day >= start, Attendance.day < end
        )
    ):
        key = (member_id, month_start(day))
        counts[key] = counts.get(key, 0) + 1
    return counts


def member_notes(session: Session, cell_id: int, month: date) -> dict[int, MemberMonthNote]:
    rows = session.scalars(
        select(MemberMonthNote).where(MemberMonthNote.cell_id == cell_id, MemberMonthNote.month == month)
    )
    return {n.member_id: n for n in rows}


def save_report(
    session: Session, cell: Cell, month: date, sections: dict[str, str], notes: dict[int, str]
) -> MonthlyReport:
    report = report_for(session, cell.id, month)
    if report is None:
        report = MonthlyReport(cell_id=cell.id, month=month)
        session.add(report)
    for key in SECTION_KEYS:
        setattr(report, key, (sections.get(key) or "").strip()[:SECTION_MAX])
    existing = member_notes(session, cell.id, month)
    allowed = {m.id for m in month_members(session, cell, month)} | set(existing)
    for member_id, text in notes.items():
        if member_id not in allowed:
            continue
        text = text.strip()[:MEMBER_NOTE_MAX]
        row = existing.get(member_id)
        if text and row:
            row.note = text
        elif text:
            session.add(MemberMonthNote(member_id=member_id, cell_id=cell.id, month=month, note=text))
        elif row:
            session.delete(row)
    session.flush()
    if report_is_empty(report) and not member_notes(session, cell.id, month):
        session.delete(report)
    session.commit()
    return report


def cell_history(session: Session, cell_id: int) -> list[MonthlyReport]:
    return list(
        session.scalars(
            select(MonthlyReport).where(MonthlyReport.cell_id == cell_id).order_by(MonthlyReport.month.desc())
        )
    )


# ---------- 순원별 변화 ----------


@dataclass
class MemberMonth:
    month: date
    cell_id: int
    cell_name: str
    attended: int = 0
    meetings: int = 0
    note: str = ""
    mentions: list[tuple[str, str]] = field(default_factory=list)  # (항목, 문장)

    @property
    def percent(self) -> int:
        return round(self.attended / self.meetings * 100) if self.meetings else 0


_SENTENCE = re.compile(r"(?<=[.!?。])\s+|\n+")


def mentions_in(report: MonthlyReport, name: str) -> list[tuple[str, str]]:
    found = []
    for key in SECTION_KEYS:
        for sentence in _SENTENCE.split(getattr(report, key) or ""):
            sentence = sentence.strip(" -•·\t")
            if name in sentence:
                found.append((SECTION_LABELS[key], sentence))
    return found


def same_person(session: Session, member: Member) -> list[Member]:
    """명단을 교체하면 새 순원 기록이 생기므로, 이름이 같은 예전 기록을 함께 봅니다."""
    key = name_key(member.name)
    return [m for m in session.scalars(select(Member).order_by(Member.id)) if name_key(m.name) == key]


def _in_roster(m: Member, month: date) -> bool:
    end = next_month(month)
    return (m.started_on is None or m.started_on < end) and (m.ended_on is None or m.ended_on > month)


def member_timeline(session: Session, member: Member, months: int = 12) -> list[MemberMonth]:
    people = same_person(session, member)
    ids = [m.id for m in people]
    cells = {c.id: c for c in session.scalars(select(Cell).where(Cell.id.in_({m.cell_id for m in people})))}
    this_month = month_start(today_kst())
    span = [this_month]
    for _ in range(months - 1):
        span.append(prev_month(span[-1]))
    start, end = span[-1], next_month(this_month)

    by_month: dict[date, MemberMonth] = {}

    def entry(month: date, cell_id: int) -> MemberMonth:
        if month not in by_month:
            cell = cells.get(cell_id)
            by_month[month] = MemberMonth(month=month, cell_id=cell_id, cell_name=cell.name if cell else "")
        return by_month[month]

    meetings: dict[tuple[int, date], int] = {}
    for m in people:
        for month in span:
            if _in_roster(m, month):
                count = meetings.setdefault((m.cell_id, month), len(meeting_days(session, m.cell_id, month)))
                if count:
                    entry(month, m.cell_id)
    cell_of = {m.id: m.cell_id for m in people}
    for (member_id, month), count in attendance_counts(session, ids, start, end).items():
        entry(month, cell_of[member_id]).attended += count
    for note in session.scalars(
        select(MemberMonthNote).where(
            MemberMonthNote.member_id.in_(ids), MemberMonthNote.month >= start, MemberMonthNote.month < end
        )
    ):
        entry(note.month, note.cell_id).note = note.note
    name = name_key(member.name)
    for report in session.scalars(
        select(MonthlyReport).where(
            MonthlyReport.cell_id.in_(list(cells)), MonthlyReport.month >= start, MonthlyReport.month < end
        )
    ):
        found = mentions_in(report, name)
        if found:
            entry(report.month, report.cell_id).mentions.extend(found)
    for e in by_month.values():
        e.meetings = meetings.get((e.cell_id, e.month)) or len(meeting_days(session, e.cell_id, e.month))
    return sorted(by_month.values(), key=lambda e: e.month, reverse=True)


def notes_by_month(session: Session, cell_id: int) -> dict[date, list[tuple[Member, str]]]:
    out: dict[date, list[tuple[Member, str]]] = {}
    for note, member in session.execute(
        select(MemberMonthNote, Member)
        .join(Member, Member.id == MemberMonthNote.member_id)
        .where(MemberMonthNote.cell_id == cell_id)
        .order_by(Member.sort_order, Member.id)
    ):
        out.setdefault(note.month, []).append((member, note.note))
    return out


@dataclass
class OverviewRow:
    cell: Cell
    report: MonthlyReport | None
    notes: list[tuple[Member, str]]
    meetings: int


def month_overview(session: Session, month: date) -> list[OverviewRow]:
    """그 달에 있던 순 전체의 보고서 작성 현황."""
    end = next_month(month)
    cells = [
        c
        for c in session.scalars(select(Cell).order_by(Cell.sort_order, Cell.id))
        if (c.started_on is None or c.started_on < end) and (c.ended_on is None or c.ended_on > month)
    ]
    written = {r.cell_id: r for r in session.scalars(select(MonthlyReport).where(MonthlyReport.month == month))}
    notes: dict[int, list[tuple[Member, str]]] = {}
    for note, member in session.execute(
        select(MemberMonthNote, Member)
        .join(Member, Member.id == MemberMonthNote.member_id)
        .where(MemberMonthNote.month == month)
        .order_by(Member.sort_order, Member.id)
    ):
        notes.setdefault(note.cell_id, []).append((member, note.note))
    return [
        OverviewRow(
            cell=c,
            report=None if report_is_empty(written.get(c.id)) and c.id not in notes else written.get(c.id),
            notes=notes.get(c.id, []),
            meetings=len(meeting_days(session, c.id, month)),
        )
        for c in cells
    ]


def report_as_text(cell_name: str, month: date, report: MonthlyReport | None, notes: list[tuple[Member, str]]) -> str:
    lines = [f"[{cell_name} {fmt_month(month)} 순보고서]"]
    for key, label, *_ in SECTIONS:
        body = (getattr(report, key, "") or "").strip() if report else ""
        if body:
            lines += ["", f"- {label}", body]
    if notes:
        lines += ["", "- 순원별 근황"] + [f"{m.name}: {text}" for m, text in notes]
    return "\n".join(lines) if len(lines) > 1 else ""
