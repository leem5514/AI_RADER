"""스냅샷 diff. 정규화 → 노이즈 줄 제거 → 줄 단위 비교."""

import difflib
import hashlib
import re
from dataclasses import dataclass

# 모든 페이지에 공통으로 적용하는 노이즈 패턴
DEFAULT_IGNORE = [
    r"^(last )?updated( on)?[: ]",
    r"^©",
    r"^copyright",
    r"^was this page helpful",
    r"^(skip to|jump to) (main )?content",
]


MAX_LINE_CHARS = 400


@dataclass
class DiffResult:
    added: list[str]
    removed: list[str]
    unified: str

    def as_llm_input(self, max_chars: int) -> str:
        """
        추가된 줄이 가장 중요하므로 먼저 넣고, 길이 예산을 나눠 쓴다.
        (v1.0 은 삭제 줄을 먼저 넣고 통째로 잘라서, 삭제가 길면 추가 줄이 사라졌다)
        남는 예산은 다음 구역으로 넘긴다.
        """
        sections = [
            ("## Added lines", [f"+ {l}" for l in self.added], 0.55),
            ("## Removed lines", [f"- {l}" for l in self.removed], 0.30),
            ("## Unified diff (context)", self.unified.split("\n"), 0.15),
        ]
        out, carry = [], 0
        for title, lines, share in sections:
            budget = int(max_chars * share) + carry
            body, used, kept = [], len(title) + 2, 0
            for line in lines:
                if len(line) > MAX_LINE_CHARS:  # 긴 줄 하나가 뒤의 변경을 밀어내지 않게
                    line = line[:MAX_LINE_CHARS] + " …(line truncated)"
                if used + len(line) + 1 > budget:
                    break
                body.append(line)
                used += len(line) + 1
                kept += 1
            if kept < len(lines):
                body.append(f"... ({len(lines) - kept} more lines truncated)")
            out.append(title + "\n" + ("\n".join(body) or "(none)"))
            carry = max(0, budget - used)
        return "\n\n".join(out)[:max_chars]


def normalize_lines(text: str, ignore_patterns: list[str] | None = None) -> list[str]:
    pats = [re.compile(p, re.IGNORECASE) for p in DEFAULT_IGNORE + (ignore_patterns or [])]
    out = []
    for raw in text.split("\n"):
        line = " ".join(raw.split())  # 공백 정규화
        if not line:
            continue
        if any(p.search(line) for p in pats):
            continue
        out.append(line)
    return out


def content_hash(lines: list[str]) -> str:
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def compute_diff(old_text: str, new_text: str,
                 ignore_patterns: list[str] | None = None) -> DiffResult | None:
    old = normalize_lines(old_text, ignore_patterns)
    new = normalize_lines(new_text, ignore_patterns)
    if old == new:
        return None
    udiff = list(difflib.unified_diff(old, new, fromfile="before", tofile="after",
                                      lineterm="", n=2))
    added = [l[1:] for l in udiff if l.startswith("+") and not l.startswith("+++")]
    removed = [l[1:] for l in udiff if l.startswith("-") and not l.startswith("---")]
    if not added and not removed:
        return None
    return DiffResult(added=added, removed=removed, unified="\n".join(udiff))
