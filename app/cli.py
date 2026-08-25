"""CLI entry point cho PDF Translation Pipeline.

Sử dụng:
    python -m app.cli input.pdf -o output.pdf
    python -m app.cli input.pdf --source-lang en --target-lang vi
    python -m app.cli input.pdf --config conf/conf.json
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def main():

    parser = argparse.ArgumentParser(
        description="PDF Translation Pipeline — dịch tài liệu PDF",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("input_pdf", help="Đường dẫn file PDF đầu vào")
    parser.add_argument("-o", "--output", help="Đường dẫn file PDF đầu ra (mặc định: input_translated.pdf)")
    parser.add_argument("--source-lang", default="en", help="Ngôn ngữ nguồn (mặc định: en)")
    parser.add_argument("--target-lang", default="vi", help="Ngôn ngữ đích (mặc định: vi)")
    parser.add_argument("--config", help="Đường dẫn conf.json (mặc định: conf/conf.json)")
    parser.add_argument("--skip-translation", action="store_true", help="Chỉ extract + build IR, không dịch")
    parser.add_argument("--strategy", default="auto", choices=["auto", "A", "B"], help="Chiến lược render")
    parser.add_argument("--max-loops", type=int, default=30,
                        help="Số lần retry tối đa khi VLM phát hiện lỗi (mặc định: 30)")
    parser.add_argument("--save-ir", action="store_true", help="Lưu DocumentIR ra JSON (luôn bật)")
    parser.add_argument("--debug", action="store_true", help="In debug info")

    args = parser.parse_args()

    # Kiểm tra file đầu vào
    input_path = Path(args.input_pdf)
    if not input_path.exists():
        print(f"❌ File không tồn tại: {args.input_pdf}")
        sys.exit(1)
    if input_path.suffix.lower() not in (".pdf",):
        print(f"❌ File phải có định dạng PDF: {args.input_pdf}")
        sys.exit(1)

    # Kiểm tra conf
    if args.config:
        conf_path = Path(args.config)
        if not conf_path.exists():
            print(f"❌ Conf file không tồn tại: {args.config}")
            sys.exit(1)

    # Xác định output
    output = args.output
    if output is None:
        output = str(input_path.parent / f"{input_path.stem}_translated{input_path.suffix}")

    print("=" * 60)
    print("  PDF TRANSLATION PIPELINE")
    print("=" * 60)
    print()

    try:
        from app.workers.pdf_pipeline import run_pipeline

        result = run_pipeline(
            str(input_path),
            output,
            source_lang=args.source_lang,
            target_lang=args.target_lang,
            conf_path=args.config,
            strategy=args.strategy,
            skip_translation=args.skip_translation,
            debug=args.debug,
            max_loops=args.max_loops,
        )

        print()
        issues_count = result.get("issues", 0)
        loops = result.get("loops", 1)
        max_loops = result.get("max_loops", 1)
        out_path = result.get("output") or ""

        # Nói rõ CÓ ghi file hay không. "Pipeline hoàn tất" mà không có PDF nào
        # được sinh ra là thông báo gây hiểu nhầm — người dùng đi tìm file.
        if not out_path:
            print(f"✅ Hoàn tất — chỉ dựng IR, KHÔNG ghi PDF "
                  f"({result.get('elements', 0)} element, {result.get('pages', 0)} trang)")
        elif issues_count == 0:
            print(f"✅ Hoàn tất — không có lỗi! ({loops}/{max_loops} loops)")
            print(f"   Đã ghi: {out_path}")
        else:
            print(f"⚠️  Hoàn tất — {issues_count} issue(s) ({loops}/{max_loops} loops)")
            print(f"   Đã ghi: {out_path}")

        sys.exit(0)

    except ImportError as e:
        print(f"❌ Lỗi import: {e}")
        print("\nHãy đảm bảo đã cài đặt thư viện:")
        print("  pip install pymupdf httpx pydantic")
        sys.exit(1)
    except Exception as e:
        print(f"❌ Lỗi: {e}")
        if args.debug:
            import traceback
            traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
