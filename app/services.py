import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import KST
from .models import Attendance, AttendanceNote, Cell, CellReport, DayInfo, Member, PrayerRequest

WEEKDAYS = ["월", "화", "수", "목", "금", "토", "주일"]
NAME_MAX = 20


def now_kst() -> datetime:
    return datetime.now(KST)


def today_kst() -> date:
    return now_kst().date()


def default_day() -> date:
    """가장 최근 주일(오늘이 주일이면 오늘)."""
    today = today_kst()
    return today - timedelta(days=(today.weekday() + 1) % 7)


def parse_day(raw: str | None) -> date:
    if raw:
        try:
            return date.fromisoformat(raw)
        except ValueError:
            pass
    return default_day()


def fmt_day(d: date, with_year: bool = False) -> str:
    text = f"{d.month}월 {d.day}일 ({WEEKDAYS[d.weekday()]})"
    return f"{d.year}년 {text}" if with_year else text


def to_kst(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(KST)


def split_names(raw: str) -> list[str]:
    seen: set[str] = set()
    names: list[str] = []
    for name in re.split(r"[,\n、·/]+|\s{1,}", raw or ""):
        name = name.strip()[:NAME_MAX]
        if name and name not in seen:
            seen.add(name)
            names.append(name)
    return names


def cell_display_name(raw: str) -> tuple[str, str]:
    """'허성혜' 또는 '허성혜순' -> ('허성혜순', '허성혜')."""
    raw = raw.strip()[:NAME_MAX]
    leader = raw[:-1] if raw.endswith("순") and len(raw) > 2 else raw
    return f"{leader}순", leader


def parse_roster(text: str) -> list[tuple[str, str, list[str]]]:
    """
    한 줄에 한 순씩:  허성혜순: 허성혜, 박지혁, 안해성
    콜론 앞은 순 이름(또는 순장 이름), 뒤는 순원 명단(쉼표·공백 구분)입니다.
    """
    result = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or ":" not in line and "：" not in line:
            continue
        head, _, tail = line.replace("：", ":").partition(":")
        if not head.strip():
            continue
        name, leader = cell_display_name(head)
        members = split_names(tail)
        if leader and leader not in members:
            members.insert(0, leader)
        result.append((name, leader, members))
    return result


def import_roster(session: Session, text: str) -> tuple[int, int]:
    cells_added = members_added = 0
    next_order = (session.scalar(select(Cell.sort_order).order_by(Cell.sort_order.desc()).limit(1)) or 0) + 1
    for name, leader, names in parse_roster(text):
        cell = session.scalar(select(Cell).where(Cell.name == name))
        if cell is None:
            cell = Cell(name=name, leader=leader, sort_order=next_order)
            next_order += 1
            session.add(cell)
            session.flush()
            cells_added += 1
        cell.active = True
        members_added += add_members(session, cell, names)
    session.commit()
    return cells_added, members_added


def add_members(session: Session, cell: Cell, names: list[str], newcomer: bool = False) -> int:
    existing = {m.name: m for m in session.scalars(select(Member).where(Member.cell_id == cell.id))}
    order = max((m.sort_order for m in existing.values()), default=0) + 1
    added = 0
    for name in names:
        member = existing.get(name)
        if member:
            member.active = True
            continue
        session.add(Member(cell_id=cell.id, name=name, is_newcomer=newcomer, sort_order=order))
        order += 1
        added += 1
    session.flush()
    return added


def active_cells(session: Session) -> list[Cell]:
    return list(session.scalars(select(Cell).where(Cell.active.is_(True)).order_by(Cell.sort_order, Cell.id)))


def cell_members(session: Session, cell_id: int) -> list[Member]:
    return list(
        session.scalars(
            select(Member)
            .where(Member.cell_id == cell_id, Member.active.is_(True))
            .order_by(Member.sort_order, Member.id)
        )
    )


@dataclass
class Person:
    id: int
    name: str
    newcomer: bool
    note: str = ""

    @property
    def label(self) -> str:
        star = "*" if self.note else ""
        suffix = "(새가족)" if self.newcomer else ""
        return f"{self.name}{star}{suffix}"


@dataclass
class CellRow:
    cell: Cell
    present: list[Person] = field(default_factory=list)
    absent: list[Person] = field(default_factory=list)
    reported_at: datetime | None = None

    @property
    def count(self) -> int:
        return len(self.present)

    @property
    def total(self) -> int:
        return len(self.present) + len(self.absent)

    @property
    def percent(self) -> int:
        return round(self.count * 100 / self.total) if self.total else 0


@dataclass
class DayReport:
    day: date
    rows: list[CellRow]
    footer_note: str = ""

    @property
    def present(self) -> int:
        return sum(r.count for r in self.rows)

    @property
    def total(self) -> int:
        return sum(r.total for r in self.rows)

    @property
    def percent(self) -> int:
        return round(self.present * 100 / self.total) if self.total else 0

    @property
    def reported(self) -> int:
        return sum(1 for r in self.rows if r.reported_at)

    @property
    def footnotes(self) -> list[str]:
        notes = [f"*{p.name}: {p.note}" for r in self.rows for p in r.present + r.absent if p.note]
        return notes


def build_report(session: Session, day: date, cell_id: int | None = None) -> DayReport:
    cells = active_cells(session)
    if cell_id is not None:
        cells = [c for c in cells if c.id == cell_id]
    cell_ids = [c.id for c in cells]

    present_rows = session.execute(
        select(Attendance.cell_id, Member)
        .join(Member, Member.id == Attendance.member_id)
        .where(Attendance.day == day, Attendance.cell_id.in_(cell_ids))
        .order_by(Member.sort_order, Member.id)
    ).all()
    notes = dict(
        session.execute(
            select(AttendanceNote.member_id, AttendanceNote.note).where(AttendanceNote.day == day)
        ).all()
    )
    reports = dict(
        session.execute(
            select(CellReport.cell_id, CellReport.submitted_at).where(
                CellReport.day == day, CellReport.cell_id.in_(cell_ids)
            )
        ).all()
    )
    roster = session.scalars(
        select(Member)
        .where(Member.cell_id.in_(cell_ids), Member.active.is_(True))
        .order_by(Member.sort_order, Member.id)
    ).all()

    rows = {c.id: CellRow(cell=c, reported_at=reports.get(c.id)) for c in cells}
    present_ids: set[int] = set()
    for cid, m in present_rows:
        present_ids.add(m.id)
        rows[cid].present.append(Person(m.id, m.name, m.is_newcomer, notes.get(m.id, "")))
    for m in roster:
        if m.id not in present_ids:
            rows[m.cell_id].absent.append(Person(m.id, m.name, m.is_newcomer, notes.get(m.id, "")))

    info = session.get(DayInfo, day)
    return DayReport(day=day, rows=list(rows.values()), footer_note=info.footer_note if info else "")


def weekly_trend(session: Session, day: date, weeks: int = 8) -> list[tuple[date, int]]:
    start = day - timedelta(weeks=weeks - 1)
    counts: dict[date, int] = {}
    for d in session.scalars(select(Attendance.day).where(Attendance.day >= start, Attendance.day <= day)):
        counts[d] = counts.get(d, 0) + 1
    return [(day - timedelta(weeks=i), counts.get(day - timedelta(weeks=i), 0)) for i in range(weeks - 1, -1, -1)]


def prayers_for_day(session: Session, day: date, cell_id: int | None = None) -> dict[int, PrayerRequest]:
    q = select(PrayerRequest).where(PrayerRequest.day == day)
    if cell_id is not None:
        q = q.where(PrayerRequest.cell_id == cell_id)
    return {p.member_id: p for p in session.scalars(q)}


def prayer_groups(session: Session, day: date) -> list[tuple[Cell, list[tuple[Member, str]]]]:
    prayers = prayers_for_day(session, day)
    groups = []
    for cell in active_cells(session):
        items = [(m, prayers[m.id].content) for m in cell_members(session, cell.id) if m.id in prayers]
        groups.append((cell, items))
    return groups


def prayers_as_text(title: str, groups: list[tuple[str, list[tuple[str, str]]]]) -> str:
    lines = [title, ""]
    for cell_name, items in groups:
        if not items:
            continue
        lines.append(f"[{cell_name}]")
        for name, content in items:
            lines.append(f"■ {name}")
            lines.extend(content.strip().splitlines())
            lines.append("")
    return "\n".join(lines).strip() + "\n"
