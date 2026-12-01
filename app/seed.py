"""
은혜다락방 명단과 2026-11-29(주일) 출결을 넣습니다.

    uv run python -m app.seed            # 명단 + 11/29 출결
    uv run python -m app.seed --roster   # 명단만

이미 있는 순·순원은 건너뛰므로 여러 번 실행해도 중복되지 않아요.
"""

import sys
from datetime import date

from sqlalchemy import select

from .db import SessionLocal, init_db
from .models import Attendance, AttendanceNote, Cell, CellReport, DayInfo, Member, utcnow
from .services import import_roster

# (순, 출석자, 결석자)
NOV_29 = [
    ("허성혜순", "허성혜 박지혁 안해성 박예린", "박주향 안세민 박지윤 손지원 고효원"),
    ("강다연순", "강다연 남윤찬 남승택 임하늘 신유은 박권하", "문민서 인지수"),
    ("류시온순", "류시온 장한나 양현석", "김준희 한서연 서하경 표태욱"),
    ("이주영순", "정새영 송예은 손찬혁 소예성", "이주영 이주안 김이레 국빈 변라엘 김하늘"),
    ("오지은순", "이지혜 이수현 석채린 최호은", "오지은 이예나 김하민 김바울 강나경"),
    ("최은교순", "최은교 강영훈 조혜준 장하은", "김수연 류연수 이한솔 박민우 배여진 정현화"),
    ("신예슬순", "신예슬 박선수 신민재 한지예 황준하 송주혜 양규모 김민호", "박연경"),
    ("이호영순", "이호영 황승주 김세윤 김정인 석예주 김율희", "정이슬 정승하 정다운"),
    ("조형우순", "조형우 조유경 정예린 김찬주 최지용 최시원 이상규", "조형민 이제원 조해인"),
    ("이동경순", "이동경 조하은 정수환 정웅", "김민정 송채현 박찬우"),
    ("김다빈순", "김다빈 이혜원 최효선 장준혁", "최인혁 김은진"),
]
DAY = date(2026, 11, 29)
NEWCOMERS = {"이상규"}
NOTES = {"표태욱": "순모임 결석, 예배는 참석"}
FOOTER = "이동경순 결석자 일부 명단 미기재 (외 4명)"


def main(roster_only: bool) -> None:
    init_db()
    with SessionLocal() as session:
        # Leaders go first; 이주영순's leader was absent that day, so order comes from the cell name.
        lines = []
        for cell, present, absent in NOV_29:
            leader = cell[:-1]
            names = [leader] + [n for n in (present + " " + absent).split() if n != leader]
            lines.append(f"{cell}: {', '.join(names)}")
        cells_added, members_added = import_roster(session, "\n".join(lines))
        print(f"순 {cells_added}개, 순원 {members_added}명 추가")

        for m in session.scalars(select(Member).where(Member.name.in_(NEWCOMERS))):
            m.is_newcomer = True
        session.commit()
        if roster_only:
            return

        members = {(m.cell_id, m.name): m for m in session.scalars(select(Member))}
        cells = {c.name: c for c in session.scalars(select(Cell))}
        marked = 0
        for cell_name, present, _ in NOV_29:
            cell = cells[cell_name]
            for name in present.split():
                m = members[(cell.id, name)]
                if not session.scalar(select(Attendance.id).where(Attendance.member_id == m.id, Attendance.day == DAY)):
                    session.add(Attendance(member_id=m.id, cell_id=cell.id, day=DAY))
                    marked += 1
            if not session.scalar(select(CellReport.id).where(CellReport.cell_id == cell.id, CellReport.day == DAY)):
                session.add(CellReport(cell_id=cell.id, day=DAY, submitted_at=utcnow()))
        for name, note in NOTES.items():
            m = next(m for (_, n), m in members.items() if n == name)
            if not session.scalar(select(AttendanceNote.id).where(AttendanceNote.member_id == m.id, AttendanceNote.day == DAY)):
                session.add(AttendanceNote(member_id=m.id, day=DAY, note=note))
        if session.get(DayInfo, DAY) is None:
            session.add(DayInfo(day=DAY, footer_note=FOOTER, prayer_summary=""))
        session.commit()
        print(f"{DAY} 출석 {marked}명 표시")


if __name__ == "__main__":
    main(roster_only="--roster" in sys.argv)
