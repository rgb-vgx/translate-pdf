"""Ghép span thành text — dùng chung cho IR builder và table extractor.

PDF không lưu "từ", nó lưu lệnh vẽ chữ tại toạ độ. Mọi thứ ở đây tồn tại để
khôi phục lại thông tin đã mất trong quá trình đó:

  - dấu cách giữa hai lệnh vẽ liền nhau ("1" + "Introduction" -> "1 Introduction")
  - thứ tự các mảnh của cùng một dòng khi text căn đều bị cắt vụn
  - từ bị ngắt bằng gạch nối cuối dòng ("Convolu-" + "tional")
  - chỉ số trên/dưới nằm ở baseline riêng ("d" + "model" -> "d_model")

Tách khỏi builder.py vì table extractor cần đúng những quy tắc này: nội dung ô
bảng vỡ đúng theo cùng một kiểu, và nếu hai nơi dùng hai quy tắc thì phần phân
loại sẽ đọc một chuỗi khác chuỗi được render.
"""

from __future__ import annotations

import re

from app.domain.ir.geometry import BBox
from app.domain.ir.inline import Inline, InlineText, TextStyle

SPAN_GAP_SPACE_RATIO = 0.20
"""Khoảng hở ngang giữa hai span vượt tỉ lệ này của cỡ chữ = có dấu cách."""

BASELINE_TOLERANCE_RATIO = 0.25
"""Hai mảnh lệch baseline dưới ngưỡng này (theo cỡ chữ) là CÙNG một dòng."""

BASELINE_TOLERANCE_MAX_PT = 2.5
"""Trần tuyệt đối: mảnh cùng dòng lệch dưới 1pt; dòng khác nhau cách ~1.2 lần cỡ chữ."""

SCRIPT_SIZE_RATIO = 0.80
"""Span nhỏ hơn tỉ lệ này so với span liền trước là ứng viên chỉ số trên/dưới."""

SCRIPT_SHIFT_RATIO = 0.15
"""Độ lệch baseline TỐI THIỂU (theo cỡ chữ) để coi là chỉ số trên/dưới."""

SCRIPT_MAX_SHIFT_RATIO = 1.30
"""Độ lệch TỐI ĐA. Thiếu chặn trên thì span của hàng khác (cách một dòng) cũng
lọt vào và bị ghép nhầm."""

SCRIPT_MAX_GAP_RATIO = 0.35
"""Khoảng hở ngang tối đa giữa cơ số và chỉ số."""

_SOFT_HYPHENS = ("-", "‐", "­")


def baseline_tolerance(font_size: float) -> float:
    return max(0.8, min(BASELINE_TOLERANCE_MAX_PT, BASELINE_TOLERANCE_RATIO * font_size))


def needs_space_between(
    prev_text: str, prev_x1: float, text: str, x0: float, size: float
) -> bool:
    if not prev_text or not text:
        return False
    if prev_text.endswith((" ", " ")) or text.startswith((" ", " ")):
        return False
    return (x0 - prev_x1) > SPAN_GAP_SPACE_RATIO * max(size, 1.0)


def spans_text(spans: list[dict]) -> str:
    """Nối text của span, khôi phục dấu cách bị mất giữa các lệnh vẽ chữ.

    Phải dùng CHUNG quy tắc với spans_to_inline_content(), nếu không phần phân
    loại (đọc chuỗi này) và phần nội dung (đọc inline) sẽ bất đồng.
    """
    out: list[str] = []
    prev_x1: float | None = None
    prev_text = ""
    for s in spans:
        sb = s.get("bbox") or [0.0, 0.0, 0.0, 0.0]
        text = s.get("text", "")
        if prev_x1 is not None and needs_space_between(
            prev_text, prev_x1, text, sb[0], float(s.get("size", 10.0) or 10.0)
        ):
            out.append(" ")
        out.append(text)
        prev_x1, prev_text = sb[2], text
    return "".join(out)


