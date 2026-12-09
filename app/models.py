from datetime import date, datetime, timezone

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Cell(Base):
    """순. 이름은 보통 순장 이름 + '순'(예: 윤새봄순)."""

    __tablename__ = "cell"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(50))
    leader: Mapped[str] = mapped_column(String(50), default="")
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    # In effect on day d when started_on <= d < ended_on (None = open-ended), so past reports keep the old roster.
    started_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    ended_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Member(Base):
    __tablename__ = "member"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cell_id: Mapped[int] = mapped_column(ForeignKey("cell.id"), index=True)
    name: Mapped[str] = mapped_column(String(50))
    is_newcomer: Mapped[bool] = mapped_column(Boolean, default=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    started_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    ended_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Attendance(Base):
    __tablename__ = "attendance"
    __table_args__ = (UniqueConstraint("member_id", "day", name="uq_attendance_member_day"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("member.id"), index=True)
    # The cell at check time, so moving a member later doesn't rewrite past reports.
    cell_id: Mapped[int] = mapped_column(ForeignKey("cell.id"), index=True)
    day: Mapped[date] = mapped_column(Date, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AttendanceNote(Base):
    """그날의 메모(예: '순모임 결석, 예배는 참석'). 출결표에 * 표시와 각주로 나와요."""

    __tablename__ = "attendance_note"
    __table_args__ = (UniqueConstraint("member_id", "day", name="uq_note_member_day"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("member.id"), index=True)
    day: Mapped[date] = mapped_column(Date, index=True)
    note: Mapped[str] = mapped_column(String(200))


class CellReport(Base):
    __tablename__ = "cell_report"
    __table_args__ = (UniqueConstraint("cell_id", "day", name="uq_report_cell_day"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cell_id: Mapped[int] = mapped_column(ForeignKey("cell.id"), index=True)
    day: Mapped[date] = mapped_column(Date, index=True)
    submitted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PrayerRequest(Base):
    __tablename__ = "prayer_request"
    __table_args__ = (UniqueConstraint("member_id", "day", name="uq_prayer_member_day"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("member.id"), index=True)
    cell_id: Mapped[int] = mapped_column(ForeignKey("cell.id"), index=True)
    day: Mapped[date] = mapped_column(Date, index=True)
    content: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class DayInfo(Base):
    """날짜별 다락방장 메모(출석 이미지 하단 각주)와 AI 기도제목 요약."""

    __tablename__ = "day_info"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    footer_note: Mapped[str] = mapped_column(Text, default="")
    prayer_summary: Mapped[str] = mapped_column(Text, default="")
    summary_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MonthlyReport(Base):
    """한 달에 한 번 쓰는 순보고서. month는 그 달 1일."""

    __tablename__ = "monthly_report"
    __table_args__ = (UniqueConstraint("cell_id", "month", name="uq_monthly_report_cell_month"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cell_id: Mapped[int] = mapped_column(ForeignKey("cell.id"), index=True)
    month: Mapped[date] = mapped_column(Date, index=True)
    situation: Mapped[str] = mapped_column(Text, default="")
    prayer: Mapped[str] = mapped_column(Text, default="")
    newcomers: Mapped[str] = mapped_column(Text, default="")
    struggles: Mapped[str] = mapped_column(Text, default="")
    intercession: Mapped[str] = mapped_column(Text, default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class MemberMonthNote(Base):
    """순보고서에 함께 적는 순원별 한 줄 근황."""

    __tablename__ = "member_month_note"
    __table_args__ = (UniqueConstraint("member_id", "month", name="uq_member_month_note"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("member.id"), index=True)
    cell_id: Mapped[int] = mapped_column(ForeignKey("cell.id"), index=True)
    month: Mapped[date] = mapped_column(Date, index=True)
    note: Mapped[str] = mapped_column(Text)


class MemberInsight(Base):
    """순원별 월간 AI 리포트."""

    __tablename__ = "member_insight"
    __table_args__ = (UniqueConstraint("member_id", "month", name="uq_member_insight"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("member.id"), index=True)
    month: Mapped[date] = mapped_column(Date, index=True)
    content: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(String(80), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
