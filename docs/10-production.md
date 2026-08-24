# 10 — Production Architecture, Security & Project Structure

---

## 1. Modular monolith vs microservice

Yêu cầu rõ ràng từ `problem.md` §21: *"Tôi không muốn over-engineering."*

### Quyết định: **modular monolith + đúng hai process tách riêng** (ADR-7)

```
┌──────────────────────────────────────────────────────────────┐
│  Process 1: API (FastAPI, uvicorn)                           │
│    - nhận upload, tạo job, trả trạng thái/SSE                │
│    - KHÔNG xử lý PDF                                          │
└──────────────────────────────────────────────────────────────┘
┌──────────────────────────────────────────────────────────────┐
│  Process 2..N: Worker (cùng codebase, chạy lệnh khác)        │
│    parsers | layout | translation | rendering | validation    │
│    - stateless, scale ngang bằng cách chạy thêm process       │
└──────────────────────────────────────────────────────────────┘
┌──────────────────────────────────────────────────────────────┐
│  Process X: Model server (GPU, long-lived)                   │
│    - nạp model MỘT LẦN, phục vụ mọi worker qua HTTP           │
└──────────────────────────────────────────────────────────────┘
```

**Vì sao chỉ tách đúng hai chỗ này:**

| Tách | Lý do |
|---|---|
| API ↔ Worker | xử lý PDF mất 1–3 phút; không thể chiếm request handler. Đây là lý do *kỹ thuật*, không phải kiến trúc thời thượng |
| Worker ↔ Model server | model chiếm VRAM; nếu nạp trong worker thì N worker = N bản copy = OOM ngay. Model server cũng cho phép GPU semaphore tập trung |

**Vì sao KHÔNG tách thêm** (parser service, translation service, render service…):
- Chúng chia sẻ **Document IR** — một cấu trúc lớn. Tách ra nghĩa là serialize
  IR qua network mỗi bước: chậm hơn, phức tạp hơn, không được gì.