def spans_to_inline_content(spans: list[dict], style_of=None) -> list[Inline]:
    """Chuyển span thành list[Inline], khôi phục dấu cách bị mất.

    `style_of` là hàm span -> TextStyle; mặc định suy từ cờ bold/italic/mono.
    """
    style_of = style_of or _default_style
    content: list[Inline] = []
    prev_x1: float | None = None
    prev_text = ""

    for s in spans:
        sb = s.get("bbox") or [0.0, 0.0, 0.0, 0.0]
        text = s.get("text", "")
        size = float(s.get("size", 10.0) or 10.0)

        if prev_x1 is not None and needs_space_between(prev_text, prev_x1, text, sb[0], size):
            content.append(InlineText(text=" "))

        content.append(
            InlineText(
                text=text,
                style=style_of(s),
                bbox=BBox(x0=sb[0], y0=sb[1], x1=sb[2], y1=sb[3]),
            )
        )
        prev_x1, prev_text = sb[2], text
    return content


def _default_style(span: dict) -> TextStyle:
    return TextStyle(
        font_family=span.get("font", ""),
        raw_font_name=span.get("font", ""),
        size=span.get("size", 10.0),
        bold=span.get("bold", False),
        italic=span.get("italic", False),
        monospace=span.get("mono", False),
    )


_TOKEN_RE = re.compile(r"[A-Za-z]{2,}")
"""Từ hai chữ cái trở lên. Ngưỡng phải là 2 chứ không phải 3: "in-context",
"de-noising", "co-training" là từ ghép thật với vế trái hai chữ cái, và ngưỡng 3
làm chúng vô hình với từ vựng tài liệu."""

SHORT_HEAD_MAX_CHARS = 3
"""Vế trái dài hơn ngưỡng này thì tin vào từ vựng; ngắn hơn thì phải xét cả vế
phải. Xem _keeps_hyphen()."""

_TRAILING_WORD_RE = re.compile(r"([A-Za-z]+)$")
_LEADING_WORD_RE = re.compile(r"^([A-Za-z]+)")

NBSP = " "


def document_vocabulary(lines) -> set[str]:
    """Tập từ ĐỨNG RIÊNG trong tài liệu. Xem join_lines() để biết dùng làm gì.

    Nhận TỪNG DÒNG THEO THỨ TỰ chứ không nhận cả trang, và bỏ token ở CẢ HAI
    đầu của một chỗ ngắt từ:

        "...sequence transduc-"     -> bỏ "transduc"  (nửa trái)
        "tion models have been..."  -> bỏ "tion"      (nửa phải)

    Không bỏ thì từ vựng tự nhiễm, và nhiễm theo cả hai chiều. Bỏ sót nửa phải
    làm "clude", "ceptions", "structions" thành "từ có thật", rồi mọi phép kiểm
    tra dựa vào từ vựng đều tin chúng — "in-clude" giữ nguyên gạch vì "clude"
    trông như một từ. Lỗi tự củng cố chính nó.
    """
    vocab: set[str] = set()
    prev_broke_word = False
    for line in lines:
        text = line.rstrip()
        breaks_word = text.endswith(_SOFT_HYPHENS)
        toks = _TOKEN_RE.findall(text[:-1] if breaks_word else text)
        if breaks_word:
            toks = toks[:-1]
        if prev_broke_word:
            toks = toks[1:]
        vocab.update(w.lower() for w in toks)
        prev_broke_word = breaks_word
    return vocab


def _keeps_hyphen(left: str, right: str, vocabulary: set[str] | None) -> bool:
    """Gạch nối cuối dòng giữa `left` và `right` là gạch của từ ghép thật?

    Xem join_lines() để biết bốn bước bằng chứng và vì sao xếp theo thứ tự đó.
    """
    m = _TRAILING_WORD_RE.search(left)
    if m is None:
        return True  # không có chữ cái ngay trước gạch: không phải ngắt từ

    head = m.group(1).lower()
    if left[: m.start()].endswith(_SOFT_HYPHENS):
        return True

    if not vocabulary:
        return False

    tail_m = _LEADING_WORD_RE.match(right)
    tail = tail_m.group(1).lower() if tail_m is not None else ""

    if tail and (head + tail) in vocabulary:
        return False

    # Vế phải của từ ghép thật cũng là một từ ("in-context", "per-head"); vế
    # phải của từ bị ngắt là mảnh vụn ("clude", "ceptions", "structions").
    #
    # Chỉ áp dụng khi vế TRÁI ngắn, vì đó là chỗ bước dưới hay sai: "in", "per",
    # "of" vừa là tiền tố ngắt từ phổ biến nhất vừa là từ đứng riêng phổ biến
    # nhất, nên bước dưới luôn thấy chúng "có trong từ vựng" và giữ nhầm gạch.
    # Vế trái dài thì để bước dưới quyết định — "pose-indexed" có vế phải không
    # bao giờ đứng riêng nhưng vẫn là từ ghép thật.
    if len(head) <= SHORT_HEAD_MAX_CHARS and tail not in vocabulary:
        return False

    return head in vocabulary


