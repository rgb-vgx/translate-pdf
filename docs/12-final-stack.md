# 12 — Technology Recommendation & Production Evolution

---

## 1. Khuyến nghị cuối cùng

| Thành phần | Chọn | Thay thế | Vì sao |
|---|---|---|---|
| **PDF parser** | **PyMuPDF** | pypdfium2 + pikepdf | duy nhất cho char-level bbox + font + drawings + redaction trong một API. ⚠️ chốt license trước |
| **PDF sanitizer** | **pikepdf** (QPDF) | mutool clean | dựng lại object graph, strip JS/embedded, chuẩn hoá PDF dị dạng |
| **Layout analyzer** | **thuật toán hình học tự viết** (tier 1) + **DocLayout-YOLO** (tier 2) | PP-DocLayoutV2 | hình học đủ cho ~85% academic PDF và chạy 0 GPU; model chỉ khi cần |
| **OCR** | **PP-OCRv5** (PaddleOCR) | Tesseract 5 (CPU fallback) | đa ngữ, tiếng Việt tốt, có model nhẹ |
| **Formula** | **UniMERNet-small** | pix2tex, texify | chất lượng/VRAM tốt nhất trong nhóm |
| **Table** | **SLANet++** | StructEqTable | nhanh, HTML có rowspan/colspan |
| **VLM** | **PaddleOCR-VL** (0.9B) | dots.ocr (1.7B) | nhỏ nhất mà vẫn cho bbox; nhận dạng theo element nên batch rất tốt trên 12GB |
| **Translation** | **External LLM API** | Qwen3-8B AWQ self-host | chất lượng EN→VI học thuật + **không tranh VRAM với VLM** ([05](05-vlm.md#6-model-dịch--vì-sao-dùng-api-ở-mvp)) |
| **Semantic QA** | **LaBSE** (embedding) | COMET-Kiwi (QE, tốt hơn) | phát hiện bỏ sót/bịa nội dung |
| **Layout engine** | **tự viết** (`app/rendering/engine`) | — | không có thư viện nào làm đúng bài toán này; hàm thuần nên rẻ để viết và test |
| **PDF renderer** | **PyMuPDF** (Strategy B/B+) | ReportLab hoặc Chromium (Strategy C) | duy nhất giữ được đối tượng PDF gốc |
| **Font** | **Latin Modern + TeX Gyre + Noto** | — | LM là bản Unicode của Computer Modern → bản dịch trông y hệt paper gốc |
| **Queue** | **Dramatiq + Redis** | Celery, arq | đơn giản hơn Celery, đủ tính năng; retry/timeout rõ ràng |
| **Object storage** | **MinIO** (self-host) | S3, R2 | S3-compatible, chạy được on-prem |
| **Database** | **PostgreSQL 16** | — | jsonb cho score/timing, đủ cho TM; không cần gì khác |
| **Cache** | **Redis** | — | dùng chung với queue |
| **Model serving** | **vLLM** hoặc **SGLang** | Triton | continuous batching, quan trọng với GPU đơn |
| **API** | **FastAPI** | — | async, Pydantic sẵn có, SSE dễ |
| **Container** | **Docker Compose** (MVP) → K8s (sau) | — | không cần K8s cho một GPU |

### Vì sao **chỉ một** component dùng external API

Translation là ngoại lệ duy nhất, và lý do là **ràng buộc tài nguyên chứ không phải chất lượng**:

- 12 GB VRAM không đủ cho VLM + LLM dịch chất lượng cao chạy đồng thời ([05 §3.1](05-vlm.md#31-vram-budget)).
- Trong hai thứ đó, **VLM là thứ không nên gửi ra ngoài** — nó nhận **ảnh nguyên trang tài liệu**,
  còn translation chỉ nhận **văn bản đã bóc tách** (không có hình, không có layout).
  Nếu buộc phải để lộ một thứ, để lộ text ít rủi ro hơn ảnh trang.
- `TranslationProvider` là port: chuyển sang self-host là thay một adapter, không phải sửa kiến trúc.

Nếu yêu cầu là **on-prem tuyệt đối**: dùng Qwen3-8B AWQ với **model swapping theo pha**
(understanding nạp VLM → unload → translation nạp LLM → unload). Chi phí ~10–20 s mỗi lần swap,
chấp nhận được cho batch job.

---

## 2. Kiến trúc duy nhất (tổng hợp)

```mermaid
flowchart TB
    U["Người dùng"] -->|upload| API["FastAPI"]
    API --> PG[("PostgreSQL")]
    API --> S3[("MinIO")]
    API -->|enqueue| RQ[("Redis / Dramatiq")]

    RQ --> W["PDF Worker (modular monolith)"]

    subgraph W_INNER[" "]
        direction TB
        SAN["sanitize (pikepdf)<br/>sandbox: no network, rlimits"]
        INS["inspect + classify<br/>+ LaTeX detection"]
        NAT["native extract (PyMuPDF)<br/>char-level"]
        GATE{"quality gate"}
        LAY["layout: hình học -> DocLayout-YOLO"]
        SPEC["specialist: UniMERNet / SLANet++"]
        OCR["OCR: PP-OCRv5"]
        VLM["VLM: PaddleOCR-VL"]
        ORD["span-aware XY-cut<br/>+ academic hierarchy"]
        IR{{"DOCUMENT IR"}}
        PROT["protect: placeholder registry"]
        TRA["translate (API) + TM + glossary"]
        TIR{{"TRANSLATED IR"}}
        ENG["layout engine: column-flow<br/>(hàm thuần -> LayoutPlan)"]
        PRE["pre-render validation"]
        REN["render: PyMuPDF redact + draw<br/>hoặc reflow"]
        POST["post-render: round-trip + SSIM"]
        SCORE["QualityScore"]
    end

    SAN --> INS --> NAT --> GATE
    GATE -->|PASS| LAY
    GATE -->|FAIL| OCR --> LAY
    LAY --> SPEC
    SPEC -->|fail| VLM
    VLM --> ORD
    SPEC --> ORD
    ORD --> IR --> PROT --> TRA --> TIR --> ENG --> PRE --> REN --> POST --> SCORE
    SCORE --> S3
    SCORE --> PG

    LAY -.-> MS["Model server (GPU)<br/>semaphore = 2"]
    SPEC -.-> MS
    OCR -.-> MS
    VLM -.-> MS
    TRA -.-> EXT["Translation LLM API"]

    style IR fill:#7c3aed,color:#fff
    style TIR fill:#7c3aed,color:#fff
```

---

## 3. Production evolution

### Giai đoạn 1 — MVP (1 máy, 1 GPU)

```
docker compose: api | worker×2 | model-server | postgres | redis | minio
```

Đủ cho ~50–100 tài liệu/ngày. Chi phí hạ tầng gần bằng 0 ngoài GPU.

### Giai đoạn 2 — Scale ngang phần CPU (khi CPU là nút thắt)

- Worker CPU tách thành nhiều instance, có thể trên máy không GPU.
- Model server vẫn một instance trên máy GPU.
- Thêm queue riêng cho tài liệu lớn (`queue: heavy`) để tài liệu 5 trang không
  bị kẹt sau tài liệu 300 trang. **Đây là cải tiến vận hành có giá trị nhất
  ở giai đoạn này**, và nó chỉ tốn một dòng cấu hình routing.

### Giai đoạn 3 — Scale phần GPU

- Nhiều model server sau một load balancer.
- Tách model server theo loại: server "nhẹ" (layout/OCR/formula, nhiều replica)
  và server "nặng" (VLM, ít replica). Chúng có pattern sử dụng hoàn toàn khác nhau.
- Cân nhắc GPU lớn hơn cho VLM (VRAM là ràng buộc, không phải FLOPS).

### Giai đoạn 4 — Khi nào thật sự cần microservice

Chỉ tách khi có **bằng chứng đo được**:

| Tín hiệu | Tách gì |
|---|---|
| Translation chiếm > 80% thời gian và cần scale độc lập ×10 | translation service |
| Nhiều sản phẩm khác cần "PDF → IR" | document-understanding service (IR là API công khai) |
| Nhóm phát triển > 15 người, xung đột deploy | tách theo ranh giới module đã có sẵn |

Lưu ý: ranh giới module đã được cưỡng chế bằng import-linter từ ngày đầu,
nên việc tách sau này là **cơ học** — không phải viết lại. Đó chính là giá trị
của modular monolith làm đúng.

### Mở rộng tính năng theo thời gian

| Giai đoạn | Tính năng |
|---|---|
| MVP+1 | Formula → LaTeX (render lại thay vì crop ảnh) |
| MVP+1 | Strategy C reflow đầy đủ cho tài liệu 1 cột |
| MVP+2 | Thêm cặp ngôn ngữ (VI→EN, EN→JA…) — kiến trúc đã sẵn sàng |
| MVP+2 | Chỉnh sửa tương tác: người dùng sửa bản dịch, hệ thống render lại từ `translated_ir.json` (rẻ, ~2 s) |
| MVP+3 | Dịch chữ trong hình (image inpainting) |
| MVP+3 | Xuất DOCX/HTML/Markdown từ cùng một IR — **gần như miễn phí**, đây là phần thưởng của việc có IR |
| MVP+4 | Học từ chỉnh sửa của người dùng → làm giàu TM và glossary |

Hai mục đáng chú ý: **chỉnh sửa tương tác** và **xuất nhiều định dạng** đều rất rẻ
vì IR là abstraction trung tâm. Nếu đã đi đường "OCR rồi dịch", cả hai đều
gần như không làm được.

---

## 4. Trả lời trực tiếp `problem.md` §26

| Yêu cầu | Nằm ở |
|---|---|
| 1. Architecture diagram | §2 trên đây + [00 §2](00-overview.md#2-architecture-diagram) |
| 2. Data flow | [00 §3](00-overview.md#3-data-flow--artifact-giữa-các-tầng), sequence diagram [00 §4](00-overview.md#4-sequence-diagram-end-to-end) |
| 3. Document IR schema | [03](03-document-ir.md) + code chạy được `app/domain/ir/models.py` |
| 4. Parser abstraction | [02 §3](02-parsers.md#3-parser-abstraction-ports) + `app/domain/ports.py` |
| 5. VLM integration | [05](05-vlm.md) — gồm cả lý do VLM không được dịch trực tiếp |
| 6. Translation pipeline | [06](06-translation.md) + `app/translation/placeholders.py` |
| 7. PDF renderer design | [07](07-rendering.md) |
| 8. Layout reconstruction algorithm | [07 §3](07-rendering.md#3-layout-engine-column-flow-không-phải-per-box-fitting-adr-5) + `app/rendering/fitting.py` |
| 9. Validation algorithm | [08](08-validation.md) |
| 10. Technology stack | §1 trên đây |
| 11. MVP implementation plan | [11](11-mvp-plan.md) |
| 12. Production evolution | §3 trên đây |

---

## 5. Điều quan trọng nhất

> *"Đừng biến bài toán thành OCR PDF rồi dịch."*

Bảy quyết định dưới đây là những chỗ hệ thống này **thực sự khác** một pipeline OCR-rồi-dịch.
Nếu phải nhớ một danh sách, đây là danh sách đó:

| # | Quyết định | Nếu làm ngược lại |
|---|---|---|
| 1 | **IR hai tầng** (physical + logical) là nguồn sự thật duy nhất | không có chỗ nào biết "đoạn này thuộc section nào" → dịch mất ngữ cảnh |
| 2 | **Nội dung text là inline stream**, không phải `str` | không bảo vệ được công thức ở mức đáng tin |
| 3 | **VLM cho thứ tự & nhãn, native cho nội dung** | LLM bịa/sửa nội dung tài liệu, không ai phát hiện |
| 4 | **Escalation theo region**, có trần ngân sách | chi phí gấp 300×, và một PDF xấu làm sập hệ thống |
| 5 | **Layout là dòng chảy theo cột**, không phải hộp cố định | trang vá víu, hoặc mất chữ |
| 6 | **Completeness dùng `min`, tổng điểm dùng trung bình nhân** | thất bại thảm hoạ bị che sau một điểm số đẹp |
| 7 | **Mất mát phải thành Issue, không bao giờ im lặng** | lỗi tệ nhất của hệ thống trở nên không thể phát hiện |

Bốn trong bảy điều đó (2, 3, 6, 7) là về **không để lỗi trốn thoát**, chứ không phải
về việc làm hệ thống mạnh hơn. Với bài toán dịch tài liệu, đó mới là phần khó.
