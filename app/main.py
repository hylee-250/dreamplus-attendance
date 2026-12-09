import hashlib
import hmac
import math
import json
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from . import ai, reports
from .config import settings
from .db import SessionLocal, get_session, init_db
from .models import Attendance, AttendanceNote, Cell, CellReport, DayInfo, Member, PrayerRequest, utcnow
from .services import (
    NAME_MAX,
    add_members,
    build_report,
    cell_display_name,
    cell_is_current,
    cell_members,
    cells_on,
    current_cells,
    default_day,
    fmt_day,
    import_roster,
    merge_duplicate_members,
    name_key,
    parse_day,
    replace_roster,
    roster_as_text,
    prayer_groups,
    prayers_as_text,
    prayers_for_day,
    split_names,
    to_kst,
    today_kst,
    weekly_trend,
)

BASE_DIR = Path(__file__).parent
NOTE_MAX = 200
PRAYER_MAX = 2000
FOOTER_MAX = 600


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    with SessionLocal() as session:
        merge_duplicate_members(session)
        reports.strip_saved_titles(session)
    yield


app = FastAPI(title=f"{settings.group_name} 출석부", lifespan=lifespan, docs_url=None, redoc_url=None)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.secret_key,
    session_cookie="dp_session",
    max_age=60 * 60 * 24 * 120,
    same_site="lax",
    https_only=False,
)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")


def fmt_time(dt) -> str:
    if dt is None:
        return ""
    dt = to_kst(dt)
    return f"{dt.month}/{dt.day} {dt:%H:%M}"


templates.env.globals["asset_v"] = hashlib.sha1(
    b"".join((BASE_DIR / "static" / name).read_bytes() for name in ("app.css", "app.js"))
).hexdigest()[:10]
templates.env.filters["day"] = fmt_day
templates.env.filters["time"] = fmt_time
templates.env.filters["month"] = reports.fmt_month
templates.env.globals.update(settings=settings, timedelta=timedelta, report_text=reports.report_as_text)


class _AIBudget:
    """프로세스 단위로 AI 호출 횟수를 제한해 크레딧이 한꺼번에 새지 않도록 합니다."""

    def __init__(self, per_hour: int):
        self.per_hour = per_hour
        self.calls: deque[float] = deque()

    def take(self) -> bool:
        now = time.monotonic()
        while self.calls and now - self.calls[0] > 3600:
            self.calls.popleft()
        if len(self.calls) >= self.per_hour:
            return False
        self.calls.append(now)
        return True


ai_budget = _AIBudget(per_hour=120)


# ---------- auth ----------


def current_role(request: Request) -> str | None:
    return request.session.get("role")


def require_login(request: Request) -> str:
    role = current_role(request)
    if role not in ("leader", "admin"):
        raise HTTPException(status_code=303, headers={"Location": "/login"})
    return role


def require_admin(request: Request) -> str:
    role = require_login(request)
    if role != "admin":
        raise HTTPException(status_code=303, headers={"Location": "/login?tab=admin"})
    return role


def resolve_cell(request: Request, session: Session, cell_id: int | None, day: date | None = None) -> Cell:
    role = require_login(request)
    if role == "leader":
        cell_id = request.session.get("cell_id")
    cell = session.get(Cell, cell_id) if cell_id else None
    if role == "leader" and (cell is None or not cell_is_current(cell)):
        start_session(request, None)
        raise HTTPException(status_code=303, headers={"Location": "/login?error=cell"})
    if cell is None:
        cells = cells_on(session, day or default_day()) or current_cells(session)
        if not cells:
            raise HTTPException(status_code=303, headers={"Location": "/admin/roster"})
        cell = cells[0]
    return cell


def check_member(session: Session, cell: Cell, member_id: int) -> Member:
    member = session.get(Member, member_id)
    if member is None or member.cell_id != cell.id:
        raise HTTPException(status_code=404, detail="이 순의 순원이 아니에요.")
    return member


def render(request: Request, name: str, **ctx) -> HTMLResponse:
    ctx.setdefault("role", current_role(request))
    ctx.setdefault("nav", "")
    return templates.TemplateResponse(request, name, ctx)


def day_nav(day: date) -> dict:
    return {
        "day": day,
        "prev_day": day - timedelta(days=7),
        "next_day": day + timedelta(days=7),
        "is_default": day == default_day(),
        "is_future": day > today_kst(),
    }


def back(path: str, **params) -> RedirectResponse:
    query = urlencode({k: v for k, v in params.items() if v not in (None, "")})
    return RedirectResponse(f"{path}?{query}" if query else path, status_code=303)


def toast(resp: Response, message: str) -> Response:
    resp.headers["HX-Trigger"] = json.dumps({"toast": {"message": message}})
    return resp


# ---------- basic ----------


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/sw.js")
def service_worker():
    return Response((BASE_DIR / "static" / "sw.js").read_text(), media_type="application/javascript")


