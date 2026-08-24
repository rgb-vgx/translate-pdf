# 00 — Architecture Overview & Data Flow

## 1. Nguyên tắc thiết kế (bất biến)

| # | Nguyên tắc | Hệ quả kỹ thuật |
|---|-----------|-----------------|
| P1 | Document Understanding **không** phụ thuộc translation | `app/parsers/**` không import `app/translation/**`. Test: parse một PDF ra IR mà không cần API key nào. |
| P2 | Translation **không** biết PDF tồn tại | Translator nhận `list[TranslationUnit]`, trả `list[TranslatedUnit]`. Không có `page`, `bbox`, `font` trong signature. |
| P3 | Renderer chỉ nhận **Translated IR** | Renderer không mở lại PDF gốc để "đoán"; nếu cần nền trang thì nền đó phải là một artifact (`PageCanvas`) do Understanding sinh ra. |
| P4 | VLM là **một component**, không phải kiến trúc | VLM nằm sau interface `RegionRecognizer`; có thể tắt hoàn toàn bằng config. |
| P5 | **Deterministic first** | VLM chỉ chạy khi quality gate của tầng dưới fail. Mặc định `vlm.mode = "fallback"`. |
| P6 | Không tầng nào được **im lặng bỏ nội dung** | Mọi mất mát phải thành `confidence` thấp + `issue` trong report, không phải text biến mất. |

> P6 là nguyên tắc quan trọng nhất về mặt sản phẩm: người dùng chấp nhận một trang xấu,
> nhưng không chấp nhận một trang **thiếu đoạn văn mà không ai báo**.

---

## 2. Architecture diagram

```mermaid
flowchart TB
    subgraph CLIENT["Client"]
        UP["Upload PDF"]
        DL["Download translated.pdf + report"]
    end

    subgraph API["API layer - FastAPI"]
        REST["REST /jobs"]
        SSE["SSE /jobs/id/events"]
    end

    subgraph QUEUE["Job queue - Redis + Dramatiq"]
        QC["queue: cpu"]
        QG["queue: gpu"]
    end

    subgraph WORKER["PDF Worker (modular monolith)"]
        direction TB
        INS["1. Inspector (sandboxed)"]
        CLS["2. Classifier"]
        PAR["3. Parser orchestrator - escalation ladder"]
        IRB["4. IR Builder + reading order"]
        SEM["5. Semantic segmentation"]
        PRO["6. Protected-content extraction"]
        TRA["7. Translation orchestrator"]
        LAY["8. Layout calculation - column flow"]
        REN["9. PDF Renderer"]
        VAL["10. Validation: deterministic then visual"]
    end

    subgraph GPU["Model server (long-lived, GPU)"]
        LAYM["Layout: DocLayout-YOLO / PP-DocLayoutV2"]
        OCRM["OCR: PP-OCRv5"]
        FORM["Formula: UniMERNet / pix2tex"]
        TAB["Table structure: SLANet++ / StructEqTable"]
        VLM["Document VLM: PaddleOCR-VL / dots.ocr"]
    end

    subgraph EXT["External"]
        LLM["Translation LLM API"]
    end

    subgraph STORE["Storage"]
        OBJ[("Object storage S3/MinIO: pdf, ir.json, assets, report")]
        PG[("PostgreSQL: jobs, scores, audit, TM")]
        RED[("Redis: queue + cache")]
    end

    UP --> REST --> QC
    REST --> PG
    QC --> INS --> CLS --> PAR
    PAR -. escalate .-> QG
    QG --> GPU
    PAR --> IRB --> SEM --> PRO --> TRA
    TRA <--> LLM
    TRA --> LAY --> REN --> VAL
    VAL -. "flagged pages only" .-> VLM
    VAL --> OBJ
    IRB --> OBJ
    WORKER --> PG
    WORKER <--> RED
    OBJ --> DL
    SSE --> DL
```

**Điểm cần chú ý:**

- `PAR` (parser orchestrator) là chỗ **duy nhất** được phép gọi GPU trong pha understanding, và nó gọi **theo region** chứ không theo trang.
- `VAL` chỉ gọi VLM cho các trang đã bị deterministic check gắn cờ — không phải mọi trang.
- Object storage giữ `ir.json` như **artifact hạng nhất**: có thể replay từ IR mà không parse lại. Điều này cực kỳ quan trọng khi tune renderer — vòng lặp phát triển renderer giảm từ phút xuống giây.

---

## 3. Data flow — artifact giữa các tầng

```mermaid
flowchart LR
    A["original.pdf"] --> B["InspectionReport (features per-page)"]
    B --> C["DocumentClass + ParserPlan"]
    C --> D["RawExtraction: spans, images, drawings"]
    D --> E["LayoutRegions: label + bbox + order"]
    E --> F["DocumentIR v1: physical + logical"]
    F --> G["TranslationUnit[] + PlaceholderRegistry"]
    G --> H["TranslatedUnit[]"]
    H --> I["TranslatedIR: same ids, new content"]
    I --> J["LayoutPlan: boxes, font, size, line breaks"]
    J --> K["translated.pdf"]
    K --> L["ValidationReport + QualityScore"]
```

