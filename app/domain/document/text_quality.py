"""Đo chất lượng text trích xuất — hàm thuần, không I/O.

Trả lời câu hỏi quan trọng nhất của bước inspect (docs/01-classification.md §2):

    "Có text" KHÔNG có nghĩa là "text dùng được."

Ba trường hợp PDF có embedded text nhưng text đó vô dụng:
  - font thiếu ToUnicode CMap  -> get_text() trả ký tự rác dù hiển thị vẫn đẹp
  - Type3 font                 -> glyph là content stream, không có mã ký tự
  - OCR layer chất lượng thấp  -> text có nhưng sai

Trường hợp đầu là nguy hiểm nhất vì nó IM LẶNG: char_count cao, không có
exception, và pipeline chạy hết cho ra một bản dịch của chuỗi rác.
"""

from __future__ import annotations

import re
import unicodedata

#: Từ chức năng tiếng Anh tần suất cao nhất. Text tiếng Anh thật gần như luôn
#: chứa chúng; chuỗi glyph rác thì không. Dùng tập nhỏ này thay vì nạp từ điển
#: 60k từ: rẻ hơn nhiều mà tín hiệu gần như tương đương cho mục đích PHÁT HIỆN
#: HỎNG (không phải để chấm chính tả).
_STOPWORDS_EN = frozenset("""
the of and to in a is that for it as was with be by on not he this are or his from
at which but have an they you had were their one all we can has there been if more
when will would who so no what its about them then than into some could these
""".split())

_WORD_RE = re.compile(r"[A-Za-z]{2,}")

MIN_TOKENS_FOR_VERDICT = 30
"""Dưới ngưỡng này không đủ dữ liệu để kết luận — trả 1.0, không phạt oan."""

LEXICAL_SANITY_FAIL = 0.55
"""Dưới ngưỡng này coi như text hỏng (docs/01 §2)."""

REPLACEMENT_CHAR = "�"


def lexical_sanity(text: str) -> float:
    """0..1 — text này có giống ngôn ngữ tự nhiên không?

    Đo bằng tỉ lệ stopword trên tổng token chữ cái, chuẩn hoá theo tỉ lệ
    stopword điển hình của văn xuôi tiếng Anh (~0.35). Văn bản học thuật có
    tỉ lệ stopword thấp hơn văn nói nhưng vẫn cao hơn hẳn chuỗi rác.

    Trả 1.0 khi không đủ token để kết luận.
    """
    tokens = [t.lower() for t in _WORD_RE.findall(text)]
    if len(tokens) < MIN_TOKENS_FOR_VERDICT:
        return 1.0
    hits = sum(1 for t in tokens if t in _STOPWORDS_EN)
    ratio = hits / len(tokens)
    return min(1.0, ratio / 0.20)


def garbled_ratio(text: str) -> float:
    """Tỉ lệ ký tự chắc chắn hỏng: U+FFFD, ký tự điều khiển, private-use area.

    Lưu ý: KHÔNG dùng `ord(c) > 0xFFFD` — biểu thức đó không bao giờ bắt được
    chính U+FFFD, và báo nhầm với mọi emoji hay CJK mở rộng (đều > U+FFFF).
    """
    if not text:
        return 0.0
    bad = 0
    for ch in text:
        if ch == REPLACEMENT_CHAR:
            bad += 1
            continue
        cat = unicodedata.category(ch)
        if cat == "Co":  # private use — thường là font subset không map được
            bad += 1
        elif cat == "Cc" and ch not in "\t\n\r":
            bad += 1
    return bad / len(text)


def has_garbled(text: str, *, threshold: float = 0.02) -> bool:
    return garbled_ratio(text) > threshold


def text_is_usable(
    *,
    char_count: int,
    tounicode_coverage: float,
    lexical: float,
    type3_ratio: float,
    garbled: float,
) -> tuple[bool, list[str]]:
    """Quality gate của tier 1 (docs/02-parsers.md §4.3).

    Trả (dùng được, lý do fail). Ngưỡng là giá trị khởi điểm cần calibrate
    trên golden corpus: bỏ sót một trang hỏng đắt hơn escalate thừa một trang tốt.
    """
    reasons: list[str] = []
    if char_count < 120:
        reasons.append(f"char_count={char_count}")
    if tounicode_coverage < 0.80:
        reasons.append(f"tounicode_coverage={tounicode_coverage:.2f}")
    if lexical < LEXICAL_SANITY_FAIL:
        reasons.append(f"lexical_sanity={lexical:.2f}")
    if type3_ratio > 0.30:
        reasons.append(f"type3_ratio={type3_ratio:.2f}")
    if garbled > 0.02:
        reasons.append(f"garbled_ratio={garbled:.3f}")
    return (not reasons), reasons
