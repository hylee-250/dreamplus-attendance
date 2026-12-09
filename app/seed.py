"""
가상의 예시 명단(모두 가명)과 2026-11-29(주일) 출결을 넣습니다. 로컬에서 화면을 확인할 때만 쓰세요.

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
    ("김새봄순", "김새봄 윤은결 권도윤 고다온", "남하랑 주이든 채소율 변예준 선로아"),
    ("명세찬순", "명세찬 인지안 은해든 부가온 두라희 범시우", "강윤슬 홍나래"),
    ("백단비순", "백단비 성보람 지아름", "현한결 소초롱 위다솜 옥슬기"),
    ("국미르순", "경바다 형가람 온누리 최별하", "국미르 한서진 송유찬 양태오 하은솔 민주아"),
    ("방리안순", "추이안 길지오 왕도하 모선우", "방리안 예채아 태연우 빈하준 이수아"),
    ("장지유순", "장지유 황서윤 심민준 우건우", "원현서 염은호 설유나 기다인 맹서아 편시아"),
    ("가하린순", "가하린 감예서 좌지호 조준서 신유준 전도현 허은우 차수호", "엄지환"),
    ("함승우순", "함승우 석연서 표채원 육지민 어수빈 사하율", "피재윤 정아인 오이서"),
    ("류로운순", "류로운 배다현 곽소이 진주원 도은율 연하엘 금온유", "탁새벽 봉늘봄 목한빛"),
    ("동이솔순", "동이솔 박해솔 임다올 안마루", "손여름 노가을 구겨울"),
    ("천노을순", "천노을 여은하 마새봄 반은결", "제도윤 용다온"),
]
DAY = date(2026, 11, 29)
NEWCOMERS = {"금온유"}
NOTES = {"옥슬기": "순모임 결석, 예배는 참석"}
FOOTER = "동이솔순 결석자 일부 명단 미기재 (외 4명)"


def main(roster_only: bool) -> None:
    init_db()
    with SessionLocal() as session:
        # Leaders go first; 국미르순's leader was absent that day, so order comes from the cell name.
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