@app.get("/")
def index(request: Request):
    role = current_role(request)
    if role == "admin":
        return RedirectResponse("/admin", status_code=303)
    if role == "leader":
        return RedirectResponse("/check", status_code=303)
    return RedirectResponse("/login", status_code=303)


def code_grace(request: Request) -> tuple[str | None, int]:
    """입장 코드를 넣은 지 AUTH_GRACE_MINUTES 안이면 (코드 등급, 남은 분)."""
    auth = request.session.get("auth") or {}
    left = settings.auth_grace_minutes * 60 - (time.time() - float(auth.get("at", 0)))
    if auth.get("level") in ("leader", "admin") and left > 0:
        return auth["level"], max(1, math.ceil(left / 60))
    return None, 0


def start_session(request: Request, level: str | None, **values) -> None:
    """역할을 바꿔도 코드 유예 시간은 유지합니다. level이 있으면 방금 코드를 넣은 것."""
    auth = {"level": level, "at": time.time()} if level else request.session.get("auth")
    request.session.clear()
    if auth:
        request.session["auth"] = auth
    request.session.update(values)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, session: Session = Depends(get_session)):
    grace_level, grace_left = code_grace(request)
    return render(
        request,
        "login.html",
        cells=current_cells(session),
        today=today_kst(),
        error=request.query_params.get("error"),
        grace_level=grace_level,
        grace_left=grace_left,
    )


@app.post("/login")
def login(
    request: Request,
    role: str = Form(...),
    code: str = Form(""),
    cell_id: int | None = Form(None),
    session: Session = Depends(get_session),
):
    code = code.strip()
    grace_level, _ = code_grace(request)
    is_admin_code = bool(code) and hmac.compare_digest(code, settings.effective_admin_code)
    is_leader_code = bool(code) and hmac.compare_digest(code, settings.effective_leader_code)
    if role == "admin":
        if is_admin_code:
            level = "admin"
        elif not code and grace_level == "admin":
            level = None
        else:
            return back("/login", error="code", tab="admin")
        start_session(request, level, role="admin")
        return RedirectResponse("/admin", status_code=303)

    if is_admin_code or is_leader_code:
        level = "admin" if is_admin_code else "leader"
    elif not code and grace_level:
        level = None
    else:
        return back("/login", error="code")
    cell = session.get(Cell, cell_id) if cell_id else None
    if cell is None or not cell_is_current(cell):
        return back("/login", error="cell")
    start_session(request, level, role="leader", cell_id=cell.id)
    return RedirectResponse("/check", status_code=303)


@app.get("/logout")
def logout(request: Request):
    start_session(request, None)
    return RedirectResponse("/login", status_code=303)


# ---------- 순장: 출석 체크 ----------


def check_context(session: Session, cell: Cell, day: date) -> dict:
    report = build_report(session, day, cell.id)
    row = report.rows[0]
    present_ids = {p.id for p in row.present}
    members = cell_members(session, cell.id, day)
    extra = [p for p in row.present if p.id not in {m.id for m in members}]
    notes = {p.id: p.note for p in row.present + row.absent if p.note}
    return {
        "cell": cell,
        "row": row,
        "members": members,
        "extra_present": extra,
        "present_ids": present_ids,
        "notes": notes,
        "cell_missing_on_day": (cell.started_on is not None and cell.started_on > day)
        or (cell.ended_on is not None and cell.ended_on <= day),
        **day_nav(day),
    }


def cell_choices(session: Session, day: date, cell: Cell) -> list[Cell]:
    cells = cells_on(session, day)
    return cells if cell in cells else [cell, *cells]


@app.get("/check", response_class=HTMLResponse)
def check_page(
    request: Request,
    day: str | None = None,
    cell: int | None = None,
    session: Session = Depends(get_session),
):
    the_day = parse_day(day)
    the_cell = resolve_cell(request, session, cell, the_day)
    if day is None and the_cell.started_on and the_cell.started_on > the_day:
        the_day = the_cell.started_on
    ctx = check_context(session, the_cell, the_day)
    due = reports.due_month(session, the_cell.id, today_kst())
    return render(
        request,
        "check.html",
        nav="check",
        cells=cell_choices(session, the_day, the_cell),
        this_month=due,
        month_report=reports.report_for(session, the_cell.id, due),
        **ctx,
    )


@app.post("/check/toggle", response_class=HTMLResponse)
def check_toggle(
    request: Request,
    member_id: int = Form(...),
    day: str = Form(...),
    cell: int | None = Form(None),
    session: Session = Depends(get_session),
):
    the_cell = resolve_cell(request, session, cell)
    member = check_member(session, the_cell, member_id)
    the_day = parse_day(day)
    row = session.scalar(select(Attendance).where(Attendance.member_id == member.id, Attendance.day == the_day))
    if row:
        session.delete(row)
        message = f"{member.name} 출석 취소"
    else:
        session.add(Attendance(member_id=member.id, cell_id=the_cell.id, day=the_day))
        message = f"{member.name} 출석"
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
    resp = render(request, "partials/toggle_response.html", m=member, **check_context(session, the_cell, the_day))
    return toast(resp, message)


