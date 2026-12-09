"""AI에 보내기 전에 순원 이름을 기호로 바꾸고, 돌아온 글에서 다시 이름으로 되돌립니다."""

import re
from collections.abc import Iterable

# A given name only counts as a name when it stands alone or carries one of these endings,
# so words that happen to share a given name ('하늘의 소망' vs '하늘이는') are mostly left alone.
_ENDINGS = (
    "이랑|이는|이가|이도|이의|이를|이한테|이에게|에게|한테|누나|언니|오빠|선배|후배|"
    "이|형|님|은|는|가|도|랑|의|를|을|과|와"
)
_TOKEN = re.compile(r"\[?([Ppn])(\d+)\]?")

MASK_NOTE = (
    "개인정보 보호를 위해 사람 이름은 [P1], [p1] 같은 기호로 바뀌어 있습니다. "
    "[P1]은 성까지 쓴 이름, [p1]은 같은 사람을 이름만 부른 것입니다. "
    "[n1]처럼 n으로 시작하는 기호는 같은 이름을 쓰는 사람이 여럿이라 누구인지 정해지지 않은 이름입니다. "
    "답에서도 사람을 가리킬 때는 이 기호를 대괄호까지 그대로 쓰고, 실제 이름을 추측하지 마세요."
)


class Masker:
    def __init__(self, names: Iterable[str]):
        full = sorted({n.strip() for n in names if len(n.strip()) >= 2}, key=lambda n: (-len(n), n))
        self.full = {name: i + 1 for i, name in enumerate(full)}
        given_owners: dict[str, list[str]] = {}
        for name in full:
            given = name[1:]
            if len(name) >= 3 and len(given) >= 2 and given not in self.full:
                given_owners.setdefault(given, []).append(name)
        self.given: dict[str, str] = {}
        self.restore: dict[str, str] = {f"P{i}": name for name, i in self.full.items()}
        self.person: dict[str, str] = dict(self.restore)
        shared = 0
        for given, owners in sorted(given_owners.items(), key=lambda kv: (-len(kv[0]), kv[0])):
            if len(owners) == 1:
                key = f"p{self.full[owners[0]]}"
                self.person[key] = owners[0]
            else:
                shared += 1
                key = f"n{shared}"
            self.given[given] = key
            self.restore[key] = given
        self._full_re = re.compile("|".join(map(re.escape, full))) if full else None
        self._given_re = (
            re.compile(
                r"(?<![가-힣])("
                + "|".join(map(re.escape, sorted(self.given, key=len, reverse=True)))
                + rf")(?=(?:{_ENDINGS})?(?![가-힣]))"
            )
            if self.given
            else None
        )

    def mask(self, text: str) -> str:
        if self._full_re:
            text = self._full_re.sub(lambda m: f"[P{self.full[m.group(0)]}]", text)
        if self._given_re:
            text = self._given_re.sub(lambda m: f"[{self.given[m.group(1)]}]", text)
        return text

    def unmask(self, text: str) -> str:
        return _TOKEN.sub(lambda m: self.restore.get(m.group(1) + m.group(2), m.group(0)), text)

    def person_of(self, text: str) -> str:
        """결과의 이름 칸이 기호 하나면 그 사람의 전체 이름으로 바꿉니다."""
        m = _TOKEN.fullmatch(text.strip())
        if m:
            return self.person.get(m.group(1) + m.group(2), self.restore.get(m.group(1) + m.group(2), text))
        return self.unmask(text)
