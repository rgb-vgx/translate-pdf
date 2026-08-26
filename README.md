# PDF Translation Pipeline — Thiết kế hệ thống

> **Nguyên tắc trung tâm:** đây **không** phải bài toán "OCR PDF rồi dịch".
> Đây là bài toán `PDF → Structured Document (IR) → Translation → Layout Reconstruction → PDF`,
> trong đó **Document IR là abstraction trung tâm** và là ranh giới duy nhất giữa các tầng.

```
                          ┌──────────────────────────────────────┐
   PDF ──► Understanding ─┤            DOCUMENT IR               ├─► Translation ──► Rendering ──► PDF
                          │  (physical layer + logical layer)    │
                          │  không biết gì về PDF, LLM, renderer │
                          └──────────────────────────────────────┘
```

---

## Tài liệu

| # | Tài liệu | Nội dung |
|---|----------|----------|
| 00 | [docs/00-overview.md](docs/00-overview.md) | Architecture diagram, data flow, sequence diagram, bounded contexts |
| 01 | [docs/01-classification.md](docs/01-classification.md) | PDF inspector, feature vector, classifier, **LaTeX-origin detection** |
| 02 | [docs/02-parsers.md](docs/02-parsers.md) | Parser hierarchy, ports, **escalation ladder theo region** |
| 03 | [docs/03-document-ir.md](docs/03-document-ir.md) | IR schema đầy đủ, Pydantic models, provenance, versioning |
| 04 | [docs/04-reading-order.md](docs/04-reading-order.md) | **Span-aware XY-cut**, column detection, paragraph merge, VLM reconcile |
| 05 | [docs/05-vlm.md](docs/05-vlm.md) | Đánh giá VLM/OCR/layout trên **RTX 3060 12GB**, VRAM budget, vì sao VLM không được dịch |
| 06 | [docs/06-translation.md](docs/06-translation.md) | Segmentation, **placeholder registry**, glossary, QA sau dịch |
| 07 | [docs/07-rendering.md](docs/07-rendering.md) | Strategy A/B/C, **column-flow layout engine**, text-fitting, font policy |
| 08 | [docs/08-validation.md](docs/08-validation.md) | Deterministic checks, visual/VLM validation, **Document Quality Score** |
| 09 | [docs/09-performance.md](docs/09-performance.md) | Estimate + benchmark harness, pages/sec, VRAM, batch, concurrency |
| 10 | [docs/10-production.md](docs/10-production.md) | Modular monolith, job state machine, **security & sandbox**, project structure |
| 11 | [docs/11-mvp-plan.md](docs/11-mvp-plan.md) | MVP scope, 6 giai đoạn, acceptance criteria, golden corpus, rủi ro |
| 12 | [docs/12-final-stack.md](docs/12-final-stack.md) | **Technology recommendation cuối cùng** + production evolution |

## Code đã chạy được