@app.post("/check/all", response_class=HTMLResponse)
def check_all(
    request: Request,
    day: str = Form(...),
    action: str = Form(...),
    cell: int | None = Form(None),
    session: Session = Depends(get_session),
):
    the_cell = resolve_cell(request, session, cell)
    the_day = parse_day(day)
    if action == "clear":
        session.execute(delete(Attendance).where(Attendance.cell_id == the_cell.id, Attendance.day == the_day))
        message = "출석 체크를 모두 지웠어요"
    else:
        present = set(
            session.scalars(
                select(Attendance.member_id).where(Attendance.cell_id == the_cell.id, Attendance.day == the_day)
            )
        )
        for m in cell_members(session, the_cell.id, the_day):
            if m.id not in present:
                session.add(Attendance(member_id=m.id, cell_id=the_cell.id, day=the_day))
        message = "모두 출석으로 표시했어요"
    session.commit()
    resp = render(request, "partials/check_panel.html", **check_context(session, the_cell, the_day))
    return toast(resp, message)


@app.post("/check/note", response_class=HTMLResponse)
def check_note(
    request: Request,
    member_id: int = Form(...),
    day: str = Form(...),
    note: str = Form(""),
    cell: int | None = Form(None),
    session: Session = Depends(get_session),
):
    the_cell = resolve_cell(request, session, cell)
    member = check_member(session, the_cell, member_id)
    the_day = parse_day(day)
    note = " ".join(note.split())[:NOTE_MAX]
    row = session.scalar(
        select(AttendanceNote).where(AttendanceNote.member_id == member.id, AttendanceNote.day == the_day)
    )
    if note:
        if row:
            row.note = note
        else:
            session.add(AttendanceNote(member_id=member.id, day=the_day, note=note))
    elif row:
        session.delete(row)
    session.commit()
    resp = render(request, "partials/check_panel.html", **check_context(session, the_cell, the_day))
    return toast(resp, f"{member.name} 메모를 저장했어요" if note else f"{member.name} 메모를 지웠어요")


@app.post("/check/newcomer")
def check_newcomer(
    request: Request,
    day: str = Form(...),
    names: str = Form(""),
    cell: int | None = Form(None),
    session: Session = Depends(get_session),
):
    the_cell = resolve_cell(request, session, cell)
    the_day = parse_day(day)
    new_names = split_names(names)[:10]
    if new_names:
        add_members(session, the_cell, new_names, newcomer=True, start_day=the_day)
        for m in cell_members(session, the_cell.id, the_day):
            if m.name in new_names:
                exists = session.scalar(
                    select(Attendance.id).where(Attendance.member_id == m.id, Attendance.day == the_day)
                )
                if not exists:
                    session.add(Attendance(member_id=m.id, cell_id=the_cell.id, day=the_day))
        session.commit()
    return back("/check", day=the_day.isoformat(), cell=the_cell.id if current_role(request) == "admin" else None)


@app.post("/check/report")
def check_report(
    request: Request,
    day: str = Form(...),
    cancel: str = Form(""),
    cell: int | None = Form(None),
    session: Session = Depends(get_session),
):
    the_cell = resolve_cell(request, session, cell)
    the_day = parse_day(day)
    row = session.scalar(select(CellReport).where(CellReport.cell_id == the_cell.id, CellReport.day == the_day))
    if cancel and row:
        session.delete(row)
    elif not cancel:
        if row:
            row.submitted_at = utcnow()
        else:
            session.add(CellReport(cell_id=the_cell.id, day=the_day, submitted_at=utcnow()))
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
    return back(
        "/check",
        day=the_day.isoformat(),
        cell=the_cell.id if current_role(request) == "admin" else None,
        reported="" if cancel else "1",
    )


# ---------- 순장: 기도제목 ----------


@app.get("/prayer", response_class=HTMLResponse)
def prayer_page(
    request: Request,
    day: str | None = None,
    cell: int | None = None,
    session: Session = Depends(get_session),
):
    the_day = parse_day(day)
    the_cell = resolve_cell(request, session, cell, the_day)
    if day is None and the_cell.started_on and the_cell.started_on > the_day:
        the_day = the_cell.started_on
    members = cell_members(session, the_cell.id, the_day)
    prayers = prayers_for_day(session, the_day, the_cell.id)
    share_text = prayers_as_text(
        f"{the_cell.name} 기도제목 · {fmt_day(the_day)}",
        [(the_cell.name, [(m.name, prayers[m.id].content) for m in members if m.id in prayers])],
    )
    this_month = reports.month_start(today_kst())
    last_month = reports.prev_month(this_month)
    if request.query_params.get("rm"):
        report_month = min(reports.parse_month(request.query_params["rm"]), this_month)
    elif (due := reports.due_month(session, the_cell.id, today_kst())) == last_month:
        report_month = due
    else:
        report_month = min(reports.month_start(the_day), this_month)
    report_ctx = {f"r_{k}": v for k, v in report_form_context(session, the_cell, report_month).items()}
    return render(
        request,
        "prayer.html",
        nav="prayer",
        cell=the_cell,
        cells=cell_choices(session, the_day, the_cell),
        members=members,
        report_saved=request.query_params.get("report_saved"),
        report_open=bool(request.query_params.get("report")),
        report_months=[last_month, this_month],
        **report_ctx,
        prayers=prayers,
        share_text=share_text,
        saved=request.query_params.get("saved"),
        prayer_max=PRAYER_MAX,
        raw_max=ai.RAW_MAX,
        **day_nav(the_day),
    )