def join_lines(
    content: list[Inline], next_line_text: str, vocabulary: set[str] | None = None
) -> None:
    """Nối dòng kế tiếp vào `content` (mutate) với dấu phân cách đúng.

    Bài toán khó: gạch nối cuối dòng mang HAI nghĩa, và text không phân biệt được.

        "transduc-" + "tion"     -> TeX ngắt từ   -> bỏ gạch:  "transduction"
        "sequence-" + "aligned"  -> từ ghép THẬT  -> giữ gạch: "sequence-aligned"

    Bỏ gạch vô điều kiện tạo ra "sequencealigned", "multihead" — sai chính tả và
    hỏng thuật ngữ. Giữ gạch vô điều kiện tạo ra "transduc- tion".

    Phân biệt bằng CHÍNH TÀI LIỆU, theo thứ tự bằng chứng mạnh dần:

      1. Vế trái nằm ngay sau một gạch nối khác -> đang ở giữa một từ ghép nhiều
         vế ("state-of-" + "the-art"). Giữ gạch.
      2. Ghép liền hai vế ra một từ CÓ THẬT trong tài liệu -> đó là từ bị ngắt
         dòng. Bỏ gạch. Đây là bằng chứng mạnh nhất: "per" + "formance" ra
         "performance", từ xuất hiện 66 lần ở chỗ khác.
      3. Vế trái từng đứng riêng ở chỗ khác ("sequence" có, "transduc" không)
         -> từ ghép thật. Giữ gạch.
      4. Còn lại: bỏ gạch. TeX ngắt từ nhiều hơn hẳn số từ ghép mới.

    Bước 2 mới thêm; thiếu nó thì "ei-ther", "hu-man", "as-signed" lọt qua —
    vế trái quá ngắn để tra được, nên luật cũ vô tình tra nhầm sang từ ĐỨNG
    TRƯỚC nó và gần như luôn thấy có trong từ vựng.
    """
    last_text = next(
        (r for r in reversed(content) if isinstance(r, InlineText) and r.text), None
    )
    if last_text is None:
        return

    stripped = last_text.text.rstrip()
    nxt = next_line_text.lstrip()

    if stripped.endswith(_SOFT_HYPHENS) and len(stripped) > 1 and nxt[:1].islower():
        last_text.text = (
            stripped if _keeps_hyphen(stripped[:-1], nxt, vocabulary) else stripped[:-1]
        )
        return

    if not last_text.text.endswith((" ", NBSP)):
        content.append(InlineText(text=" "))


def spans_to_multiline_content(
    spans: list[dict], *, vocabulary: set[str] | None = None, style_of=None
) -> list[Inline]:
    """Như spans_to_inline_content nhưng XỬ LÝ NHIỀU DÒNG.

    Cần hàm riêng vì spans_to_inline_content chỉ chèn dấu cách khi có khoảng hở
    NGANG. Sang dòng mới thì x quay về lề trái nên hiệu số âm, không dấu cách nào
    được chèn, và các dòng dính vào nhau:

        "Niki Parmar*" + "Google Research" + "nikip@google.com"
            -> "Niki Parmar*Google Researchnikip@google.com"

    Ảnh hưởng mọi block giữ nguyên khối: title, author, abstract, caption,
    reference_entry.
    """
    lines = cluster_by_baseline(spans)
    content: list[Inline] = []
    for i, line in enumerate(lines):
        if i:
            join_lines(content, "".join(s.get("text", "") for s in line), vocabulary)
        content.extend(spans_to_inline_content(line, style_of))
    return content


