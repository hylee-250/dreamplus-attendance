"""Claude API 연동. 키가 없으면 규칙 기반으로 간단히 나눠 주는 대체 모드로 동작합니다."""

import json
import logging
import re
from dataclasses import dataclass

import anthropic

from .config import settings
from .privacy import MASK_NOTE, Masker

RAW_MAX = 8000

log = logging.getLogger("app.ai")

ORGANIZE_SYSTEM = """당신은 교회 대학청년부 순장을 돕는 비서입니다.
순장이 순모임에서 받아 적은 기도제목 메모(카톡 복붙, 줄임말, 섞인 순서 등)를 순원별로 정리합니다.

규칙:
- 순원 명단에 있는 사람과 매칭하세요. 이름 일부·애칭으로 불러도 명단의 정확한 이름(기호)으로 바꿉니다.
- 명단에 없는 사람이면 메모에 적힌 이름을 그대로 쓰세요.
- 각 사람의 기도제목은 '- '로 시작하는 짧은 항목들로 씁니다. 한 항목은 한 가지 제목만 담습니다.
- 말투는 "~하도록", "~을 위해", "~할 수 있도록"처럼 기도제목에 쓰는 담백한 명사형 어미로 통일합니다.
- 본인이 말한 내용과 의도만 담고, 없는 내용·신앙적 해석·조언을 덧붙이지 마세요. 민감한 내용도 순화하거나 빼지 말고 그대로 정리합니다.
- 기도제목이 없는 사람은 결과에 넣지 마세요.
반드시 save_prayer_requests 도구로 결과를 제출하세요. 도구를 쓸 수 없으면 다른 말 없이
{"entries": [{"name": "이름", "prayer": "- 제목"}]} 형식의 JSON만 답하세요."""

ORGANIZE_TOOL = {
    "name": "save_prayer_requests",
    "description": "순원별로 정리한 기도제목을 저장합니다.",
    "input_schema": {
        "type": "object",
        "properties": {
            "entries": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "순원 이름(명단의 정확한 이름)"},
                        "prayer": {"type": "string", "description": "'- '로 시작하는 줄들로 된 기도제목"},
                    },
                    "required": ["name", "prayer"],
                },
            }
        },
        "required": ["entries"],
    },
}

SUMMARY_SYSTEM = """당신은 교회 대학청년부 다락방장을 돕는 비서입니다.
여러 순에서 올라온 한 주의 기도제목을 읽고 다락방장이 기도와 돌봄에 쓸 수 있도록 요약합니다.

다음 형식의 일반 텍스트로 답하세요(마크다운 기호 #, ** 는 쓰지 말고 아래 머리말과 '- ' 목록만 사용).

[이번 주 기도 흐름]
- 여러 사람에게 공통으로 보이는 주제 3~5개 (해당 인원 수와 함께)

[다락방 공동 기도제목]
- 함께 기도할 제목 3~5개

[돌봄이 필요해 보이는 지체]
- 이름(순): 이유 한 줄  (건강, 진로·취업, 관계, 신앙의 어려움 등 다락방장이 연락해 보면 좋을 경우만. 없으면 '- 없음')

사실만 바탕으로 쓰고, 없는 내용을 지어내지 마세요."""


class AIError(Exception):
    pass


@dataclass
class OrganizedEntry:
    name: str
    prayer: str
    member_id: int | None = None


def _masker(names) -> Masker:
    return Masker(names if settings.ai_mask_names else [])


def _system(prompt: str) -> str:
    return f"{prompt}\n\n{MASK_NOTE}" if settings.ai_mask_names else prompt


def _client() -> anthropic.Anthropic:
    return anthropic.Anthropic(api_key=settings.anthropic_api_key, timeout=90, max_retries=1)


def _explain(err: Exception) -> str:
    status = getattr(err, "status_code", None)
    detail = str(getattr(err, "message", "") or err)[:300]
    log.warning("Claude API error: %s status=%s detail=%s", type(err).__name__, status, detail)
    text = detail.lower()
    if isinstance(err, anthropic.APITimeoutError):
        return "Claude 응답이 너무 오래 걸려 멈췄어요. 메모를 조금 나눠서 다시 시도해 주세요."
    if isinstance(err, anthropic.APIConnectionError):
        return "서버에서 Claude(api.anthropic.com)에 연결하지 못했어요. 배포 서버의 외부 접속을 확인해 주세요."
    if status == 401:
        return "Claude API 키가 올바르지 않아요. ANTHROPIC_API_KEY 값(앞뒤 공백·따옴표 포함 여부)을 확인해 주세요."
    if "credit" in text or "billing" in text:
        return "Claude API 크레딧이 부족하거나 만료됐어요. console.anthropic.com의 Billing을 확인해 주세요."
    if status == 403:
        return f"이 API 키로는 Claude를 쓸 권한이 없어요. ({detail})"
    if status == 429:
        return "요청이 몰려 잠시 막혔어요. 조금 뒤에 다시 눌러 주세요."
    if status == 404 or (status == 400 and "model:" in text):
        return f"지정한 Claude 모델을 쓸 수 없어요. CLAUDE_MODEL·CLAUDE_REPORT_MODEL 값을 확인해 주세요. ({detail})"
    if status == 400:
        return f"Claude가 요청을 거부했어요. 개발자에게 아래 내용을 전달해 주세요. ({detail})"
    if status and status >= 500:
        return "Claude 서버가 잠시 불안정해요. 조금 뒤에 다시 눌러 주세요."
    return f"Claude API 호출에 실패했어요. ({type(err).__name__} {status or ''}: {detail})"