@app.post("/prayer/organize")
def prayer_organize(
    request: Request,
    raw: str = Form(""),
    day: str = Form(""),
    cell: int | None = Form(None),
    session: Session = Depends(get_session),
):
    the_cell = resolve_cell(request, session, cell)
    roster = {m.name: m.id for m in cell_members(session, the_cell.id, parse_day(day))}
    # Errors go out as 200 + {"error"}: hosting proxies may replace 5xx bodies with their own page.
    if settings.ai_enabled and not ai_budget.take():
        return JSONResponse({"error": "AI 정리를 너무 자주 눌렀어요. 잠시 후 다시 시도해 주세요."})
    try:
        entries, used_ai = ai.organize_prayers(raw, roster)
    except ai.AIError as err:
        return JSONResponse({"error": str(err)})
    return {
        "ai": used_ai,
        "entries": [{"member_id": e.member_id, "name": e.name, "prayer": e.prayer} for e in entries],
    }


@app.post("/prayer/save")
async def prayer_save(request: Request, session: Session = Depends(get_session)):
    form = await request.form()
    cell_param = form.get("cell")
    the_cell = resolve_cell(request, session, int(cell_param) if cell_param and str(cell_param).isdigit() else None)
    the_day = parse_day(str(form.get("day", "")))
    members = {m.id: m for m in cell_members(session, the_cell.id, the_day)}
    existing = prayers_for_day(session, the_day, the_cell.id)
    for key, value in form.items():
        if not key.startswith("prayer_"):
            continue
        try:
            member_id = int(key.removeprefix("prayer_"))
        except ValueError:
            continue
        if member_id not in members:
            continue
        content = str(value).strip()[:PRAYER_MAX]
        row = existing.get(member_id)
        if content and row:
            row.content = content
        elif content:
            session.add(PrayerRequest(member_id=member_id, cell_id=the_cell.id, day=the_day, content=content))
        elif row:
            session.delete(row)
    session.commit()
    return back(
        "/prayer",
        day=the_day.isoformat(),
        cell=the_cell.id if current_role(request) == "admin" else None,
        saved="1",
    )


# ---------- 순보고서 (한 달에 한 번) ----------


def cell_param(request: Request, cell: Cell) -> int | None:
    return cell.id if current_role(request) == "admin" else None


@app.get("/reports", response_class=HTMLResponse)
def reports_page(request: Request, cell: int | None = None, session: Session = Depends(get_session)):
    the_cell = resolve_cell(request, session, cell)
    this_month = reports.month_start(today_kst())
    due = reports.due_month(session, the_cell.id, today_kst())
    by_month = {r.month: r for r in reports.cell_history(session, the_cell.id)}
    notes = reports.notes_by_month(session, the_cell.id)
    history = [(m, by_month.get(m), notes.get(m, [])) for m in sorted(set(by_month) | set(notes), reverse=True)]
    return render(
        request,
        "reports.html",
        nav="reports",
        cell=the_cell,
        cells=cell_choices(session, today_kst(), the_cell),
        history=history,
        month_cards=[
            (m, by_month.get(m), m in by_month or m in notes)
            for m in sorted({reports.prev_month(this_month), this_month}, key=lambda m: m != due)
        ],
        due_month=due,
        this_month=this_month,
        members=reports.month_members(session, the_cell, due),
        insight_month=history[0][0] if history else this_month,
        insight_counts=reports.insight_counts(session, the_cell.id),
        insight_choices=sorted({m for m, *_ in history} | {this_month}, reverse=True),
        sections=reports.SECTIONS,
        saved=request.query_params.get("saved"),
    )


def report_form_context(session: Session, cell: Cell, month: date) -> dict:
    members = reports.month_members(session, cell, month)
    notes = reports.member_notes(session, cell.id, month)
    members += [m for mid in notes if (m := session.get(Member, mid)) and m not in members]
    counts = reports.attendance_counts(session, [m.id for m in members], month, reports.next_month(month))
    return {
        "month": month,
        "report": reports.report_for(session, cell.id, month),
        "sections": reports.SECTIONS,
        "members": members,
        "notes": notes,
        "meeting_days": reports.meeting_days(session, cell.id, month),
        "counts": {m.id: counts.get((m.id, month), 0) for m in members},
        "section_max": reports.SECTION_MAX,
        "note_max": reports.MEMBER_NOTE_MAX,
        "body_max": reports.BODY_MAX,
        "body_text": reports.report_to_text(reports.report_for(session, cell.id, month)),
        "body_placeholder": reports.REPORT_PLACEHOLDER,
    }


