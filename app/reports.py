"""한 달에 한 번 쓰는 순보고서와 순원별 변화 기록."""

import re
from dataclasses import dataclass, field
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import (
    Attendance,
    AttendanceNote,
    Cell,
    CellReport,
    DayInfo,
    Member,
    MemberInsight,
    MemberMonthNote,
    MonthlyReport,
    PrayerRequest,
)
from .services import cell_members, fmt_day, name_key, today_kst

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
BODY_MAX = 12000

# Headers leaders actually write; longer ones first so '배정된 새가족의 상황' wins over '새가족'.
_HEADER_WORDS = {
    "situation": ["순 상황", "순상황", "순 분위기", "순모임 상황"],
    "prayer": ["순 기도제목", "공동 기도제목", "기도제목", "기도 제목"],
    "newcomers": ["배정된 새가족의 상황", "배정된 새가족 상황", "새가족의 상황", "새가족 상황", "새가족", "새친구"],
    "struggles": ["어려움이 있는 지체", "어려움 있는 지체", "어려운 지체", "어려움"],
    "intercession": ["중보요청", "중보 요청", "중보기도", "중보 기도"],
    "notes": ["특이사항", "특이 사항", "기타"],
}
_HEADER_LIST = sorted(((w, k) for k, ws in _HEADER_WORDS.items() for w in ws), key=lambda x: -len(x[0]))
_HEADER_ALT = "|".join(re.escape(w) for w, _ in _HEADER_LIST)
# '- 순 상황', '1. 기도제목', '중보요청: 내용'  (no colon -> the header must be alone on its line)
_HEADER_RE = re.compile(
    r"^\s*(?:[-–•·*▶►■□◆◇●○※]|\d+\s*[.)]|[①-⑩])?\s*(" + _HEADER_ALT + r")\s*(?:[:：]\s*(.*))?$"
)
# '[순 상황] 내용', '【기도제목】'
_BRACKET_RE = re.compile(r"^\s*[\[【<(]\s*(" + _HEADER_ALT + r")\s*[\]】>)]\s*[:：]?\s*(.*)$")
_HEADER_KEY = dict(_HEADER_LIST)


_TITLE_RE = re.compile(r"^\W*[^.!?]{0,30}보\s*고\s*서\W*$")


def strip_report_title(text: str) -> str:
    """맨 위의 '[11월 OO순 순보고서]' 같은 제목 줄은 기록에 남길 필요가 없어서 뺍니다."""
    lines = text.split("\n")
    while lines and (not lines[0].strip() or _TITLE_RE.match(lines[0].strip())):
        lines.pop(0)
    return "\n".join(lines)


def strip_saved_titles(session: Session) -> None:
    for report in session.query(MonthlyReport).filter(MonthlyReport.situation.like("%보%고%서%")):
        cleaned = strip_report_title(report.situation or "").strip()
        if cleaned != (report.situation or "").strip():
            report.situation = cleaned
    session.commit()


def parse_report_text(text: str) -> dict[str, str]:
    """붙여넣은 보고서를 머리말('- 순 상황', '기도제목:' 등) 기준으로 항목별로 나눕니다.
    머리말 앞에 쓴 글이나 머리말이 하나도 없는 글은 '순 상황'으로 둡니다."""
    parts: dict[str, list[str]] = {key: [] for key in SECTION_KEYS}
    current = "situation"
    for line in strip_report_title(text.replace("\r\n", "\n")).split("\n"):
        m = _HEADER_RE.match(line) or _BRACKET_RE.match(line)
        if m:
            current = _HEADER_KEY[m.group(1)]
            rest = (m.group(2) or "").strip()
            if rest:
                parts[current].append(rest)
            continue
        parts[current].append(line.rstrip())
    out = {}
    for key, lines in parts.items():
        body = "\n".join(lines).strip()
        out[key] = re.sub(r"\n{3,}", "\n\n", body)[:SECTION_MAX]
    return out


def report_to_text(report: MonthlyReport | None) -> str:
    if report is None:
        return ""
    blocks = [f"- {label}\n{(getattr(report, key) or '').strip()}" for key, label, *_ in SECTIONS if (getattr(report, key) or "").strip()]
    return "\n\n".join(blocks)


REPORT_PLACEHOLDER = "\n\n".join(f"- {label}\n{example}" for _, label, _, example in SECTIONS)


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


def due_month(session: Session, cell_id: int, today: date) -> date:
    """보통 지난달 보고서를 이번 달 초에 써서, 15일까지 지난달 것이 비어 있으면 지난달을 먼저 보여 줘요."""
    this = month_start(today)
    last = prev_month(this)
    if today.day <= 15 and report_is_empty(report_for(session, cell_id, last)):
        return last
    return this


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
    prayers: list[tuple[date, str]] = field(default_factory=list)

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
    for p in session.scalars(
        select(PrayerRequest)
        .where(PrayerRequest.member_id.in_(ids), PrayerRequest.day >= start, PrayerRequest.day < end)
        .order_by(PrayerRequest.day)
    ):
        entry(month_start(p.day), p.cell_id).prayers.append((p.day, p.content.strip()))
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



# ---------- 순원별 AI 리포트 ----------