- Chúng **luôn chạy tuần tự trong cùng một job**. Không có pattern scale khác nhau để khai thác.
- Ranh giới module đã được cưỡng chế bằng **import-linter** ([00](00-overview.md#5-bounded-contexts--dependency-rule)) —
  ta có được lợi ích của ranh giới rõ ràng mà không trả giá vận hành của microservice.

Khi nào thì tách thêm? Khi có **bằng chứng đo được**: ví dụ translation cần scale
độc lập gấp 10 lần so với parsing. Không phải trước đó.

---

## 2. Job state machine

```mermaid
stateDiagram-v2
    [*] --> QUEUED
    QUEUED --> INSPECTING
    INSPECTING --> REJECTED: fail bảo mật/định dạng
    INSPECTING --> PARSING
    PARSING --> UNDERSTANDING
    UNDERSTANDING --> IR_READY
    IR_READY --> TRANSLATING
    TRANSLATING --> TRANSLATED
    TRANSLATED --> RENDERING
    RENDERING --> VALIDATING
    VALIDATING --> DONE: score đạt
    VALIDATING --> RETRYING: score thấp, còn ngân sách
    RETRYING --> PARSING: escalate tier
    VALIDATING --> NEEDS_REVIEW: score thấp, hết ngân sách
    PARSING --> FAILED: lỗi không phục hồi
    TRANSLATING --> FAILED
    RENDERING --> FAILED
    DONE --> [*]
    NEEDS_REVIEW --> [*]
    FAILED --> [*]
    REJECTED --> [*]
```

### Checkpoint & idempotency

Mỗi mũi tên là một **transaction**: trạng thái mới + artifact được ghi cùng lúc.

| Trạng thái | Artifact ghi ra |
|---|---|
| `INSPECTING` → | `inspection.json` |
| `IR_READY` → | **`ir.json`** |
| `TRANSLATED` → | `translated_ir.json` |
| `RENDERING` → | `layout_plan.json`, `output.pdf` |
| `VALIDATING` → | `report.json` |

Nhờ vậy:
- Worker chết giữa chừng → job resume từ checkpoint gần nhất, không làm lại từ đầu.
- Sửa bug renderer → replay từ `translated_ir.json`, **không cần parse lại, không cần dịch lại**.
  Vòng lặp phát triển renderer từ ~90 s xuống ~2 s. Đây là lợi ích lớn nhất
  của việc coi IR là artifact hạng nhất.
- Mỗi stage phải **idempotent**: chạy lại cho cùng kết quả (temperature=0, seed cố định).

---

## 3. Storage & database

| Nơi lưu | Cái gì | Vì sao |
|---|---|---|
| **Object storage** (MinIO self-host / S3) | `original.pdf`, `ir.json`, `translated_ir.json`, `assets/*`, `output.pdf`, `report.json` | dữ liệu lớn, immutable, cần TTL |
| **PostgreSQL** | job, trạng thái, timing, QualityScore, issue đã tổng hợp, glossary, translation memory, audit | truy vấn, thống kê, transaction |
| **Redis** | queue, khoá phân tán, cache ngắn hạn, rate limit | |

**Không** lưu element IR vào Postgres. IR là document, truy vấn theo id, không cần join —
lưu dưới dạng một object JSON (nén zstd, thường 5–20× nhỏ hơn) là đúng.
Chỉ đẩy vào Postgres những gì cần **truy vấn ngang qua nhiều job**: điểm số, thống kê issue.

Schema tối thiểu:

```sql
CREATE TABLE jobs (
  id            uuid PRIMARY KEY,
  tenant_id     uuid NOT NULL,
  state         text NOT NULL,
  src_lang      text, tgt_lang text,
  n_pages       int,
  doc_class     text,
  latex_origin  real,
  score_overall real,
  scores        jsonb,
  cost          jsonb,      -- gpu_ms, tokens, escalations
  timings       jsonb,
  created_at    timestamptz DEFAULT now(),
  finished_at   timestamptz
);
CREATE INDEX ON jobs (tenant_id, created_at DESC);
CREATE INDEX ON jobs (state) WHERE state NOT IN ('DONE','FAILED','REJECTED');

CREATE TABLE translation_memory (
  hash        bytea PRIMARY KEY,     -- sha256(src + tgt_lang + glossary_ver + model)
  source      text NOT NULL,
  target      text NOT NULL,
  tgt_lang    text NOT NULL,
  domain      text,
  hits        int DEFAULT 0,
  created_at  timestamptz DEFAULT now()
);

CREATE TABLE issues (          -- đã tổng hợp, để thống kê chất lượng theo thời gian
  job_id  uuid REFERENCES jobs(id),
  code    text, severity text, page int, count int
);
```

TTL: `original.pdf` và artifact trung gian xoá sau N ngày (mặc định 7);
`output.pdf` giữ theo chính sách của tenant. Với dữ liệu nhạy cảm, cho phép
tenant chọn "xoá ngay sau khi tải".

---

## 4. Security

PDF là **untrusted input**, và đây là bề mặt tấn công lớn nhất của hệ thống.

### 4.1 Mô hình đe doạ

| Đe doạ | Cơ chế | Phòng thủ |
|---|---|---|
| **JavaScript nhúng** | `/JS`, `/JavaScript`, `/OpenAction`, `/AA` | quét xref, **strip** trước khi xử lý; không renderer nào của ta thực thi JS |
| **File nhúng** | `/EmbeddedFile`, `/Filespec` | strip; không bao giờ ghi ra đĩa |
| **Tải tài nguyên ngoài** | `/URI`, remote XObject, `/Launch` | **sandbox không có network** — biện pháp mạnh nhất |
| **Decompression bomb** | stream nén tỉ lệ 1000:1 | giới hạn tổng byte giải nén; kiểm tra tỉ lệ trước khi decode |
| **Image bomb** | ảnh 60000×60000 khai báo trong xref | đọc `/Width`×`/Height` **trước khi decode**; trần 100 MPixel |
| **Huge page count** | 50.000 trang | trần cứng (mặc định 1.000), reject sớm |
| **Malformed / fuzzing** | cấu trúc hỏng làm crash parser | chạy trong process riêng; crash = job fail, không phải service fail |
| **Memory exhaustion** | đệ quy sâu, object graph vòng | `RLIMIT_AS`, timeout, giới hạn độ sâu đệ quy |
| **Zip bomb trong PDF** | ObjStm lồng nhau | giới hạn số object, số lần giải nén |
| **Prompt injection** | text ẩn hướng dẫn model | xem [05](05-vlm.md#8-prompt-injection-qua-nội-dung-pdf) |
| **PDF mã hoá** | cần mật khẩu | reject hoặc yêu cầu mật khẩu; không brute-force |

### 4.2 Sandbox

```yaml
# Container xử lý PDF
network_mode: none                # quan trọng nhất
read_only: true
user: "10001:10001"
cap_drop: [ALL]
security_opt:
  - no-new-privileges:true
  - seccomp:./seccomp-pdf.json    # chặn syscall không cần thiết
tmpfs:
  /tmp: { size: 512m, mode: 1777, noexec: true }
mem_limit: 3g
pids_limit: 128
cpus: 2.0
ulimits:
  nofile: 512
  fsize: 536870912                # 512 MB
```

Trong Python, thêm một lớp nữa:

```python
LIMITS = ResourceLimits(
    max_file_bytes=200 * 1024 * 1024,
    max_pages=1000,
    max_pixels_per_image=100_000_000,
    max_total_decompressed=1024 * 1024 * 1024,
    max_objects=500_000,
    wall_timeout_s=120,
    rss_limit_mb=2048,
)
```

`network_mode: none` là biện pháp có **tỉ lệ hiệu quả trên công sức cao nhất**:
nó vô hiệu hoá cả một lớp tấn công (SSRF, exfiltration, tải payload) bằng một dòng config.

### 4.3 Pipeline làm sạch đầu vào

```python
def sanitize(raw: Path) -> Path:
    check_magic(raw)                        # %PDF-
    check_size(raw, LIMITS.max_file_bytes)
    with pikepdf.open(raw) as pdf:
        if pdf.is_encrypted: raise Rejected("encrypted")
        if len(pdf.pages) > LIMITS.max_pages: raise Rejected("too_many_pages")
        strip_keys(pdf, ["/JS", "/JavaScript", "/OpenAction", "/AA",
                         "/Launch", "/EmbeddedFiles", "/RichMedia", "/Movie"])
        check_image_dimensions(pdf, LIMITS.max_pixels_per_image)
        pdf.save(clean_path, fix_metadata_version=True, linearize=False)
    return clean_path
```

Làm sạch bằng `pikepdf` (dựng lại object graph) cũng loại luôn phần lớn PDF dị dạng —
một tác dụng phụ có giá trị: parser downstream nhận đầu vào đã chuẩn hoá.

### 4.4 Bảo mật đầu ra

- PDF sinh ra **không chứa JS, không action, không embedded file** — vì ta dựng lại, không copy.
- Xoá metadata gốc trừ khi người dùng yêu cầu giữ (metadata PDF hay chứa tên tác giả, đường dẫn máy).
- Với Strategy B, chú ý: **redaction phải xoá thật**, không chỉ vẽ hộp trắng đè lên.
  `page.apply_redactions()` xoá nội dung khỏi content stream; vẽ hình chữ nhật trắng
  thì text gốc vẫn copy được ra — vừa là lỗi bảo mật vừa làm hỏng round-trip validation.

### 4.5 Multi-tenant & quyền riêng tư

- Object storage phân theo prefix `tenant_id/job_id/`, IAM policy theo prefix.
- Signed URL có hạn ngắn (15 phút) cho download.
- **Egress dữ liệu**: dùng translation API nghĩa là nội dung tài liệu rời khỏi hệ thống.
  Phải là **quyết định có ý thức của tenant**, có cờ bật/tắt và có đường on-prem thay thế
  (xem [05](05-vlm.md#6-model-dịch--vì-sao-dùng-api-ở-mvp)). Ghi rõ trong audit log.
- Log **không bao giờ** chứa nội dung tài liệu — chỉ id, số đo, mã lỗi.

---

## 5. Project structure

```
app/
├── api/                    # FastAPI: route, schema request/response, auth, SSE
│   ├── routes/             #   jobs.py, health.py, artifacts.py
│   ├── deps.py             #   dependency injection
│   └── schemas.py          #   DTO của API — KHÁC với domain model
│
├── domain/                 # ★ thuần Python + Pydantic. Không I/O, không lib bên thứ 3 nặng
│   ├── ir/                 #   Document IR: enums, geometry, inline, models
│   ├── document/           #   quy tắc nghiệp vụ: classify, academic hierarchy, quality score
│   ├── translation/        #   TranslationUnit, glossary, config
│   └── ports.py            #   Protocol: Parser, Translator, Renderer, Validator
│
├── parsers/                # adapter cho Document Understanding
│   ├── pdf/                #   PyMuPDF/pypdfium2 native extraction, sanitize
│   ├── layout/             #   geometric analyzer + layout model client
│   ├── ocr/                #   PP-OCR client
│   ├── vlm/                #   VLM client, prompt, output parser
│   └── orchestrator.py     #   escalation ladder, quality gate, budget
│
├── layout/                 # thuật toán thuần: reading order, banding, column detect
│
├── translation/            # placeholder registry, segmentation, provider adapter, TM
│
├── rendering/              # layout engine (thuần) + PDF renderer (adapter) + fonts
│   ├── engine/             #   fitting.py, tables.py, flow.py  — KHÔNG chạm PDF
│   └── pdf/                #   pymupdf_renderer.py, reportlab_renderer.py
│
├── validation/             # deterministic checks, visual diff, VLM judge, scoring
│
├── workers/                # định nghĩa task, state machine, checkpoint, retry
│
├── storage/                # object storage, repository Postgres, cache Redis
│
├── infrastructure/         # config, logging, telemetry, DI container, model server client
│
└── benchmarks/             # harness đo hiệu năng, corpus runner
```

### Trách nhiệm từng module

| Module | Chịu trách nhiệm | **Không** được làm |
|---|---|---|
| `api` | HTTP, xác thực, nhận file, trả trạng thái | xử lý PDF, gọi model |
| `domain` | định nghĩa dữ liệu và bất biến; quy tắc nghiệp vụ thuần | I/O bất kỳ, biết về PyMuPDF/torch/HTTP |
| `parsers` | PDF → IR; escalation; quality gate | biết về translation hay rendering |
| `layout` | thuật toán hình học thuần | I/O, gọi model |
| `translation` | IR → IR đã dịch | biết về PDF, bbox, font |
| `rendering` | IR đã dịch → PDF | gọi lại parser, gọi LLM |
| `validation` | kiểm tra và chấm điểm | sửa nội dung |
| `workers` | điều phối, trạng thái, retry | chứa logic nghiệp vụ |
| `storage` | đọc/ghi bền vững | biết ý nghĩa dữ liệu |
| `infrastructure` | config, log, DI, metric | logic nghiệp vụ |

Hai ranh giới đáng nhấn mạnh:

1. **`rendering/engine` không chạm PDF.** Nó là hàm thuần: IR → `LayoutPlan`.
   Test bằng số học, chạy mili-giây, đổi renderer không ảnh hưởng.
2. **`api/schemas.py` khác `domain/ir/models.py`.** DTO của API có thể ổn định
   trong khi IR tiến hoá, và ngược lại. Trộn hai thứ này là cách chắc chắn nhất
   để một thay đổi nhỏ trong IR phá vỡ hợp đồng API công khai.

---

## 6. Observability

| Loại | Nội dung |
|---|---|
| **Metric** | thời gian theo stage (histogram), `escalation_rate` theo tier, `vlm_pages_total`, `translation_tokens`, `quality_score` (histogram), `job_state` (gauge), `gpu_vram_used` |
| **Log có cấu trúc** | `job_id`, `tenant_id`, `stage`, `page`, `tier`, `duration_ms`, `issue_code` — **không bao giờ có nội dung tài liệu** |
| **Trace** | một span cho mỗi stage, span con cho mỗi lần gọi model |
| **Artifact debug** | với job có `score < 0.75`, tự động lưu `ir.json` + ảnh trang + `layout_plan.json` vào bucket debug (có TTL) |

Metric quan trọng nhất cần theo dõi hằng ngày: **phân bố `escalation_rate` và `quality_score`**.
Chúng dịch chuyển khi corpus người dùng thay đổi, và là tín hiệu sớm nhất
báo rằng ngưỡng gate cần calibrate lại.