@app.get("/reports/write", response_class=HTMLResponse)
def report_write(
    request: Request, month: str | None = None, cell: int | None = None, session: Session = Depends(get_session)
):
    the_cell = resolve_cell(request, session, cell)
    if month:
        the_month = min(reports.parse_month(month), reports.month_start(today_kst()))
    else:
        the_month = reports.due_month(session, the_cell.id, today_kst())
    return render(
        request,
        "report_write.html",
        nav="reports",
        cell=the_cell,
        prev_month=reports.prev_month(the_month),
        next_month=reports.next_month(the_month),
        is_this_month=the_month == reports.month_start(today_kst()),
        **report_form_context(session, the_cell, the_month),
    )


@app.post("/reports/save")
async def report_save(request: Request, session: Session = Depends(get_session)):
    form = await request.form()
    raw_cell = str(form.get("cell") or "")
    the_cell = resolve_cell(request, session, int(raw_cell) if raw_cell.isdigit() else None)
    the_month = min(reports.parse_month(str(form.get("month") or "")), reports.month_start(today_kst()))
    if "body" in form:
        sections = reports.parse_report_text(str(form.get("body") or "")[: reports.BODY_MAX])
    else:
        sections = {key: str(form.get(key) or "") for key in reports.SECTION_KEYS}
    notes = {}
    for key, value in form.items():
        if key.startswith("note_") and key.removeprefix("note_").isdigit():
            notes[int(key.removeprefix("note_"))] = str(value)
    reports.save_report(session, the_cell, the_month, sections, notes)
    if form.get("back") == "prayer":
        return back(
            "/prayer",
            day=parse_day(str(form.get("day") or "")).isoformat(),
            cell=cell_param(request, the_cell),
            report_saved=the_month.isoformat()[:7],
            rm=the_month.isoformat()[:7],
        )
    return back("/reports", cell=cell_param(request, the_cell), saved=the_month.isoformat()[:7])


@app.get("/reports/member/{member_id}", response_class=HTMLResponse)
def member_history(request: Request, member_id: int, session: Session = Depends(get_session)):
    member = session.get(Member, member_id)
    if member is None:
        raise HTTPException(status_code=404, detail="순원을 찾을 수 없어요.")
    the_cell = resolve_cell(request, session, member.cell_id)
    check_member(session, the_cell, member_id)
    timeline = reports.member_timeline(session, member)
    this_month = reports.month_start(today_kst())
    choices = sorted({e.month for e in timeline} | {this_month}, reverse=True)
    if request.query_params.get("month"):
        insight_month = min(reports.parse_month(request.query_params["month"]), this_month)
    else:
        made = reports.insight_months(session, member)
        written = [r.month for r in reports.cell_history(session, the_cell.id)]
        insight_month = (made or written or [timeline[0].month if timeline else this_month])[0]
    if insight_month not in choices:
        choices = sorted({*choices, insight_month}, reverse=True)
    return render(
        request,
        "member_history.html",
        nav="reports",
        cell=the_cell,
        member=member,
        timeline=timeline,
        merged=len(reports.same_person(session, member)) > 1,
        insight_month=insight_month,
        insight=reports.insight_for(session, member, insight_month),
        insight_months=reports.insight_months(session, member),
        month_choices=choices,
        insight_error=request.query_params.get("error"),
    )


@app.post("/reports/member/{member_id}/insight")
def member_insight(
    request: Request, member_id: int, month: str = Form(""), session: Session = Depends(get_session)
):
    member = session.get(Member, member_id)
    if member is None:
        raise HTTPException(status_code=404, detail="순원을 찾을 수 없어요.")
    the_cell = resolve_cell(request, session, member.cell_id)
    check_member(session, the_cell, member_id)
    the_month = min(reports.parse_month(month), reports.month_start(today_kst()))
    error = generate_insight(session, member, the_cell, the_month)
    return back(f"/reports/member/{member.id}", month=the_month.isoformat()[:7], error=error)


def all_member_names(session: Session) -> list[str]:
    return list(session.scalars(select(Member.name)))


def generate_insight(session: Session, member: Member, cell: Cell, month: date) -> str | None:
    """리포트를 만들어 저장합니다. 실패하면 사용자에게 보여 줄 이유를 돌려줍니다."""
    context, has_data = reports.member_report_context(session, member, month)
    if not has_data:
        return f"{reports.fmt_month(month)}에는 아직 이 순원의 기록이 없어요."
    if not ai_budget.take():
        return "AI를 너무 자주 불렀어요. 잠시 후 다시 시도해 주세요."
    try:
        content, model = ai.member_report(f"{member.name} ({cell.name})", context, all_member_names(session))
    except ai.AIError as err:
        return str(err)
    reports.save_insight(session, member, month, content, model)
    return None


