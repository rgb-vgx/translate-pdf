"""Placeholder registry — bảo vệ nội dung không được dịch.

Thiết kế: docs/06-translation.md §4

Bất biến quan trọng nhất: `restore()` KHÔNG phải thao tác chuỗi. Nó dựng lại
`list[Inline]` và trả về CHÍNH object gốc cho phần được bảo vệ. Nghĩa là công thức
sau khi dịch là chính object công thức ban đầu — không tồn tại đường nào để nó
bị LLM sửa đổi.

Nguyên tắc P6 áp dụng ở đây dưới dạng: nếu LLM làm mất placeholder, ta CHÈN LẠI
nội dung được bảo vệ (vào cuối câu) và gắn cờ, thay vì để nó biến mất.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Sequence

from app.domain.ir.enums import IssueCode, ProtectedKind, Severity
from app.domain.ir.inline import (
    Inline,
    InlineCitation,
    InlineCode,
    InlineCrossRef,
    InlineFootnoteMark,
    InlineLineBreak,
    InlineLink,
    InlineMath,
    InlineText,
)
from app.domain.ir.models import Issue

# --------------------------------------------------------------------------- #
# Format token
# --------------------------------------------------------------------------- #

OPEN, CLOSE = "⟦", "⟧"  # ⟦ ⟧ — gần như không xuất hiện trong tài liệu thật

#: Ký tự viết tắt cho từng loại. Ngắn để tiết kiệm token, và mang nghĩa để LLM
#: hiểu placeholder LÀ GÌ (giảm rõ rệt tỉ lệ model tự ý xoá nó).
KIND_PREFIX: dict[ProtectedKind, str] = {
    ProtectedKind.MATH_INLINE: "M",
    ProtectedKind.MATH_DISPLAY: "D",
    ProtectedKind.CODE: "K",
    ProtectedKind.URL: "U",
    ProtectedKind.EMAIL: "E",
    ProtectedKind.CITATION: "C",
    ProtectedKind.CROSS_REF: "R",
    ProtectedKind.IDENTIFIER: "I",
    ProtectedKind.NUMBER_UNIT: "N",
    ProtectedKind.FOOTNOTE_MARK: "F",
    ProtectedKind.GLOSSARY_TERM: "G",
    ProtectedKind.VERBATIM: "V",
}

KIND_HINT_VI: dict[ProtectedKind, str] = {
    ProtectedKind.MATH_INLINE: "công thức toán",
    ProtectedKind.MATH_DISPLAY: "công thức hiển thị",
    ProtectedKind.CODE: "đoạn mã",
    ProtectedKind.URL: "địa chỉ web",
    ProtectedKind.EMAIL: "email",
    ProtectedKind.CITATION: "trích dẫn",
    ProtectedKind.CROSS_REF: "tham chiếu chéo",
    ProtectedKind.IDENTIFIER: "định danh/tên riêng",
    ProtectedKind.NUMBER_UNIT: "số liệu",
    ProtectedKind.FOOTNOTE_MARK: "dấu chú thích",
    ProtectedKind.GLOSSARY_TERM: "thuật ngữ bắt buộc",
    ProtectedKind.VERBATIM: "giữ nguyên",
}

_PREFIXES = "".join(sorted(set(KIND_PREFIX.values())))

STRICT_RE = re.compile(rf"{OPEN}([{_PREFIXES}]\d{{1,3}}){CLOSE}")

#: LLM đôi khi trả về `[[M1]]`, `⟦ M1 ⟧`, `〔M1〕`, `<M1>`, `⟦m1⟧`. Nếu restore chỉ
#: chấp nhận đúng một dạng thì tỉ lệ retry cao vô ích. Parser khoan dung có chủ đích.
TOLERANT_RE = re.compile(
    rf"[{OPEN}\[\{{〔<【]{{1,2}}\s*([{_PREFIXES}{_PREFIXES.lower()}])\s*[-_ ]?\s*(\d{{1,3}})\s*"
    rf"[{CLOSE}\]\}}〕>】]{{1,2}}"
)

#: Nhãn tham chiếu chéo theo locale. Giữ số, bản địa hoá nhãn — nhất quán 100%,
#: và đổi quy ước dịch chỉ cần sửa bảng này.
CROSSREF_LABELS: dict[str, dict[str, str]] = {
    "vi": {
        "figure": "Hình",
        "table": "Bảng",
        "section": "Mục",
        "equation": "Phương trình",
        "algorithm": "Thuật toán",
        "listing": "Đoạn mã",
        "appendix": "Phụ lục",
    },
    "en": {
        "figure": "Figure",
        "table": "Table",
        "section": "Section",
        "equation": "Equation",
        "algorithm": "Algorithm",
        "listing": "Listing",
        "appendix": "Appendix",
    },
}


# --------------------------------------------------------------------------- #
# Nhận diện protected content trong text thường
# --------------------------------------------------------------------------- #

URL_RE = re.compile(r"\bhttps?://[^\s<>\"'）)\]]+|\bwww\.[^\s<>\"'）)\]]+", re.I)
EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
DOI_RE = re.compile(r"\b10\.\d{4,9}/[-._;()/:\w]+\b", re.I)
CITATION_BRACKET_RE = re.compile(r"\[\s*\d{1,3}(?:\s*[,–-]\s*\d{1,3})*\s*\]")
#: "(Vaswani et al., 2017)", "(Smith and Jones, 2020)", "(Lee, 2019; Kim, 2021)".
#: Số lần lặp bị chặn cứng ({0,2}) để tránh catastrophic backtracking trên input
#: không tin cậy — PDF là untrusted input, regex cũng là bề mặt tấn công.
CITATION_AUTHOR_RE = re.compile(
    r"\([A-Z][A-Za-z'’.-]+"
    r"(?:\s+(?:et\s+al\.?|and|&)(?:\s+[A-Z][A-Za-z'’.-]+)?){0,2}"
    r",\s*\d{4}[a-z]?"
    r"(?:\s*;\s*[^()]{3,80})?\)"
)
CROSSREF_RE = re.compile(
    r"\b(Figure|Fig\.?|Table|Section|Sec\.?|Equation|Eq\.?|Algorithm|Alg\.?|Listing|Appendix)"
    r"\s*\(?(\d+(?:\.\d+)*|[A-Z](?:\.\d+)*)\)?",
)
NUMBER_UNIT_RE = re.compile(
    r"\b\d+(?:[.,]\d+)?(?:\s*[×x]\s*10\^?-?\d+|[eE][-+]?\d+)?"
    r"(?:\s*(?:%|ms|s|min|h|GB|MB|KB|TB|GHz|MHz|px|pt|dpi|BLEU|ROUGE|F1|dB|K|M|B))\b"
)

_REF_KIND_MAP = {
    "figure": "figure", "fig": "figure", "fig.": "figure",
    "table": "table",
    "section": "section", "sec": "section", "sec.": "section",
    "equation": "equation", "eq": "equation", "eq.": "equation",
    "algorithm": "algorithm", "alg": "algorithm", "alg.": "algorithm",
    "listing": "listing",
    "appendix": "appendix",
}


# --------------------------------------------------------------------------- #
# Registry
# --------------------------------------------------------------------------- #


@dataclass
class Placeholder:
    token: str
    kind: ProtectedKind
    #: object Inline gốc — restore trả về CHÍNH object này
    payload: Inline
    #: text gốc, chỉ để log/debug
    raw: str = ""


@dataclass
class ProtectedText:
    """Kết quả của protect(): chuỗi gửi cho LLM + registry để restore."""

    text: str
    placeholders: dict[str, Placeholder] = field(default_factory=dict)

    @property
    def hints(self) -> dict[str, str]:
        """token -> mô tả ngắn, chèn vào prompt để LLM hiểu placeholder là gì."""
        return {t: KIND_HINT_VI[p.kind] for t, p in self.placeholders.items()}

    def token_counts(self) -> dict[str, int]:
        return {t: self.text.count(t) for t in self.placeholders}


class PlaceholderRegistry:
    """Sinh token duy nhất trong phạm vi một translation unit.

    Đếm riêng theo từng prefix để token ngắn: M1, M2, C1, U1 thay vì P1..P9.
    """

    def __init__(self) -> None:
        self._counters: dict[str, int] = {}
        self._items: dict[str, Placeholder] = {}

    def add(self, kind: ProtectedKind, payload: Inline, raw: str = "") -> str:
        prefix = KIND_PREFIX[kind]
        n = self._counters.get(prefix, 0) + 1
        self._counters[prefix] = n
        token = f"{OPEN}{prefix}{n}{CLOSE}"
        self._items[token] = Placeholder(token=token, kind=kind, payload=payload, raw=raw)
        return token

    @property
    def items(self) -> dict[str, Placeholder]:
        return self._items


# --------------------------------------------------------------------------- #
# protect
# --------------------------------------------------------------------------- #


def protect(
    content: Sequence[Inline],
    *,
    protect_numbers: bool = False,
    identifiers: Iterable[str] = (),
    glossary_enforced: dict[str, str] | None = None,
) -> ProtectedText:
    """Chuyển inline stream thành chuỗi phẳng có placeholder.

    `protect_numbers` mặc định TẮT: bảo vệ mọi số làm câu tiếng Việt cứng và
    tăng số placeholder lên rất nhiều. Bật khi tài liệu nhiều số liệu và đã đo
    thấy LLM làm hỏng chúng.
    """
    reg = PlaceholderRegistry()
    parts: list[str] = []

    for run in content:
        match run:
            case InlineText():
                parts.append(
                    _protect_plain(
                        run.text,
                        reg,
                        protect_numbers=protect_numbers,
                        identifiers=identifiers,
                        glossary_enforced=glossary_enforced or {},
                    )
                )
            case InlineMath():
                kind = ProtectedKind.MATH_DISPLAY if run.display else ProtectedKind.MATH_INLINE
                parts.append(reg.add(kind, run, run.latex or run.source_glyphs or ""))
            case InlineCode():
                parts.append(reg.add(ProtectedKind.CODE, run, run.text))
            case InlineCitation():
                parts.append(reg.add(ProtectedKind.CITATION, run, run.raw))
            case InlineCrossRef():
                parts.append(reg.add(ProtectedKind.CROSS_REF, run, run.raw))
            case InlineFootnoteMark():
                parts.append(reg.add(ProtectedKind.FOOTNOTE_MARK, run, run.marker))
            case InlineLink():
                # Text hiển thị ĐƯỢC dịch; chỉ URI được bảo vệ. Ta giữ nguyên cả
                # run và cho LLM thấy text, rồi ghép lại URI khi restore.
                parts.append(reg.add(ProtectedKind.URL, run, run.uri))
            case InlineLineBreak():
                parts.append("\n")

    return ProtectedText(text="".join(parts), placeholders=reg.items)


def _protect_plain(
    text: str,
    reg: PlaceholderRegistry,
    *,
    protect_numbers: bool,
    identifiers: Iterable[str],
    glossary_enforced: dict[str, str],
) -> str:
    """Bảo vệ các mẫu nằm lẫn trong text thường.

    Thứ tự quan trọng: mẫu dài/cụ thể trước mẫu ngắn/tổng quát, nếu không
    URL sẽ bị NUMBER_UNIT cắn mất một phần.
    """
    spans: list[tuple[int, int, ProtectedKind, Inline, str]] = []

    def collect(rx: re.Pattern[str], kind: ProtectedKind, make) -> None:
        for m in rx.finditer(text):
            if any(not (m.end() <= s or m.start() >= e) for s, e, *_ in spans):
                continue  # đã bị mẫu trước chiếm chỗ
            spans.append((m.start(), m.end(), kind, make(m), m.group(0)))

    collect(URL_RE, ProtectedKind.URL, lambda m: InlineLink(text=m.group(0), uri=m.group(0)))
    collect(DOI_RE, ProtectedKind.URL, lambda m: InlineLink(text=m.group(0), uri=m.group(0)))
    collect(EMAIL_RE, ProtectedKind.EMAIL, lambda m: InlineText(text=m.group(0)))
    collect(CITATION_AUTHOR_RE, ProtectedKind.CITATION, lambda m: InlineCitation(raw=m.group(0)))
    collect(CITATION_BRACKET_RE, ProtectedKind.CITATION, lambda m: InlineCitation(raw=m.group(0)))
    collect(
        CROSSREF_RE,
        ProtectedKind.CROSS_REF,
        lambda m: InlineCrossRef(
            raw=m.group(0),
            ref_kind=_REF_KIND_MAP.get(m.group(1).lower().rstrip("."), "section"),  # type: ignore[arg-type]
            number=m.group(2),
        ),
    )
    for term, target in glossary_enforced.items():
        collect(
            re.compile(rf"\b{re.escape(term)}\b", re.I),
            ProtectedKind.GLOSSARY_TERM,
            lambda m, _t=target: InlineText(text=_t),
        )
    for ident in identifiers:
        collect(
            re.compile(rf"\b{re.escape(ident)}\b"),
            ProtectedKind.IDENTIFIER,
            lambda m: InlineText(text=m.group(0)),
        )
    if protect_numbers:
        collect(NUMBER_UNIT_RE, ProtectedKind.NUMBER_UNIT, lambda m: InlineText(text=m.group(0)))

    if not spans:
        return text

    spans.sort(key=lambda s: s[0])
    out: list[str] = []
    cursor = 0
    for start, end, kind, payload, raw in spans:
        out.append(text[cursor:start])
        out.append(reg.add(kind, payload, raw))
        cursor = end
    out.append(text[cursor:])
    return "".join(out)


# --------------------------------------------------------------------------- #
# verify + restore
# --------------------------------------------------------------------------- #


@dataclass
class RestoreResult:
    content: list[Inline]
    issues: list[Issue] = field(default_factory=list)
    repaired: bool = False

    @property
    def ok(self) -> bool:
        return not any(i.severity is Severity.ERROR for i in self.issues)


def verify(protected: ProtectedText, translated: str) -> list[Issue]:
    """Kiểm tra toàn vẹn placeholder TRƯỚC khi restore.

    Gọi hàm này để quyết định có retry hay không; restore() vẫn chạy được kể cả
    khi có lỗi (nó sẽ tự sửa và gắn cờ).
    """
    issues: list[Issue] = []
    found_strict = STRICT_RE.findall(translated)
    counts: dict[str, int] = {}
    for name in found_strict:
        counts[f"{OPEN}{name}{CLOSE}"] = counts.get(f"{OPEN}{name}{CLOSE}", 0) + 1

    for token in protected.placeholders:
        expected = protected.text.count(token)
        actual = counts.get(token, 0)
        if actual == expected:
            continue
        if actual == 0 and _find_tolerant(translated, token) is not None:
            issues.append(
                Issue(code=IssueCode.PLACEHOLDER_MUTATED, severity=Severity.WARNING,
                      message=f"{token} bị biến dạng nhưng vẫn khôi phục được")
            )
        elif actual == 0:
            issues.append(
                Issue(code=IssueCode.PLACEHOLDER_LOST, severity=Severity.ERROR,
                      message=f"{token} biến mất khỏi bản dịch")
            )
        elif actual > expected:
            issues.append(
                Issue(code=IssueCode.PLACEHOLDER_DUPLICATED, severity=Severity.ERROR,
                      message=f"{token} xuất hiện {actual} lần, mong đợi {expected}")
            )

    unknown = {f"{OPEN}{n}{CLOSE}" for n in found_strict} - set(protected.placeholders)
    for tok in sorted(unknown):
        issues.append(
            Issue(code=IssueCode.PLACEHOLDER_MUTATED, severity=Severity.WARNING,
                  message=f"bản dịch chứa placeholder lạ {tok}")
        )
    return issues


def _find_tolerant(text: str, token: str) -> tuple[int, int] | None:
    m = STRICT_RE.search(token)
    if not m:
        return None
    want = m.group(1).lower()
    for cand in TOLERANT_RE.finditer(text):
        if f"{cand.group(1)}{cand.group(2)}".lower() == want:
            return cand.span()
    return None


def restore(
    protected: ProtectedText,
    translated: str,
    *,
    target_lang: str = "vi",
    base_style=None,
) -> RestoreResult:
    """Dựng lại inline stream từ bản dịch.

    Ba tầng khoan dung:
      1. quét strict
      2. quét tolerant cho token bị biến dạng
      3. token vẫn thiếu -> CHÈN LẠI vào cuối và gắn cờ (P6: không mất nội dung)
    """
    issues = verify(protected, translated)
    text = translated
    repaired = False

    # Tầng 2: chuẩn hoá các biến dạng về dạng strict trước khi tách
    for token in protected.placeholders:
        if token in text:
            continue
        span = _find_tolerant(text, token)
        if span is not None:
            text = text[: span[0]] + token + text[span[1] :]
            repaired = True

    # Tách theo strict token
    content: list[Inline] = []
    cursor = 0
    for m in STRICT_RE.finditer(text):
        if m.start() > cursor:
            chunk = text[cursor : m.start()]
            if chunk:
                content.append(InlineText(text=chunk, style=base_style))
        ph = protected.placeholders.get(m.group(0))
        if ph is None:
            content.append(InlineText(text=m.group(0), style=base_style))  # token lạ: giữ nguyên
        else:
            content.append(_materialize(ph, target_lang))
        cursor = m.end()
    if cursor < len(text):
        tail = text[cursor:]
        if tail:
            content.append(InlineText(text=tail, style=base_style))

    # Tầng 3: token vẫn mất -> chèn lại vào cuối
    present = {m.group(0) for m in STRICT_RE.finditer(text)}
    for token, ph in protected.placeholders.items():
        if token in present:
            continue
        content.append(InlineText(text=" ", style=base_style))
        content.append(_materialize(ph, target_lang))
        repaired = True

    if not content:
        content = [InlineText(text=translated, style=base_style)]

    return RestoreResult(content=content, issues=issues, repaired=repaired)


def _materialize(ph: Placeholder, target_lang: str) -> Inline:
    """Trả về object Inline cho placeholder.

    Với mọi loại trừ CROSS_REF: trả về CHÍNH object gốc (không sao chép), nên
    nội dung được bảo vệ tuyệt đối không thể bị thay đổi bởi pipeline dịch.
    """
    if ph.kind is ProtectedKind.CROSS_REF and isinstance(ph.payload, InlineCrossRef):
        labels = CROSSREF_LABELS.get(target_lang) or CROSSREF_LABELS["en"]
        label = labels.get(ph.payload.ref_kind, ph.payload.ref_kind.capitalize())
        return InlineCrossRef(
            raw=f"{label} {ph.payload.number}",
            ref_kind=ph.payload.ref_kind,
            number=ph.payload.number,
            target_id=ph.payload.target_id,
            bbox=ph.payload.bbox,
            confidence=ph.payload.confidence,
        )
    return ph.payload


# --------------------------------------------------------------------------- #
# Kiểm tra chất lượng bản dịch (deterministic, rẻ) — docs/06 §7
# --------------------------------------------------------------------------- #

MIN_LENGTH_RATIO = 0.70
MAX_LENGTH_RATIO = 2.00
_META_PREFIXES = (
    "bản dịch:", "dịch:", "here is", "here's", "translation:", "sure,", "certainly,",
    "đây là bản dịch",
)


def check_translation(
    source_plain: str, translated: str, *, src_numbers: Sequence[str] = ()
) -> list[Issue]:
    """Các kiểm tra rẻ tiền chạy được cho MỌI unit, không cần model nào."""
    issues: list[Issue] = []
    s, t = source_plain.strip(), translated.strip()
    if not t:
        issues.append(Issue(code=IssueCode.TRANSLATION_FAILED, severity=Severity.ERROR,
                            message="bản dịch rỗng"))
        return issues

    ratio = len(t) / max(1, len(s))
    if ratio < MIN_LENGTH_RATIO:
        # Dưới ngưỡng này gần như chắc chắn là model đã TÓM TẮT — lỗi nguy hiểm
        # nhất vì rất khó phát hiện bằng mắt.
        issues.append(Issue(code=IssueCode.LENGTH_RATIO_ANOMALY, severity=Severity.ERROR,
                            message=f"bản dịch quá ngắn (ratio={ratio:.2f}), nghi ngờ bị tóm tắt",
                            detail={"ratio": round(ratio, 3)}))
    elif ratio > MAX_LENGTH_RATIO:
        issues.append(Issue(code=IssueCode.LENGTH_RATIO_ANOMALY, severity=Severity.WARNING,
                            message=f"bản dịch dài bất thường (ratio={ratio:.2f})",
                            detail={"ratio": round(ratio, 3)}))

    low = t.lower()
    if any(low.startswith(p) for p in _META_PREFIXES):
        issues.append(Issue(code=IssueCode.TRANSLATION_FAILED, severity=Severity.WARNING,
                            message="bản dịch chứa lời dẫn của model"))

    for num in src_numbers:
        if num not in t:
            issues.append(Issue(code=IssueCode.TRANSLATION_UNTRANSLATED, severity=Severity.WARNING,
                                message=f"số liệu '{num}' không có trong bản dịch"))
    return issues


def strip_meta_prefix(translated: str) -> str:
    low = translated.lstrip().lower()
    for p in _META_PREFIXES:
        if low.startswith(p):
            return translated.lstrip()[len(p) :].lstrip(" :\n")
    return translated