**Bất biến quan trọng:** `TranslatedIR` có **cùng tập element id** với `DocumentIR`.
Dịch không được tạo/xóa element, chỉ thay `content`. Việc này biến kiểm tra completeness
thành một phép so sánh tập hợp id — rẻ và không thể sai sót.

---

## 4. Sequence diagram end-to-end

```mermaid
sequenceDiagram
    autonumber
    actor U as User
    participant API as API
    participant Q as Queue
    participant W as PDF Worker
    participant SB as Sandbox
    participant M as Model Server GPU
    participant T as Translation LLM
    participant S as Object Storage

    U->>API: POST /jobs (pdf, src=en, tgt=vi)
    API->>S: put original.pdf
    API->>Q: enqueue job(cpu)
    API-->>U: 202 job_id

    Q->>W: dispatch
    W->>SB: inspect(pdf) no-network, rlimits
    SB-->>W: InspectionReport per-page features
    W->>W: classify - ACADEMIC_PDF, latex_score 0.86

    Note over W: Parser plan: native then layout then specialist. VLM = fallback only.

    loop each page
        W->>SB: native_extract(page)
        SB-->>W: spans + images + drawings
        W->>W: quality_gate(page)
        alt gate FAIL (garbled CID / empty text)
            W->>M: OCR or VLM full page
            M-->>W: text regions
        else gate PASS
            W->>M: layout_detect(page image) 20-40ms
            M-->>W: regions label+bbox+order
            W->>W: reconcile native spans with regions
        end
        loop each high-risk region (table, formula)
            W->>M: recognize_region(crop)
            M-->>W: latex / table structure
        end
    end

    W->>W: reading order (span-aware XY-cut)
    W->>W: build logical tree (academic hierarchy)
    W->>S: put ir.json
    W->>W: extract protected content into PlaceholderRegistry
    W->>W: segment into TranslationUnit[]

    loop batches, ordered, concurrency N
        W->>T: translate(units + context + glossary)
        T-->>W: translated text, placeholders intact
        W->>W: verify placeholders, repair or retry
    end

    W->>W: restore placeholders into TranslatedIR
    W->>S: put translated_ir.json
    W->>W: layout calculation (column-flow + fitting)
    W->>W: render (redact+draw or reflow)
    W->>W: deterministic validation
    alt flagged pages exist
        W->>M: VLM visual diff original vs translated
        M-->>W: structured findings JSON
    end
    W->>W: compute QualityScore
    W->>S: put translated.pdf + report.json
    W-->>API: job done
    API-->>U: SSE done then download
```

---

## 5. Bounded contexts & dependency rule

```
        +-----------------------------------------------+
        |                  app/domain                   |   <- thuần Python + Pydantic
        |   ir/  document/  translation/  ports.py      |      KHÔNG import: fitz, torch,
        |   (models, invariants, ports/Protocol)        |      httpx, boto3, sqlalchemy
        +---------------^---------------^---------------+
                        |               |
        +---------------+--+  +---------+--------+  +------------------+
        |    parsers/      |  |   translation/   |  |    rendering/    |
        | pdf/ ocr/ vlm/   |  | providers, gloss |  | pdf/ fonts/      |
        +------------------+  +------------------+  +------------------+
                        ^               ^               ^
                        +-------+-------+---------------+
                          +-----+------+
                          |  workers/  |  <- orchestration, biết tất cả
                          +------------+
```

Quy tắc cưỡng chế bằng CI (`import-linter`):

```ini
[importlinter:contract:layers]
name = Domain must stay pure
type = layers
layers =
    app.workers
    app.parsers | app.translation | app.rendering | app.validation
    app.domain

[importlinter:contract:no-pdf-in-domain]
name = Domain khong duoc biet PDF
type = forbidden
source_modules = app.domain
forbidden_modules = fitz, pypdfium2, pikepdf, reportlab, torch, httpx
```

Đây là cách **cưỡng chế** P1/P2/P3 bằng CI, không phải bằng thiện chí của dev.

---

## 6. Nơi mỗi câu hỏi trong `problem.md` được trả lời

| Mục problem.md | Tài liệu |
|---|---|
| §3 PDF Classification, LaTeX detection | [01-classification.md](01-classification.md) |
| §4 Parser strategy, §19 Fallback | [02-parsers.md](02-parsers.md) |
| §5 Document IR, §11 Tables, §12 Equations | [03-document-ir.md](03-document-ir.md) |
| §6 Reading order | [04-reading-order.md](04-reading-order.md) |
| §7 Academic PDF | [01](01-classification.md) (detect) + [03](03-document-ir.md) (hierarchy) |
| §8 VLM đánh giá, §9 VLM không dịch trực tiếp | [05-vlm.md](05-vlm.md) |
| §10 Protected content | [06-translation.md](06-translation.md) |
| §13 Rendering, §14 Strategy A/B/C, §15 Renderer | [07-rendering.md](07-rendering.md) |
| §16 Visual validation, §17 Quality score | [08-validation.md](08-validation.md) |
| §20 Performance | [09-performance.md](09-performance.md) |
| §21 Production, §22 Security, §23 Project structure | [10-production.md](10-production.md) |
| §25 MVP | [11-mvp-plan.md](11-mvp-plan.md) |
| §24 Technology, §26 Kết luận | [12-final-stack.md](12-final-stack.md) |