@app.get("/reports/insights", response_class=HTMLResponse)
def cell_insights_page(
    request: Request, month: str | None = None, cell: int | None = None, session: Session = Depends(get_session)
):
    the_cell = resolve_cell(request, session, cell)
    this_month = reports.month_start(today_kst())
    if month:
        the_month = min(reports.parse_month(month), this_month)
    else:
        made = sorted(reports.insight_counts(session, the_cell.id), reverse=True)
        the_month = made[0] if made else reports.prev_month(this_month)
    rows = reports.cell_insights(session, the_cell, the_month)
    share = "\n\n".join(
        f"[{m.name} {reports.fmt_month(the_month)} 리포트]\n{ins.content}" for m, ins in rows if ins
    )
    return render(
        request,
        "insights.html",
        nav="reports",
        cell=the_cell,
        cells=cell_choices(session, today_kst(), the_cell),
        month=the_month,
        prev_month=reports.prev_month(the_month),
        next_month=reports.next_month(the_month),
        is_this_month=the_month == this_month,
        rows=rows,
        made=sum(1 for _, ins in rows if ins),
        share_text=share,
    )


@app.post("/reports/insights/one")
def cell_insight_one(
    request: Request,
    member_id: int = Form(...),
    month: str = Form(""),
    redo: str = Form(""),
    session: Session = Depends(get_session),
):
    """순 전체 리포트를 만들 때 화면에서 한 명씩 부릅니다 (한 요청이 너무 길어지지 않도록)."""
    member = session.get(Member, member_id)
    if member is None:
        return JSONResponse({"status": "error", "message": "순원을 찾을 수 없어요."})
    the_cell = resolve_cell(request, session, member.cell_id)
    check_member(session, the_cell, member_id)
    the_month = min(reports.parse_month(month), reports.month_start(today_kst()))
    if not redo and reports.insight_for(session, member, the_month):
        return {"status": "kept", "message": "이미 있어서 건너뜀"}
    if not reports.member_report_context(session, member, the_month)[1]:
        return {"status": "skipped", "message": "기록이 없어 건너뜀"}
    error = generate_insight(session, member, the_cell, the_month)
    if error:
        return JSONResponse({"status": "error", "message": error})
    return {"status": "done", "message": "완료"}


# ---------- 다락방장 ----------


@app.get("/admin", response_class=HTMLResponse)
def admin_dashboard(
    request: Request,
    day: str | None = None,
    _: str = Depends(require_admin),
    session: Session = Depends(get_session),
):
    the_day = parse_day(day)
    report = build_report(session, the_day)
    trend = weekly_trend(session, the_day)
    return render(
        request,
        "admin.html",
        nav="admin",
        report=report,
        trend=trend,
        trend_max=max((c for _, c in trend), default=0),
        footer_max=FOOTER_MAX,
        **day_nav(the_day),
    )


@app.post("/admin/footer")
def admin_footer(
    day: str = Form(...),
    footer_note: str = Form(""),
    _: str = Depends(require_admin),
    session: Session = Depends(get_session),
):
    the_day = parse_day(day)
    info = session.get(DayInfo, the_day) or DayInfo(day=the_day, footer_note="", prayer_summary="")
    info.footer_note = footer_note.strip()[:FOOTER_MAX]
    session.merge(info)
    session.commit()
    return back("/admin", day=the_day.isoformat())


@app.get("/admin/prayers", response_class=HTMLResponse)
def admin_prayers(
    request: Request,
    day: str | None = None,
    _: str = Depends(require_admin),
    session: Session = Depends(get_session),
):
    the_day = parse_day(day)
    groups = prayer_groups(session, the_day)
    info = session.get(DayInfo, the_day)
    share_text = prayers_as_text(
        f"{settings.group_name} 기도제목 · {fmt_day(the_day)}",
        [(c.name, [(m.name, content) for m, content in items]) for c, items in groups],
    )
    return render(
        request,
        "admin_prayers.html",
        nav="admin_prayers",
        groups=groups,
        count=sum(len(items) for _, items in groups),
        info=info,
        share_text=share_text,
        error=request.query_params.get("error"),
        ai_ok=request.query_params.get("ai_ok"),
        **day_nav(the_day),
    )


@app.post("/admin/ai-check")
def admin_ai_check(day: str = Form(""), _: str = Depends(require_admin)):
    if not ai_budget.take():
        return back("/admin/prayers", day=day, error="잠시 후 다시 시도해 주세요.")
    try:
        result = ai.check_connection()
    except ai.AIError as err:
        return back("/admin/prayers", day=day, error=str(err))
    return back("/admin/prayers", day=day, ai_ok=result)