| Path | Nội dung | Test |
|------|----------|------|
| [app/domain/ir/](app/domain/ir/) | **Document IR**: enums, geometry, inline stream, models (Pydantic v2) | [tests/test_ir_smoke.py](tests/test_ir_smoke.py) |
| [app/domain/ports.py](app/domain/ports.py) | Ports: Parser, Recognizer, Translator, LayoutEngine, Renderer, Validator | — |
| [app/layout/reading_order.py](app/layout/reading_order.py) | **Span-aware XY-cut** + column detect + gộp đoạn + nối đoạn qua cột | [tests/test_reading_order.py](tests/test_reading_order.py) |
| [app/translation/placeholders.py](app/translation/placeholders.py) | **Placeholder registry**: protect → translate → verify → restore | [tests/test_placeholders.py](tests/test_placeholders.py) |
| [app/rendering/fitting.py](app/rendering/fitting.py) | **Column-flow layout** + thang nới lỏng + chọn chiến lược render | [tests/test_fitting.py](tests/test_fitting.py) |
| [app/rendering/fonts.py](app/rendering/fonts.py) | Thay font + kiểm tra glyph coverage tiếng Việt | [tests/test_fonts.py](tests/test_fonts.py) |
| [app/parsers/pdf/](app/parsers/pdf/) | Extractor, dò bảng, dò hình vector | [tests/test_tables.py](tests/test_tables.py), [tests/test_vector_figures.py](tests/test_vector_figures.py) |
| [app/parsers/builder.py](app/parsers/builder.py) | Dựng Document IR từ raw extraction | [tests/test_builder_text.py](tests/test_builder_text.py) |
| [app/rendering/docx/](app/rendering/docx/) | IR → DOCX | [tests/test_docx_export.py](tests/test_docx_export.py) |
| [app/workers/pdf2word.py](app/workers/pdf2word.py) | **PDF → Word**, không qua bước dịch | [tests/test_pdf2word.py](tests/test_pdf2word.py) |
| [app/api/service.py](app/api/service.py) | HTTP: upload PDF → tải DOCX | [tests/test_api.py](tests/test_api.py) |
| [app/api/jobs.py](app/api/jobs.py) | Hàng đợi job in-process, có trần và TTL | [tests/test_jobs.py](tests/test_jobs.py) |

```bash
python -m venv .venv
.venv/Scripts/pip install -e ".[parsers,docx,api,dev]"
pytest                    # 318 test
lint-imports              # 7 contract kiến trúc
```

