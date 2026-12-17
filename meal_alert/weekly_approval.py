"""Recognize short weekly approvals without interpreting ordinary sentences."""

import re
import unicodedata
from dataclasses import dataclass
from typing import Literal

WeeklyKind = Literal["plan", "shopping", "both"]
CardKind = Literal["plan", "shopping"]


@dataclass(frozen=True)
class WeeklyTarget:
    draft_id: int
    kind: CardKind


@dataclass(frozen=True)
class Approval:
    kind: WeeklyKind | None
    draft_id: int | None


ASSENT = r"(?:ㅇㅋ|오케이|ok|좋아(?:요)?|네|예|넵|응)"
COMMAND = re.compile(
    rf"(?:(?:{ASSENT}|아[.!。！,~]+)[.!。！,~]*)?"
    r"(?:(?P<first>[0-9]{1,9})(?:번)?)?"
    r"(?P<target>둘다|계획이랑장보기|계획과장보기|(?:주간)?계획|(?:주간)?장보기(?:도)?)?"
    rf"(?:승인|(?<=[기도]){ASSENT})"
    r"(?:(?P<last>[0-9]{1,9})(?:번)?)?"
    rf"(?:[.!。！,~]*{ASSENT})?[.!。！,~]*"
)
JUST_ASSENT = re.compile(rf"{ASSENT}[.!。！~]*")


def parse_approval(text: str, *, replying: bool = False) -> Approval | None:
    value = "".join(unicodedata.normalize("NFKC", text).casefold().split())
    # Normalization maps the compatibility jamo in ㅇㅋ to modern jamo.
    value = value.replace("ᄋᄏ", "ㅇㅋ")
    if replying and JUST_ASSENT.fullmatch(value):
        return Approval(None, None)
    match = COMMAND.fullmatch(value)
    if match is None or (match["first"] and match["last"]):
        return None
    target = match["target"] or ""
    kind: WeeklyKind | None = None
    if target in ("둘다", "계획이랑장보기", "계획과장보기"):
        kind = "both"
    elif "장보기" in target:
        kind = "shopping"
    elif target:
        kind = "plan"
    draft = match["first"] or match["last"]
    return Approval(kind, int(draft) if draft else None)


SHOP_ACTION = re.compile(r"\s*(빼기|추가)\s*[:：]\s*")
SHOP_ITEM = re.compile(r"[가-힣a-zA-Z0-9][가-힣a-zA-Z0-9 ()·-]{0,39}")


def parse_shopping_edit(text: str) -> tuple[list[str], list[str], list[str]]:
    pieces = SHOP_ACTION.split(text.strip())
    removed: list[str] = []
    added: list[str] = []
    unknown = [pieces[0].rstrip(",").strip()] if pieces[0].rstrip(",").strip() else []
    for command, items in zip(pieces[1::2], pieces[2::2], strict=True):
        target = removed if command == "빼기" else added
        for item in re.split(r"[,\n]", items.rstrip().rstrip(",")):
            name = " ".join(item.split())
            if SHOP_ITEM.fullmatch(name):
                target.append(name)
            elif name:
                unknown.append(name)
        if not items.strip().strip(","):
            unknown.append(command)
    return removed, added, unknown