@app.post("/admin/prayers/summary")
def admin_prayer_summary(
    day: str = Form(...),
    _: str = Depends(require_admin),
    session: Session = Depends(get_session),
):
    the_day = parse_day(day)
    groups = prayer_groups(session, the_day)
    if not ai_budget.take():
        return back("/admin/prayers", day=the_day.isoformat(), error="잠시 후 다시 시도해 주세요.")
    try:
        summary = ai.summarize_prayers(
            fmt_day(the_day, with_year=True),
            [(c.name, [(m.name, content) for m, content in items]) for c, items in groups],
            all_member_names(session),
        )
    except ai.AIError as err:
        return back("/admin/prayers", day=the_day.isoformat(), error=str(err))
    info = session.get(DayInfo, the_day) or DayInfo(day=the_day, footer_note="", prayer_summary="")
    info.prayer_summary = summary
    info.summary_at = utcnow()
    session.merge(info)
    session.commit()
    return back("/admin/prayers", day=the_day.isoformat())


@app.get("/admin/reports", response_class=HTMLResponse)
def admin_reports(
    request: Request,
    month: str | None = None,
    _: str = Depends(require_admin),
    session: Session = Depends(get_session),
):
    the_month = min(reports.parse_month(month), reports.month_start(today_kst()))
    rows = reports.month_overview(session, the_month)
    return render(
        request,
        "admin_reports.html",
        nav="admin_reports",
        month=the_month,
        prev_month=reports.prev_month(the_month),
        next_month=reports.next_month(the_month),
        is_this_month=the_month == reports.month_start(today_kst()),
        rows=rows,
        written=sum(1 for r in rows if r.report),
        sections=reports.SECTIONS,
    )


# ---------- 다락방장: 명단 관리 ----------


@app.get("/admin/roster", response_class=HTMLResponse)
def admin_roster(request: Request, _: str = Depends(require_admin), session: Session = Depends(get_session)):
    today = today_kst()
    cells = current_cells(session)
    members = {c.id: cell_members(session, c.id) for c in cells}
    now_cells = [c for c in cells if c.started_on is None or c.started_on <= today]
    upcoming = [c for c in cells if c.started_on is not None and c.started_on > today]
    return render(
        request,
        "roster.html",
        nav="roster",
        cells=cells,
        now_cells=now_cells,
        upcoming=upcoming,
        members=members,
        total=sum(len(members[c.id]) for c in now_cells),
        roster_text=roster_as_text(session, now_cells),
        next_sunday=today + timedelta(days=(6 - today.weekday()) % 7),
        imported=request.query_params.get("imported"),
    )


@app.post("/admin/roster/import")
def roster_import(text: str = Form(""), _: str = Depends(require_admin), session: Session = Depends(get_session)):
    # The very first roster applies to every date, so past Sundays can still be filled in.
    start = default_day() if current_cells(session) else None
    cells_added, members_added = import_roster(session, text[:20000], start_day=start)
    return back("/admin/roster", imported=f"순 {cells_added}개, 순원 {members_added}명을 추가했어요")


@app.post("/admin/roster/replace")
def roster_replace(
    text: str = Form(""),
    start_day: str = Form(...),
    _: str = Depends(require_admin),
    session: Session = Depends(get_session),
):
    try:
        the_day = date.fromisoformat(start_day)
    except ValueError:
        return back("/admin/roster", imported="시작 날짜를 다시 골라 주세요")
    ended, cells_added, members_added = replace_roster(session, text[:20000], the_day)
    if not cells_added:
        return back("/admin/roster", imported="새 명단을 읽지 못했어요. '순 이름: 순원들' 형식인지 확인해 주세요")
    return back(
        "/admin/roster",
        imported=f"{fmt_day(the_day)}부터 새 명단(순 {cells_added}개, 순원 {members_added}명)이 적용돼요. "
        f"예전 순 {ended}개는 그 전 날짜 기록에 그대로 남아요",
    )


@app.post("/admin/cells")
def cell_create(name: str = Form(...), _: str = Depends(require_admin), session: Session = Depends(get_session)):
    if name.strip():
        import_roster(session, f"{name.strip()}:", start_day=default_day())
    return back("/admin/roster")


@app.post("/admin/cells/{cell_id}/update")
def cell_update(
    cell_id: int,
    name: str = Form(...),
    leader: str = Form(""),
    _: str = Depends(require_admin),
    session: Session = Depends(get_session),
):
    cell = session.get(Cell, cell_id)
    if cell and name.strip():
        cell.name = cell_display_name(name)[0]
        cell.leader = leader.strip()[:NAME_MAX]
        session.commit()
    return back("/admin/roster")


@app.post("/admin/cells/{cell_id}/move")
def cell_move(
    cell_id: int,
    direction: str = Form(...),
    _: str = Depends(require_admin),
    session: Session = Depends(get_session),
):
    cells = current_cells(session)
    idx = next((i for i, c in enumerate(cells) if c.id == cell_id), None)
    if idx is not None:
        swap = idx - 1 if direction == "up" else idx + 1
        if 0 <= swap < len(cells):
            cells[idx], cells[swap] = cells[swap], cells[idx]
        for i, c in enumerate(cells):
            c.sort_order = i + 1
        session.commit()
    return back("/admin/roster")


