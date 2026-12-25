"""Scoring for one investigation: was the diagnosis right, and was it grounded in what the
tools actually returned."""

import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from typing import Any

NUMBER = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?(?=(?:ms|s|m|h|min|MB|GB|KB|mb|gb|kb)?(?!\w))")
ANY_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")
TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ][\d:.]+(?:Z|[+-]\d{2}:?\d{2})?)?")
THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}\b)")


@dataclass
class Score:
    service_correct: bool
    category_correct: bool
    commit_correct: bool
    fix_correct: bool

    @property
    def diagnosis_correct(self) -> bool:
        return self.service_correct and self.category_correct and self.commit_correct

    @property
    def fully_correct(self) -> bool:
        return self.diagnosis_correct and self.fix_correct

    def as_dict(self) -> dict[str, bool]:
        return {
            **asdict(self),
            "diagnosis_correct": self.diagnosis_correct,
            "fully_correct": self.fully_correct,
        }


def score(
    root_cause: dict[str, Any] | None,
    fix: dict[str, Any] | None,
    truth: dict[str, Any],
    acceptable_fixes: Iterable[str],
) -> Score:
    rc = root_cause or {}
    fx = fix or {}
    return Score(
        service_correct=rc.get("service") == truth["service"],
        category_correct=rc.get("category") == truth["category"],
        commit_correct=(rc.get("culprit_commit") or None) == truth.get("culprit_commit"),
        fix_correct=fx.get("action") in set(acceptable_fixes)
        and fx.get("target") == truth["service"],
    )


@dataclass
class Grounding:
    """Whether evidence quotes the tools: each evidence item must name a tool the agent
    really called, and each number it states must appear in what that agent's tools
    returned (or in the alert and task it was given).

    This catches invented or misquoted numbers. It cannot catch a wrong claim that has no
    number in it ("payments had the lowest error rate"); those still need a human look."""

    evidence: int = 0
    evidence_tool_called: int = 0
    numbers: int = 0
    numbers_grounded: int = 0
    ungrounded: list[str] = field(default_factory=list)

    def add(self, other: "Grounding") -> None:
        self.evidence += other.evidence
        self.evidence_tool_called += other.evidence_tool_called
        self.numbers += other.numbers
        self.numbers_grounded += other.numbers_grounded
        self.ungrounded += other.ungrounded


def numbers_in(text: str) -> list[str]:
    """Numbers stated in prose. Timestamps and numbers inside names (p95, 5xx) are skipped,
    and thousands separators are dropped."""
    text = THOUSANDS.sub("", TIMESTAMP.sub(" ", text))
    return [m.group() for m in NUMBER.finditer(text)]


def known_numbers(texts: Iterable[str]) -> set[float]:
    found: set[float] = set()
    for text in texts:
        for m in ANY_NUMBER.finditer(THOUSANDS.sub("", text)):
            try:
                found.add(float(m.group()))
            except ValueError:
                continue
    return found


def is_grounded(stated: str, known: set[float]) -> bool:
    """A stated number matches a known one at the precision it was written with, also
    after a unit change the model may make: ratio and percentage, seconds and ms."""
    value = float(stated)
    digits = len(stated.split(".")[1]) if "." in stated else 0
    for k in known:
        for candidate in (k, k * 100, k / 100, k * 1000, k / 1000):
            if round(candidate, digits) == round(value, digits):
                return True
    return False


def grounding(
    evidence: list[dict[str, Any]], called_tools: set[str], tool_texts: list[str], context: str
) -> Grounding:
    known = known_numbers([*tool_texts, context])
    g = Grounding()
    for item in evidence:
        g.evidence += 1
        tool = str(item.get("tool", ""))
        if tool in called_tools:
            g.evidence_tool_called += 1
        else:
            g.ungrounded.append(f"cites {tool!r}, which was not called")
        observation = str(item.get("observation", ""))
        for n in numbers_in(observation):
            g.numbers += 1
            if is_grounded(n, known):
                g.numbers_grounded += 1
            else:
                g.ungrounded.append(f"{n} in: {observation[:160]}")
    return g


def numbers_grounding(text: str, known_texts: list[str]) -> Grounding:
    """Numbers in free text (the RCA explanation) checked against everything the tools
    returned in the incident."""
    known = known_numbers(known_texts)
    g = Grounding()
    for n in numbers_in(text):
        g.numbers += 1
        if is_grounded(n, known):
            g.numbers_grounded += 1
        else:
            g.ungrounded.append(f"{n} in RCA: {text[:160]}")
    return g
