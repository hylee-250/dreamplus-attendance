import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from .config import KST
from .models import (
    Attendance,
    AttendanceNote,
    Cell,
    CellReport,
    DayInfo,
    Member,
    MemberInsight,
    MemberMonthNote,
    PrayerRequest,
)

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


_INVISIBLE = re.compile(r"[\u200b-\u200f\u2060\ufeff]")
_ANNOTATION = re.compile(r"[(\[（][^)\]）]*[)\]）]")
ROLE_WORDS = {"순장", "부순장", "새가족", "새친구"}


def clean_text(raw: str) -> str:
    """카톡 복사 등에 섞이는 보이지 않는 문자와 조합형 한글을 정리합니다."""
    return _INVISIBLE.sub("", unicodedata.normalize("NFC", raw or ""))


def name_key(name: str) -> str:
    """같은 사람인지 비교할 때 쓰는 이름: 공백과 '(순장)' 같은 괄호 표시를 뺍니다."""
    return re.sub(r"\s+", "", _ANNOTATION.sub("", clean_text(name)))


def parse_name(token: str) -> tuple[str, bool]:
    """'차은결(새가족)' -> ('차은결', True). 역할 표시만 있는 토큰은 ('', False)."""
    token = clean_text(token).strip()
    newcomer = any(w in token for w in ("새가족", "새친구")) and bool(_ANNOTATION.search(token))
    name = name_key(token)
    if name in ROLE_WORDS:
        return "", False
    return name[:NAME_MAX], newcomer


def split_names(raw: str) -> list[str]:
    return [name for name, _ in split_names_with_flags(raw)]


def split_names_with_flags(raw: str) -> list[tuple[str, bool]]:
    seen: set[str] = set()
    result: list[tuple[str, bool]] = []
    for token in re.split(r"[,\n、·/]+|\s+(?![(\[（])", clean_text(raw)):
        name, newcomer = parse_name(token)
        if name and name not in seen:
            seen.add(name)
            result.append((name, newcomer))
    return result


def cell_display_name(raw: str) -> tuple[str, str]:
    """'윤새봄', '윤새봄순', '윤새봄 순' -> ('윤새봄순', '윤새봄')."""
    raw = name_key(raw)[:NAME_MAX]
    leader = raw[:-1] if raw.endswith("순") and len(raw) > 2 else raw
    return f"{leader}순", leader


