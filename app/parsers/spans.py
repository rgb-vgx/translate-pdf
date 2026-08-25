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
"""Độ lệch baseline tối thiểu (theo cỡ chữ) để coi là chỉ số trên/dưới."""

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


_TOKEN_RE = re.compile(r"[A-Za-z]{3,}")

NBSP = " "


def document_vocabulary(lines) -> set[str]:
    """Tập từ ĐỨNG RIÊNG trong tài liệu. Xem join_lines() để biết dùng làm gì.

    Nhận TỪNG DÒNG chứ không nhận cả trang, và BỎ token cuối của dòng kết thúc
    bằng gạch nối — vì token đó chính là nửa từ bị ngắt.

    Không bỏ thì từ vựng tự nhiễm: dòng "...sequence transduc-" nạp "transduc"
    vào vocabulary, rồi join_lines thấy "transduc" có trong vocabulary và tưởng
    đó là từ ghép thật -> giữ gạch -> "transduc-tion". Lỗi tự củng cố chính nó.
    """
    vocab: set[str] = set()
    for line in lines:
        text = line.rstrip()
        if text.endswith(_SOFT_HYPHENS):
            text = text[:-1]
            toks = _TOKEN_RE.findall(text)
            toks = toks[:-1]  # nửa từ bị ngắt
        else:
            toks = _TOKEN_RE.findall(text)
        vocab.update(w.lower() for w in toks)
    return vocab


def join_lines(
    content: list[Inline], next_line_text: str, vocabulary: set[str] | None = None
) -> None:
    """Nối dòng kế tiếp vào `content` (mutate) với dấu phân cách đúng.

    Bài toán khó: gạch nối cuối dòng mang HAI nghĩa, và text không phân biệt được.

        "transduc-" + "tion"     -> TeX ngắt từ   -> bỏ gạch:  "transduction"
        "sequence-" + "aligned"  -> từ ghép THẬT  -> giữ gạch: "sequence-aligned"

    Bỏ gạch vô điều kiện tạo ra "sequencealigned", "multihead" — sai chính tả và
    hỏng thuật ngữ. Giữ gạch vô điều kiện tạo ra "transduc- tion".

    Phân biệt bằng CHÍNH TÀI LIỆU: nếu phần bên trái từng xuất hiện như một từ
    đứng riêng ở chỗ khác ("sequence" có, "transduc" không) thì đó là từ ghép
    thật. Rẻ, không cần từ điển, và tự thích nghi với thuật ngữ từng ngành.
    """
    last_text = next(
        (r for r in reversed(content) if isinstance(r, InlineText) and r.text), None
    )
    if last_text is None:
        return

    stripped = last_text.text.rstrip()
    nxt = next_line_text.lstrip()

    if stripped.endswith(_SOFT_HYPHENS) and len(stripped) > 1 and nxt[:1].islower():
        left = _TOKEN_RE.findall(stripped[:-1])
        head = left[-1].lower() if left else ""
        if vocabulary and head and head in vocabulary:
            last_text.text = stripped        # từ ghép thật: giữ gạch
        else:
            last_text.text = stripped[:-1]   # gạch do ngắt dòng: bỏ đi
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
    """Gộp chỉ số trên/dưới vào span cơ sở liền trước.

    Trong bảng LaTeX, "d_model" được vẽ thành hai span: "d" cỡ 10pt và "model"
    cỡ 7pt hạ thấp baseline. Gom hàng theo baseline sẽ đẩy chúng thành HAI hàng
    khác nhau:

        hàng 1:  N   d      d    h   d    d    P     ϵ
        hàng 2:      model  ff       k    v    drop  ls

    Bảng khi đó có gấp đôi số hàng và không hàng nào đủ nghĩa.

    Gộp lại theo cỡ chữ nhỏ hơn + baseline lệch + nằm sát ngay bên phải.
    """
    if len(spans) < 2:
        return list(spans)

    ordered = sorted(spans, key=lambda s: (s["bbox"][0], s["bbox"][1]))
    out: list[dict] = []
    for s in ordered:
        if not out:
            out.append(dict(s))
            continue

        base = out[-1]
        bs, ss = float(base.get("size", 10) or 10), float(s.get("size", 10) or 10)
        gap = s["bbox"][0] - base["bbox"][2]
        shift = abs(s["bbox"][1] - base["bbox"][1])

        is_script = (
            ss < bs * SCRIPT_SIZE_RATIO
            and shift > SCRIPT_SHIFT_RATIO * bs
            and -1.0 <= gap <= 0.35 * bs
            and base.get("text", "").strip()
        )
        if is_script:
            base["text"] = base.get("text", "") + s.get("text", "")
            base["bbox"] = [
                min(base["bbox"][0], s["bbox"][0]),
                min(base["bbox"][1], s["bbox"][1]),
                max(base["bbox"][2], s["bbox"][2]),
                max(base["bbox"][3], s["bbox"][3]),
            ]
        else:
            out.append(dict(s))
    return out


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