@app.post("/admin/cells/{cell_id}/delete")
def cell_delete(cell_id: int, _: str = Depends(require_admin), session: Session = Depends(get_session)):
    cell = session.get(Cell, cell_id)
    if cell:
        cell.active = False
        cell.ended_on = today_kst()
        for m in cell_members(session, cell.id):
            m.ended_on = cell.ended_on
        session.commit()
    return back("/admin/roster")


@app.post("/admin/cells/{cell_id}/members")
def members_add(
    cell_id: int,
    names: str = Form(""),
    newcomer: str = Form(""),
    _: str = Depends(require_admin),
    session: Session = Depends(get_session),
):
    cell = session.get(Cell, cell_id)
    if cell:
        add_members(session, cell, split_names(names)[:50], newcomer=bool(newcomer), start_day=default_day())
        session.commit()
    return back("/admin/roster")


@app.post("/admin/members/{member_id}/update")
def member_update(
    member_id: int,
    name: str = Form(...),
    cell_id: int = Form(...),
    newcomer: str = Form(""),
    _: str = Depends(require_admin),
    session: Session = Depends(get_session),
):
    member = session.get(Member, member_id)
    target = session.get(Cell, cell_id)
    if member and target and name.strip():
        member.name = name.strip()[:NAME_MAX]
        member.is_newcomer = bool(newcomer)
        if member.cell_id != target.id:
            member.cell_id = target.id
            member.sort_order = len(cell_members(session, target.id)) + 1
        session.commit()
    return back("/admin/roster")


# ---------- 순장: 우리 순 명단 ----------


def cell_roster_back(request: Request, cell: Cell, msg: str = "") -> RedirectResponse:
    return back("/cell/roster", cell=cell_param(request, cell), saved=msg)


@app.get("/cell/roster", response_class=HTMLResponse)
def cell_roster(request: Request, cell: int | None = None, session: Session = Depends(get_session)):
    the_cell = resolve_cell(request, session, cell)
    return render(
        request,
        "cell_roster.html",
        nav="cell_roster",
        cell=the_cell,
        cells=cell_choices(session, today_kst(), the_cell),
        members=cell_members(session, the_cell.id),
        saved=request.query_params.get("saved"),
    )


@app.post("/cell/members")
def cell_members_add(
    request: Request,
    names: str = Form(""),
    newcomer: str = Form(""),
    cell: int | None = Form(None),
    session: Session = Depends(get_session),
):
    the_cell = resolve_cell(request, session, cell)
    picked = split_names(names)[:50]
    if not picked:
        return cell_roster_back(request, the_cell)
    before = len(cell_members(session, the_cell.id))
    add_members(session, the_cell, picked, newcomer=bool(newcomer), start_day=default_day())
    session.commit()
    added = len(cell_members(session, the_cell.id)) - before
    return cell_roster_back(request, the_cell, f"{added}명을 명단에 넣었어요" if added else "이미 명단에 있는 이름이에요")


@app.post("/cell/members/{member_id}/update")
def cell_member_update(
    request: Request,
    member_id: int,
    name: str = Form(...),
    newcomer: str = Form(""),
    cell: int | None = Form(None),
    session: Session = Depends(get_session),
):
    the_cell = resolve_cell(request, session, cell)
    member = check_member(session, the_cell, member_id)
    new_name = name_key(name)[:NAME_MAX]
    if not new_name:
        return cell_roster_back(request, the_cell, "이름을 비워 둘 수 없어요")
    # Same name in one cell gets merged into one person at startup, so don't let a rename collide.
    clash = session.scalars(
        select(Member).where(Member.cell_id == the_cell.id, Member.id != member.id)
    ).all()
    if any(name_key(m.name) == new_name for m in clash):
        return cell_roster_back(request, the_cell, f"{new_name}은(는) 이미 이 순에 있는 이름이에요")
    member.name = new_name
    member.is_newcomer = bool(newcomer)
    session.commit()
    return cell_roster_back(request, the_cell, f"{new_name} 정보를 저장했어요")


@app.post("/cell/members/{member_id}/delete")
def cell_member_delete(
    request: Request, member_id: int, cell: int | None = Form(None), session: Session = Depends(get_session)
):
    the_cell = resolve_cell(request, session, cell)
    member = check_member(session, the_cell, member_id)
    member.active = False
    member.ended_on = today_kst()
    session.commit()
    return cell_roster_back(request, the_cell, f"{member.name}을(를) 명단에서 뺐어요. 지난 기록은 남아요")


@app.post("/admin/members/{member_id}/delete")
def member_delete(member_id: int, _: str = Depends(require_admin), session: Session = Depends(get_session)):
    member = session.get(Member, member_id)
    if member:
        member.active = False
        member.ended_on = today_kst()
        session.commit()
    return back("/admin/roster")
