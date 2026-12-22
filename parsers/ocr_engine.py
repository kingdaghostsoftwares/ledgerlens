"""Offline PDF renderer + RapidOCR engine with SHA-256 disk caching."""

from __future__ import annotations

from dataclasses import dataclass
import gc
import hashlib
import json
import os
from pathlib import Path
import threading
from typing import Any
import uuid

_OCR_SINGLETON: Any = None
_OCR_LOCK = threading.Lock()
_OCR_PROGRESS_LOCAL = threading.local()


def set_ocr_progress_callback(cb) -> None:
    """Register an optional per-thread callback(page_done, total_pages) during OCR."""
    _OCR_PROGRESS_LOCAL.cb = cb


def get_ocr_engine() -> Any:
    global _OCR_SINGLETON
    if _OCR_SINGLETON is None:
        with _OCR_LOCK:
            if _OCR_SINGLETON is None:
                from rapidocr_onnxruntime import RapidOCR

                _OCR_SINGLETON = RapidOCR()
    return _OCR_SINGLETON


def release_ocr_engine() -> None:
    """Free the ONNX Runtime OCR singleton to reclaim RAM after parsing completes."""
    global _OCR_SINGLETON
    with _OCR_LOCK:
        if _OCR_SINGLETON is not None:
            _OCR_SINGLETON = None
            gc.collect()


@dataclass
class OcrBox:
    """Single OCR-detected text box in PDF point coordinates (top-down Y)."""

    x: float
    y: float
    x2: float
    y2: float
    text: str
    conf: float

    @property
    def cx(self) -> float:
        return (self.x + self.x2) / 2.0

    @property
    def cy(self) -> float:
        return (self.y + self.y2) / 2.0


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            h.update(chunk)
    return h.hexdigest()


def ocr_pdf_pages(
    pdf_path: str | Path,
    password: str = "",
    cache_dir: str | Path | None = None,
    scale: float = 3.0,
    max_pages: int | None = None,
) -> tuple[list[dict], bool]:
    """Render PDF pages and run RapidOCR. Returns (pages_data, from_cache)."""
    path = Path(pdf_path)
    sha = file_sha256(path)

    cache_file: Path | None = None
    if cache_dir is not None:
        cdir = Path(cache_dir)
        cdir.mkdir(parents=True, exist_ok=True)
        cache_file = cdir / f"{sha}_s{scale:.1f}.json"
        if cache_file.exists():
            try:
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
                pages = cached["pages"]
                if max_pages is not None:
                    return pages[:max_pages], True
                return pages, True
            except Exception:
                pass

    import numpy as np
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(str(path), password=password or None)
    engine = get_ocr_engine()
    pages_out: list[dict] = []
    try:
        total = len(doc) if max_pages is None else min(len(doc), max_pages)
        for idx in range(total):
            page = doc[idx]
            bitmap = None
            pil_img = None
            img_np = None
            try:
                w_pt, h_pt = page.get_size()
                bitmap = page.render(scale=scale)
                pil_img = bitmap.to_pil()
                img_np = np.array(pil_img)
                result, _ = engine(img_np)
                boxes: list[dict] = []
                if result:
                    for poly, text, conf in result:
                        xs = [pt[0] / scale for pt in poly]
                        ys = [pt[1] / scale for pt in poly]
                        t = str(text or "").strip()
                        if t:
                            boxes.append(
                                {
                                    "x": round(min(xs), 2),
                                    "y": round(min(ys), 2),
                                    "x2": round(max(xs), 2),
                                    "y2": round(max(ys), 2),
                                    "text": t,
                                    "conf": round(float(conf), 3),
                                }
                            )
                pages_out.append({"page_no": idx + 1, "width": w_pt, "height": h_pt, "boxes": boxes})
            finally:
                if bitmap is not None and hasattr(bitmap, "close"):
                    bitmap.close()
                if hasattr(page, "close"):
                    page.close()
                del pil_img, img_np, bitmap, page
            cb = getattr(_OCR_PROGRESS_LOCAL, "cb", None)
            if cb is not None and max_pages is None:
                try:
                    cb(idx + 1, total)
                except Exception:
                    pass
            if (idx + 1) % 10 == 0:
                gc.collect()
    finally:
        doc.close()

    if cache_file is not None and max_pages is None:
        tmp = cache_file.with_name(f"{cache_file.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp.write_text(json.dumps({"sha256": sha, "pages": pages_out}, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, cache_file)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    return pages_out, False