Các module còn lại trong `app/` là skeleton có docstring mô tả trách nhiệm,
khớp với cấu trúc trong [docs/10 §5](docs/10-production.md#5-project-structure).

## Chạy như một dịch vụ

```bash
uvicorn app.asgi:app --host 127.0.0.1 --port 8000
```

Mở <http://127.0.0.1:8000> có sẵn form upload để thử. Gọi từ script:

```bash
curl -D- -o out.docx -F "file=@tai-lieu.pdf" http://127.0.0.1:8000/convert
#   200 + file DOCX, kèm header X-Pages / X-Elements / X-Warnings / X-Seconds
#   400  không phải PDF, hoặc file rỗng
#   413  vượt 50MB
#   422  vượt 200 trang
```

### Tài liệu lớn: nộp việc rồi hỏi kết quả

`/convert` giữ nguyên request HTTP suốt thời gian xử lý, nên tài liệu lớn sẽ
đụng timeout của proxy hoặc trình duyệt. Luồng job tách "nhận việc" khỏi "làm
việc":

```bash
JOB=$(curl -s -X POST -F "file=@tai-lieu.pdf" localhost:8000/jobs | jq -r .job_id)
curl -s localhost:8000/jobs/$JOB          # {"status":"running"} → {"status":"done", ...}
curl -o out.docx localhost:8000/jobs/$JOB/result
```

Đo thật trên tài liệu 21 trang: **nhận việc 145ms** cho job chạy 19.9 giây.

| | |
|---|---|
| `POST /convert` | multipart `file` → trả về DOCX ngay (đồng bộ) |
| `POST /jobs` | multipart `file` → `202` + `job_id` |
| `GET /jobs/{id}` | trạng thái: `queued` / `running` / `done` / `failed` |
| `GET /jobs/{id}/result` | DOCX khi xong; `409` + `Retry-After` khi chưa |
| `GET /healthz` | kiểm tra sống |
| `GET /` | form upload |

**Hàng đợi chạy trong chính tiến trình web.** Ba giới hạn phải biết trước khi
dùng thật, vì đều là thứ người ta hay giả định là đã có:

- job **không bền** — khởi động lại là mất sạch, không việc nào được làm lại;
- **không scale ra nhiều tiến trình** — mỗi worker uvicorn có hàng đợi riêng,
  job nộp ở tiến trình này không tra được ở tiến trình kia;
- kết quả nằm trên **đĩa cục bộ**, dọn theo TTL 1 giờ.

Đủ cho một máy, một tiến trình. Qua ngưỡng đó thì thay `JobRunner` bằng broker
thật và `InMemoryJobStore` bằng bảng Postgres ([docs/10 §2, §3](docs/10-production.md)) —
**route không đổi**, vì cả hai nằm sau interface và được tiêm vào ở
[app/asgi.py](app/asgi.py). Đó cũng là thứ giữ contract kiến trúc: `app.api`
nằm **dưới** `app.workers` nên tầng HTTP không được tự gọi việc nặng.

Hàng đợi **có trần** (`503` + `Retry-After` khi đầy). Hàng đợi không giới hạn
không phải là chịu tải tốt — nó chỉ dời chỗ hỏng từ lúc nộp sang lúc hết RAM.

PDF là đầu vào không tin cậy, nên [app/api/service.py](app/api/service.py) chặn
kích thước theo từng khối đọc, kiểm chữ ký `%PDF-` thay vì tin phần mở rộng, và
không bao giờ dùng tên file người dùng gửi lên để dựng đường dẫn ghi.

## Hai đường ra, dùng chung khâu hiểu tài liệu

```bash
# PDF -> Word. KHÔNG dịch. Dòng chảy, sửa được trong Word.
python -m app.cli tai-lieu.pdf --to docx -o tai-lieu.docx

# PDF -> PDF đã dịch. Giữ nền trang, hình và vector của bản gốc.
python -m app.cli tai-lieu.pdf -o tai-lieu-vi.pdf
```

Cả hai chạy chung extractor, chung bộ dò bảng/hình, chung bộ dựng IR — chỉ khác
ở đuôi. Nhờ vậy **chất lượng file Word là thước đo trực tiếp cho chất lượng
IR**: không có bước dịch nào chen vào, nên mọi khác biệt so với bản gốc đều là
lỗi của khâu hiểu tài liệu chứ không phải của mô hình.

## Đo được, không phải cảm nhận

```bash
python tools/benchmark_pdf2word.py            # toàn bộ tests/input/
```

Độ đầy đủ tách làm HAI phép đo, vì hai bước hỏng theo hai kiểu khác nhau và
gộp lại thì biết có lỗi mà không biết sửa ở đâu:

| tài liệu | pdf → ir | ir → docx | hình | bảng | tham khảo | caption mồ côi | heading F1 |
|---|---|---|---|---|---|---|---|
| How AI Assistance (11tr) | 99.8% | 100% | 11 | **1/1** | **36/36** | 0 | 0.81 |
| NIPS 2017 Attention (11tr) | 99.7% | 100% | 3 | **3/3** | **32/32** | 0 | 0.96 |
| Prime Agent (16tr) | 99.9% | 100% | 13 | **1/1** | **45/45** | 0 | 0.95 |
| ReWorld (16tr) | 99.9% | 100% | 55 | **7/7** | **48/48** | 0 | 0.96 |

Bốn cột in đậm đều dùng nhãn **của chính tài liệu**, không cần nhãn ngoài, và
đều chạy như test trên file thật ([tests/test_pdf2word.py](tests/test_pdf2word.py)):

| bất biến | vì sao đáng tin | bắt được gì |
|---|---|---|
| số bảng = số hiệu "Table N" cao nhất | tác giả tự đánh số bảng của mình | bảng thành đoạn văn rời, hoặc khối chữ thành lưới |
| tham khảo đánh số liên tục 1..N | như trên | hai mục dính làm một — chữ vẫn đủ nên không dấu vết nào khác |
| mọi "Figure N" được nhắc tới đều có caption | như trên | caption trôi thành đoạn văn: độ phủ từ vẫn 100% |
| không caption mồ côi | caption luôn thuộc về một thứ | hình hoặc bảng đã mất |

Bốn thứ này bổ cho phép đo độ phủ từ, vì chúng bắt đúng loại hỏng mà độ phủ
KHÔNG thấy: chữ còn nguyên nhưng cấu trúc mang nó thì mất.

Heading F1 chấm theo nhãn trích từ bản DOCX thương mại — bản đó gán cả caption
hình và dòng tác giả thành heading, nên 0.81 ở dòng đầu là chênh lệch quy ước
chứ không phải lỗi. Chi tiết cách đọc các con số:
[tools/benchmark_pdf2word.py](tools/benchmark_pdf2word.py).

## Kiến trúc được cưỡng chế bằng CI

Các nguyên tắc kiến trúc không nằm ở thiện chí của dev mà ở
`[tool.importlinter]` trong [pyproject.toml](pyproject.toml):

```
Tầng: orchestrator -> adapters -> domain                  KEPT
P1/P2/P3 — domain không được biết PDF, GPU, network, DB   KEPT
P1 — Understanding không phụ thuộc Translation            KEPT
P2 — Translation không biết PDF tồn tại                   KEPT
P3 — Renderer chỉ nhận IR, không mở lại PDF gốc           KEPT
DOCX exporter chỉ nhận IR, không chạm PDF                 KEPT
Layout engine là hàm thuần — không chạm PDF               KEPT
```

Trên Windows, `lint-imports` in ra tiếng Việt và có thể chết vì console dùng
cp1252. Chạy `set PYTHONUTF8=1` trước, hoặc dùng terminal UTF-8.

## Quyết định kiến trúc (ADR ngắn)

| ID | Quyết định | Lý do |
|----|-----------|-------|
| ADR-1 | IR hai tầng: **physical** (page/bbox/block) + **logical** (document tree) | layout và semantic là hai trục độc lập; một section trải nhiều trang, một figure "thuộc" section 3 nhưng nằm ở trang 5 |
| ADR-2 | Escalation **theo region**, không theo document | một bảng khó không đáng để bắt cả 30 trang chạy VLM — chênh lệch chi phí ~360× |
| ADR-3 | VLM cho **layout + thứ tự đọc + nhãn**, native parser cho **nội dung text** | text native chính xác 100%; VLM có thể hallucinate, bỏ chữ, sửa số |
| ADR-4 | Renderer mặc định **Strategy B+**, tự động chuyển **C** khi growth vượt ngưỡng | giữ fidelity đồ hoạ mà vẫn reflow được |
| ADR-5 | Layout engine là **column-flow**, không phải per-box fitting | per-box fitting cho ra trang mà mỗi khối một cỡ chữ |
| ADR-6 | Translation qua **external API** ở MVP | 12GB VRAM không đủ cho VLM + LLM dịch cùng lúc; và VLM là thứ *không nên* gửi ra ngoài |
| ADR-7 | MVP = **modular monolith**, chỉ tách 2 process: worker CPU và **model server GPU** | GPU là tài nguyên serialize; tách để model load một lần, worker vẫn stateless |
| ADR-8 | Bảng tìm từ **ba nguồn** (lưới, đường kẻ ngang, caption), chung một bộ kiểm tra lưới | mỗi nguồn mù một kiểu bảng: `find_tables` cần lưới, đường kẻ cần nét vẽ, bảng không kẻ chỉ còn caption làm bằng chứng |
| ADR-9 | **Không** dùng `pymupdf.layout` (model ONNX) | nó bật find_tables ở phạm vi toàn tiến trình nên kết quả phụ thuộc thứ tự import; đo được: chậm 2-4× để đổi lấy 2 bảng thừa |

## Bảy điều làm hệ thống này khác "OCR rồi dịch"

1. **IR hai tầng** là nguồn sự thật duy nhất
2. **Nội dung text là inline stream**, không phải `str` — nên bảo vệ được công thức ở mức đáng tin
3. **VLM cho thứ tự & nhãn, native cho nội dung**
4. **Escalation theo region**, có trần ngân sách cứng
5. **Layout là dòng chảy theo cột**, không phải hộp cố định
6. **Completeness dùng `min`, tổng điểm dùng trung bình nhân** — thất bại thảm hoạ không bị che
7. **Mất mát phải thành `Issue`, không bao giờ im lặng**

Chi tiết: [docs/12 §5](docs/12-final-stack.md#5-điều-quan-trọng-nhất).

Bài toán gốc: [problem.md](problem.md).