def _model_unavailable(err: anthropic.APIError) -> bool:
    status = getattr(err, "status_code", None)
    return status == 404 or (status == 400 and "model" in str(err).lower())


def _create(*, model: str | None = None, fallback: str | None = None, **kwargs):
    models = [model or settings.claude_model]
    fallback = fallback if model else settings.claude_fallback_model
    if fallback and fallback not in models:
        models.append(fallback)
    try:
        for i, model in enumerate(models):
            try:
                return _client().messages.create(model=model, **kwargs)
            except anthropic.APIError as err:
                if i + 1 < len(models) and _model_unavailable(err):
                    log.warning("Model %s unavailable, retrying with %s: %s", model, models[i + 1], err)
                    continue
                raise
    except anthropic.APIError as err:
        raise AIError(_explain(err)) from err
    except Exception as err:  # SDK/transport errors outside APIError still need a readable message
        log.exception("Unexpected Claude client error")
        raise AIError(_explain(err)) from err


def check_connection() -> str:
    """아주 짧은 요청으로 키·크레딧·모델을 확인합니다. 실패하면 AIError."""
    if not settings.ai_enabled:
        raise AIError("ANTHROPIC_API_KEY가 설정되지 않았어요.")
    msg = _create(max_tokens=5, messages=[{"role": "user", "content": "ping"}])
    return f"연결 정상 · 모델 {getattr(msg, 'model', settings.claude_model)}"


def match_name(name: str, roster: dict[str, int]) -> int | None:
    name = name.strip()
    if name in roster:
        return roster[name]
    name = re.sub(r"\s*(형|누나|언니|오빠|님|이)$", "", name)
    if name in roster:
        return roster[name]
    candidates = [mid for full, mid in roster.items() if len(name) >= 2 and full.endswith(name)]
    return candidates[0] if len(candidates) == 1 else None


def organize_prayers(raw: str, roster: dict[str, int]) -> tuple[list[OrganizedEntry], bool]:
    """(정리 결과, Claude 사용 여부)를 돌려줍니다."""
    raw = raw.strip()[:RAW_MAX]
    if not raw:
        return [], False
    if not settings.ai_enabled:
        return _organize_locally(raw, roster), False

    masker = _masker(roster)
    names = ", ".join(masker.mask(n) for n in roster) or "(명단 없음)"
    # Newer models reject a forced tool_choice, so the prompt asks for the tool and JSON text is the fallback.
    msg = _create(
        max_tokens=4000,
        system=_system(ORGANIZE_SYSTEM),
        tools=[ORGANIZE_TOOL],
        messages=[{"role": "user", "content": f"순원 명단: {names}\n\n<메모>\n{masker.mask(raw)}\n</메모>"}],
    )

    items: list = []
    for block in msg.content:
        if block.type == "tool_use":
            items.extend((block.input or {}).get("entries", []))
    if not items:
        text = "".join(getattr(b, "text", "") for b in msg.content if b.type == "text")
        items = _entries_from_text(text)
    entries: list[OrganizedEntry] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = masker.person_of(str(item.get("name", "")))[:20].strip()
        prayer = masker.unmask(str(item.get("prayer", ""))).strip()
        if name and prayer:
            entries.append(OrganizedEntry(name, prayer, match_name(name, roster)))
    if not entries:
        raise AIError("기도제목을 찾지 못했어요. 이름과 내용을 함께 적어 주세요.")
    return entries, True


def _entries_from_text(text: str) -> list:
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        return []
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return []
    return data.get("entries", []) if isinstance(data, dict) else []