def parse_roster(text: str) -> list[tuple[str, str, list[str], set[str]]]:
    """
    한 줄에 한 순씩:  윤새봄순: 윤새봄, 차은결, 백도윤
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
        parsed = split_names_with_flags(tail)
        members = [n for n, _ in parsed]
        newcomers = {n for n, flag in parsed if flag}
        if leader and leader not in members:
            # '새봄순: 윤새봄, …' — the header uses the given name of someone already listed.
            full = [n for n in members if len(leader) >= 2 and n.endswith(leader)]
            if len(full) == 1:
                leader = full[0]
            else:
                members.insert(0, leader)
        result.append((name, leader, members, newcomers))
    return result


def import_roster(session: Session, text: str, start_day: date | None = None) -> tuple[int, int]:
    """명단을 더합니다. 이름이 같은 현재 순이 있으면 거기에 없는 순원만 추가해요."""
    cells_added = members_added = 0
    next_order = (session.scalar(select(Cell.sort_order).order_by(Cell.sort_order.desc()).limit(1)) or 0) + 1
    for name, leader, names, newcomers in parse_roster(text):
        cell = session.scalar(select(Cell).where(Cell.name == name, Cell.ended_on.is_(None)))
        if cell is None:
            cell = Cell(name=name, leader=leader, sort_order=next_order, started_on=start_day)
            next_order += 1
            session.add(cell)
            session.flush()
            cells_added += 1
        members_added += add_members(session, cell, names, start_day=start_day)
        if newcomers:
            for m in session.scalars(select(Member).where(Member.cell_id == cell.id, Member.name.in_(newcomers))):
                m.is_newcomer = True
    session.commit()
    return cells_added, members_added


def replace_roster(session: Session, text: str, start_day: date) -> tuple[int, int, int]:
    """
    start_day부터 새 명단으로 바꿉니다. 지금 명단은 start_day 전날까지만 유효해져서
    지난 날짜의 출결표·기도제목은 예전 명단 그대로 보여요.
    """
    if not parse_roster(text):
        return 0, 0, 0
    ended = 0
    for cell in session.scalars(select(Cell).where(or_(Cell.ended_on.is_(None), Cell.ended_on > start_day))):
        cell.ended_on = start_day
        ended += 1
        for m in session.scalars(
            select(Member).where(Member.cell_id == cell.id, or_(Member.ended_on.is_(None), Member.ended_on > start_day))
        ):
            m.ended_on = start_day
    session.flush()
    cells_added, members_added = import_roster(session, text, start_day=start_day)
    return ended, cells_added, members_added


def roster_as_text(session: Session, cells: list[Cell]) -> str:
    return "\n".join(f"{c.name}: {', '.join(m.name for m in cell_members(session, c.id))}" for c in cells)


def add_members(
    session: Session, cell: Cell, names: list[str], newcomer: bool = False, start_day: date | None = None
) -> int:
    existing = {
        name_key(m.name): m
        for m in session.scalars(select(Member).where(Member.cell_id == cell.id).order_by(Member.id.desc()))
    }
    order = max((m.sort_order for m in existing.values()), default=0) + 1
    added = 0
    seen: set[str] = set()
    for name in names:
        name = name_key(name)[:NAME_MAX]
        if not name or name in seen:
            continue
        seen.add(name)
        member = existing.get(name)
        if member:
            if member.ended_on is not None:
                member.ended_on = None
                member.active = True
            continue
        session.add(
            Member(cell_id=cell.id, name=name, is_newcomer=newcomer, sort_order=order, started_on=start_day)
        )
        order += 1
        added += 1
    session.flush()
    return added


def merge_duplicate_members(session: Session) -> int:
    """
    같은 순에 같은 사람이 두 번 있으면('윤새봄'와 '윤새봄(순장)' 등) 하나로 합칩니다.
    출석·메모·기도제목은 남기는 쪽으로 옮기고 겹치는 날은 하나만 둡니다.
    """
    merged = 0
    groups: dict[tuple[int, str], list[Member]] = {}
    for m in session.scalars(select(Member).order_by(Member.id)):
        groups.setdefault((m.cell_id, name_key(m.name)), []).append(m)
    cells = {c.id: c for c in session.scalars(select(Cell))}
    for (cell_id, key), members in list(groups.items()):
        # A leader auto-added from a header like '새봄순' next to the listed '윤새봄'.
        cell = cells.get(cell_id)
        if cell is None or len(members) != 1 or members[0].name != name_key(cell.leader) or len(key) < 2:
            continue
        full = [k for (cid, k) in groups if cid == cell_id and k != key and k.endswith(key)]
        if len(full) == 1:
            groups[(cell_id, full[0])].extend(groups.pop((cell_id, key)))
            cell.leader = full[0]
    for (_, key), members in groups.items():
        if len(members) < 2 or not key:
            continue
        keep = next((m for m in members if m.name == key), min(members, key=lambda m: m.id))
        keep.name = key
        for dup in members:
            if dup is keep:
                continue
            keep.is_newcomer = keep.is_newcomer or dup.is_newcomer
            if dup.ended_on is None or (keep.ended_on is not None and dup.ended_on > keep.ended_on):
                keep.ended_on = dup.ended_on
                keep.active = keep.active or dup.active
            if dup.started_on is None or (keep.started_on is not None and dup.started_on < keep.started_on):
                keep.started_on = dup.started_on
            for model in (Attendance, AttendanceNote):
                taken = set(session.scalars(select(model.day).where(model.member_id == keep.id)))
                for row in session.scalars(select(model).where(model.member_id == dup.id)):
                    if row.day in taken:
                        session.delete(row)
                    else:
                        row.member_id = keep.id
            kept_insights = set(session.scalars(select(MemberInsight.month).where(MemberInsight.member_id == keep.id)))
            for row in session.scalars(select(MemberInsight).where(MemberInsight.member_id == dup.id)):
                if row.month in kept_insights:
                    session.delete(row)
                else:
                    row.member_id = keep.id
            kept_notes = {n.month: n for n in session.scalars(select(MemberMonthNote).where(MemberMonthNote.member_id == keep.id))}
            for row in session.scalars(select(MemberMonthNote).where(MemberMonthNote.member_id == dup.id)):
                mine = kept_notes.get(row.month)
                if mine is None:
                    row.member_id = keep.id
                else:
                    if row.note.strip() not in mine.note:
                        mine.note = f"{mine.note.rstrip()} / {row.note.strip()}"
                    session.delete(row)
            kept_prayers = {p.day: p for p in session.scalars(select(PrayerRequest).where(PrayerRequest.member_id == keep.id))}
            for row in session.scalars(select(PrayerRequest).where(PrayerRequest.member_id == dup.id)):
                mine = kept_prayers.get(row.day)
                if mine is None:
                    row.member_id = keep.id
                else:
                    if row.content.strip() not in mine.content:
                        mine.content = f"{mine.content.rstrip()}\n{row.content.strip()}"
                    session.delete(row)
            session.flush()
            session.delete(dup)
            merged += 1
    session.commit()
    return merged


def effective_on(model, day: date):
    return and_(
        or_(model.started_on.is_(None), model.started_on <= day),
        or_(model.ended_on.is_(None), model.ended_on > day),
    )


def cells_on(session: Session, day: date) -> list[Cell]:
    return list(session.scalars(select(Cell).where(effective_on(Cell, day)).order_by(Cell.sort_order, Cell.id)))


def current_cells(session: Session) -> list[Cell]:
    """오늘 유효하거나 앞으로 시작될 순 (명단 관리·로그인용)."""
    today = today_kst()
    return list(
        session.scalars(
            select(Cell)
            .where(or_(Cell.ended_on.is_(None), Cell.ended_on > today))
            .order_by(Cell.started_on.is_not(None), Cell.started_on, Cell.sort_order, Cell.id)
        )
    )


def cell_is_current(cell: Cell) -> bool:
    return cell.ended_on is None or cell.ended_on > today_kst()


def cell_members(session: Session, cell_id: int, day: date | None = None) -> list[Member]:
    q = select(Member).where(Member.cell_id == cell_id)
    if day is None:
        today = today_kst()
        q = q.where(or_(Member.ended_on.is_(None), Member.ended_on > today))
    else:
        q = q.where(effective_on(Member, day))
    return list(session.scalars(q.order_by(Member.sort_order, Member.id)))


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
    if cell_id is not None:
        cell = session.get(Cell, cell_id)
        cells = [cell] if cell else []
    else:
        cells = cells_on(session, day)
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
        .where(Member.cell_id.in_(cell_ids), effective_on(Member, day))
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
    for cell in cells_on(session, day):
        items = [(m, prayers[m.id].content) for m in cell_members(session, cell.id, day) if m.id in prayers]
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
