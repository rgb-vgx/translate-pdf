"""Adapter cho Document Understanding: PDF -> IR.

Chứa: native extraction (PyMuPDF), layout analyzer, OCR client, VLM client,
và orchestrator điều phối escalation ladder + quality gate + escalation budget.

Ràng buộc (P1, cưỡng chế bằng import-linter): KHÔNG được import app.translation
hay app.rendering. Test được bằng cách parse một PDF ra IR mà không cần API key nào.
"""