def _organize_locally(raw: str, roster: dict[str, int]) -> list[OrganizedEntry]:
    """'이름: 내용' 줄을 기준으로 나눕니다. 이름 줄 뒤에 오는 줄은 같은 사람의 제목으로 붙입니다."""
    entries: list[OrganizedEntry] = []
    current: OrganizedEntry | None = None
    head = re.compile(r"^\s*[\[(<]?([가-힣A-Za-z]{2,10})[\])>]?\s*[:：\-–]\s*(.*)$")
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        m = head.match(line)
        mid = match_name(m.group(1), roster) if m else None
        if m and (mid is not None or not roster or len(m.group(1)) <= 4):
            current = OrganizedEntry(m.group(1) if mid is None else _name_of(mid, roster), "", mid)
            entries.append(current)
            line = m.group(2).strip()
            if not line:
                continue
        elif line in roster or match_name(line, roster) is not None:
            mid = match_name(line, roster)
            current = OrganizedEntry(_name_of(mid, roster), "", mid)
            entries.append(current)
            continue
        if current is None:
            current = OrganizedEntry("이름 미확인", "", None)
            entries.append(current)
        for part in re.split(r"\s*(?:\d+[.)]|[•·])\s*", line):
            part = part.strip(" -")
            if part:
                current.prayer += f"- {part}\n"
    for e in entries:
        e.prayer = e.prayer.strip()
    return [e for e in entries if e.prayer]


def _name_of(member_id: int | None, roster: dict[str, int]) -> str:
    return next((n for n, i in roster.items() if i == member_id), "")


def summarize_prayers(
    day_label: str, groups: list[tuple[str, list[tuple[str, str]]]], names: list[str] | None = None
) -> str:
    if not settings.ai_enabled:
        raise AIError("ANTHROPIC_API_KEY가 설정되지 않아 AI 요약을 쓸 수 없어요.")
    masker = _masker([name for _, items in groups for name, _ in items] + list(names or []))
    body_parts = []
    for cell_name, items in groups:
        for name, content in items:
            body_parts.append(f"{name}({cell_name}):\n{content.strip()}")
    if not body_parts:
        raise AIError("이 날짜에 저장된 기도제목이 아직 없어요.")
    body = masker.mask("\n\n".join(body_parts))[:60000]
    msg = _create(
        max_tokens=2500,
        system=_system(SUMMARY_SYSTEM),
        messages=[{"role": "user", "content": f"{day_label} 기도제목입니다.\n\n{body}"}],
    )
    text = masker.unmask("".join(b.text for b in msg.content if b.type == "text")).strip()
    if not text:
        raise AIError("요약 결과가 비어 있어요. 다시 시도해 주세요.")
    return text


MEMBER_REPORT_SYSTEM = """당신은 교회 대학청년부 순장과 다락방장을 돕는 비서입니다.
한 순원에 대해 이번 달 기록(출석, 기도제목, 순보고서, 순장이 남긴 근황)과 이전 몇 달의 기록을 읽고,
순장이 이 지체를 돌보고 기도하는 데 쓸 수 있는 월간 리포트를 씁니다.

다음 형식의 일반 텍스트로 답하세요(마크다운 기호 #, ** 는 쓰지 말고 아래 머리말과 '- ' 목록만 사용).

[한눈에 보기]
두세 문장으로 이번 달 이 지체의 모습

[출석과 참여]
- 이번 달 출석과 지난달들과 비교한 흐름

[기도제목의 흐름]
- 이번 달 기도제목의 핵심과, 이전 달부터 이어지거나 달라진 점

[변화와 근황]
- 순보고서·근황에서 보이는 변화 (좋아진 점, 새로 생긴 어려움)

[돌봄 포인트]
- 순장이 이번 달 해 볼 만한 구체적인 돌봄 1~3개 (연락, 만남, 기도 등)

[함께 기도할 제목]
- 2~3개

규칙:
- 주어진 기록에 있는 사실만 쓰고, 없는 내용이나 추측·진단·평가를 지어내지 마세요.
- 기록이 적으면 적다고 솔직히 쓰고 짧게 마무리하세요.
- 따뜻하고 담백한 말투로, 이 지체를 판단하지 않는 표현을 쓰세요."""


def member_report(member_label: str, context: str, names: list[str]) -> tuple[str, str]:
    """(리포트, 실제로 쓴 모델)을 돌려줍니다. names는 기록에 나올 수 있는 모든 이름(가릴 대상)."""
    if not settings.ai_enabled:
        raise AIError("ANTHROPIC_API_KEY가 설정되지 않아 AI 리포트를 만들 수 없어요.")
    masker = _masker(names)
    msg = _create(
        model=settings.claude_report_model,
        fallback=settings.claude_model,
        max_tokens=2000,
        system=_system(MEMBER_REPORT_SYSTEM),
        messages=[
            {"role": "user", "content": masker.mask(f"{member_label}의 기록입니다.\n\n{context[:40000]}")}
        ],
    )
    text = masker.unmask("".join(b.text for b in msg.content if b.type == "text")).strip()
    if not text:
        raise AIError("리포트 결과가 비어 있어요. 다시 시도해 주세요.")
    return text, getattr(msg, "model", settings.claude_report_model)