def insight_for(session: Session, member: Member, month: date) -> MemberInsight | None:
    ids = [m.id for m in same_person(session, member)]
    return session.scalar(
        select(MemberInsight)
        .where(MemberInsight.member_id.in_(ids), MemberInsight.month == month)
        .order_by(MemberInsight.updated_at.desc())
        .limit(1)
    )


def insight_months(session: Session, member: Member) -> list[date]:
    ids = [m.id for m in same_person(session, member)]
    return sorted(
        set(session.scalars(select(MemberInsight.month).where(MemberInsight.member_id.in_(ids)))), reverse=True
    )


def save_insight(session: Session, member: Member, month: date, content: str, model: str) -> MemberInsight:
    row = insight_for(session, member, month)
    if row is None:
        row = MemberInsight(member_id=member.id, month=month, content=content, model=model)
        session.add(row)
    else:
        row.content, row.model = content, model
    session.commit()
    return row


def _month_block(e: MemberMonth, attendance_notes: list[str], detail: bool) -> list[str]:
    lines = [f"## {fmt_month(e.month)} ({e.cell_name})"]
    lines.append(f"- 순모임 출석: {e.attended}/{e.meetings}회" if e.meetings else "- 순모임 기록 없음")
    lines += [f"- 출석 메모: {n}" for n in attendance_notes]
    if e.note:
        lines.append(f"- 순장이 남긴 근황: {e.note}")
    lines += [f"- 순보고서({label}): {sentence}" for label, sentence in e.mentions]
    limit = 2000 if detail else 500
    for day, content in e.prayers:
        lines.append(f"- 기도제목 {fmt_day(day)}:\n{content[:limit]}")
    return lines


def member_report_context(session: Session, member: Member, month: date, history_months: int = 6) -> tuple[str, bool]:
    """AI에 넘길 기록 묶음과, 대상 달에 기록이 있는지 여부."""
    people = same_person(session, member)
    ids = [m.id for m in people]
    span_start = month
    for _ in range(history_months):
        span_start = prev_month(span_start)
    timeline = [
        e for e in member_timeline(session, member, months=24) if span_start <= e.month <= month
    ]
    notes: dict[date, list[str]] = {}
    for n in session.scalars(
        select(AttendanceNote)
        .where(AttendanceNote.member_id.in_(ids), AttendanceNote.day >= span_start, AttendanceNote.day < next_month(month))
        .order_by(AttendanceNote.day)
    ):
        notes.setdefault(month_start(n.day), []).append(f"{fmt_day(n.day)} {n.note}")

    current = next((e for e in timeline if e.month == month), None)
    # A month of absence after earlier records is itself worth a report.
    has_data = current is not None and any(e.attended or e.note or e.mentions or e.prayers for e in timeline)
    name = name_key(member.name)
    lines = [f"# 순원: {name}" + (" (새가족)" if member.is_newcomer else ""), "", "# 이번 달"]
    lines += _month_block(current, notes.get(month, []), True) if current else [f"## {fmt_month(month)}", "- 기록 없음"]

    summaries = [
        f"- {fmt_day(info.day)}: {line.strip()}"
        for info in session.scalars(
            select(DayInfo).where(DayInfo.day >= span_start, DayInfo.day < next_month(month)).order_by(DayInfo.day)
        )
        for line in (info.prayer_summary or "").splitlines()
        if name in line
    ]
    if summaries:
        lines += ["", "# 다락방 기도제목 요약에서 이 순원이 언급된 부분"] + summaries

    previous = [e for e in timeline if e.month < month]
    if previous:
        lines += ["", "# 이전 달 기록 (최근 순)"]
        for e in previous:
            lines += _month_block(e, notes.get(e.month, []), False)
    last = session.scalar(
        select(MemberInsight)
        .where(MemberInsight.member_id.in_(ids), MemberInsight.month < month)
        .order_by(MemberInsight.month.desc())
        .limit(1)
    )
    if last:
        lines += ["", f"# 지난 리포트 ({fmt_month(last.month)})", last.content[:3000]]
    return "\n".join(lines), has_data


def cell_insights(session: Session, cell: Cell, month: date) -> list[tuple[Member, MemberInsight | None]]:
    """그 달 순원 명단 순서대로 리포트를 짝지어 줍니다. 리포트가 있는 예전 순원도 뒤에 붙여요."""
    members = month_members(session, cell, month)
    rows = session.execute(
        select(MemberInsight, Member)
        .join(Member, Member.id == MemberInsight.member_id)
        .where(Member.cell_id == cell.id, MemberInsight.month == month)
    ).all()
    by_key = {name_key(m.name): ins for ins, m in rows}
    out = [(m, by_key.pop(name_key(m.name), None)) for m in members]
    out += [(m, ins) for ins, m in rows if name_key(m.name) in by_key]
    return out


def insight_counts(session: Session, cell_id: int) -> dict[date, int]:
    counts: dict[date, int] = {}
    for month in session.scalars(
        select(MemberInsight.month).join(Member, Member.id == MemberInsight.member_id).where(Member.cell_id == cell_id)
    ):
        counts[month] = counts.get(month, 0) + 1
    return counts