# --------------------------------------------------------------------------- #
# Chỉ số trên / dưới
# --------------------------------------------------------------------------- #


def merge_scripts(spans: list[dict]) -> list[dict]:
    """Gộp chỉ số trên/dưới vào span cơ sở của CHÍNH NÓ.

    Trong bảng LaTeX, "d_model" và "10^20" được vẽ thành hai span: phần cơ sở cỡ
    thường và phần chỉ số nhỏ hơn, lệch baseline.

    Cạm bẫy: không được sắp toàn bộ span theo x rồi ghép với span liền trước.
    Bảng có nhiều hàng cùng dùng một cột, nên span đứng trước theo trục x rất có
    thể thuộc HÀNG KHÁC. Trên Bảng 2 của bài NIPS 2017, số mũ "20" của hàng này
    bị ghép vào cơ số "10" của hàng kia, để lại một mảnh mồ côi tách đôi cột chi
    phí thành hai.

    Vì vậy tìm cơ số theo CẢ HAI trục: gần nhất về bên trái, và cùng dải dọc.
    """
    if len(spans) < 2:
        return list(spans)

    items = [dict(s) for s in spans]
    consumed: set[int] = set()

    order = sorted(range(len(items)), key=lambda i: (items[i]["bbox"][0], items[i]["bbox"][1]))
    for idx in order:
        if idx in consumed:
            continue
        s = items[idx]
        ss = float(s.get("size", 10) or 10)
        sx0, sy0, _, sy1 = s["bbox"]
        s_mid = (sy0 + sy1) / 2.0

        best, best_gap = None, None
        for j, b in enumerate(items):
            if j == idx or j in consumed or not b.get("text", "").strip():
                continue
            bs = float(b.get("size", 10) or 10)
            if ss >= bs * SCRIPT_SIZE_RATIO:
                continue
            bx0, by0, bx1, by1 = b["bbox"]
            gap = sx0 - bx1
            if not (-1.0 <= gap <= SCRIPT_MAX_GAP_RATIO * bs):
                continue
            b_mid = (by0 + by1) / 2.0
            if abs(s_mid - b_mid) > SCRIPT_MAX_SHIFT_RATIO * bs:
                continue
            if abs(s_mid - b_mid) < SCRIPT_SHIFT_RATIO * bs:
                continue  # cùng baseline -> chỉ là span liền kề, không phải chỉ số
            if best is None or gap < best_gap:
                best, best_gap = j, gap

        if best is None:
            continue
        b = items[best]
        b["text"] = b.get("text", "") + s.get("text", "")
        b["bbox"] = [
            min(b["bbox"][0], s["bbox"][0]),
            min(b["bbox"][1], s["bbox"][1]),
            max(b["bbox"][2], s["bbox"][2]),
            max(b["bbox"][3], s["bbox"][3]),
        ]
        consumed.add(idx)

    return [it for i, it in enumerate(items) if i not in consumed]


def cluster_by_baseline(spans: list[dict]) -> list[list[dict]]:
    """Gom span thành các dòng nhìn thấy, mỗi dòng sắp theo x.

    Cluster theo baseline TRƯỚC rồi mới sắp theo x. Sắp theo (y, x) trước rồi
    cluster sẽ bị chính jitter baseline đánh lừa: mảnh cuối dòng lệch vài phần
    mười point nhảy lên trước mảnh đầu dòng.
    """
    if not spans:
        return []
    ordered = sorted(spans, key=lambda s: s["bbox"][1])
    groups: list[list[dict]] = [[ordered[0]]]
    for s in ordered[1:]:
        ref = groups[-1][0]
        tol = baseline_tolerance(max(float(ref.get("size", 10) or 10), float(s.get("size", 10) or 10)))
        if abs(s["bbox"][1] - ref["bbox"][1]) <= tol:
            groups[-1].append(s)
        else:
            groups.append([s])
    for g in groups:
        g.sort(key=lambda s: s["bbox"][0])
    return groups
