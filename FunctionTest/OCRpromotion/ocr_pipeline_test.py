import argparse
import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass
from typing import Any, Dict, List, Tuple

try:
    import fitz  # PyMuPDF
except Exception:
    fitz = None

try:
    from pdf2image import convert_from_path
except Exception:
    convert_from_path = None

try:
    from PIL import Image
except Exception:
    Image = None

try:
    import pytesseract
except Exception:
    pytesseract = None

try:
    import numpy as np
except Exception:
    np = None

try:
    from paddleocr import PaddleOCR
    PADDLE_IMPORT_ERROR = None
except Exception as exc:
    PaddleOCR = None
    PADDLE_IMPORT_ERROR = exc

try:
    from paddleocr import FormulaRecognitionPipeline
    FORMULA_PIPELINE_IMPORT_ERROR = None
except Exception as exc:
    FormulaRecognitionPipeline = None
    FORMULA_PIPELINE_IMPORT_ERROR = exc


# 基础配置
config: Dict[str, Any] = {
    "min_chunk_size": 80,
    "max_chunk_size": 2000,
    "garbled_char_threshold": 0.30,
    "heading_font_threshold": 14,
    "hist_bin": 200,
    "output_dir": os.path.join(os.path.dirname(__file__), "data"),
    "dpi": 250,
    "tesseract_cmd": r"C:\\Program Files\\Tesseract-OCR\\tesseract.exe",
    "tesseract_oem": 3,
    "tesseract_psm": 6,
    "tesseract_conf_threshold": 30,
    "header_ratio": 0.05,
    "footer_ratio": 0.05,
    "chunk_fallback_size": 512,
    "chunk_fallback_overlap": 50,
    "poppler_path": None,
    "ocr_backend": "auto",  # auto | paddle_formula | tesseract | pymupdf
    "paddle_lang": "ch",
    "paddle_use_angle_cls": True,
    "paddle_use_gpu": True,
    "paddle_formula_device": "gpu",
    "paddle_formula_use_layout_detection": True,
    "paddle_formula_use_doc_orientation": False,
    "paddle_formula_use_doc_unwarping": False,
    "formula_detector_conf_threshold": 0.3,
    "formula_inline_overlap_threshold": 0.4,
}


def setup_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")


def _pt_from_px(px: float, dpi: int) -> float:
    return px * 72.0 / max(dpi, 1)


def _is_header_footer(y0: float, y1: float, page_height: float) -> bool:
    if page_height <= 0:
        return False
    if y0 <= page_height * config["header_ratio"]:
        return True
    if y1 >= page_height * (1.0 - config["footer_ratio"]):
        return True
    return False


def _bbox_from_any(box: Any) -> List[float] | None:
    if not box:
        return None
    if isinstance(box, (list, tuple)) and len(box) == 4 and isinstance(box[0], (int, float)):
        x0, y0, x1, y1 = map(float, box)
        return [x0, y0, x1, y1]
    if isinstance(box, (list, tuple)) and len(box) >= 4:
        try:
            xs = [float(p[0]) for p in box]
            ys = [float(p[1]) for p in box]
        except Exception:
            return None
        return [min(xs), min(ys), max(xs), max(ys)]
    return None


def _overlap_ratio(a: List[float], b: List[float]) -> float:
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    ix0, iy0 = max(ax0, bx0), max(ay0, by0)
    ix1, iy1 = min(ax1, bx1), min(ay1, by1)
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = (ix1 - ix0) * (iy1 - iy0)
    a_area = max((ax1 - ax0) * (ay1 - ay0), 1.0)
    b_area = max((bx1 - bx0) * (by1 - by0), 1.0)
    return inter / min(a_area, b_area)


@dataclass
class DocumentContext:
    blocks: List[Dict[str, Any]]
    source: str  # builtin | pymupdf | tesseract | paddle_formula | text


class DocumentLoader:
    """优先 PaddleOCR + 公式识别；失败则 PyMuPDF；再到 Tesseract；最后文本/内置样例。"""

    def _get_paddle(self) -> Any:
        if PaddleOCR is None:
            return None
        if not hasattr(self, "_paddle") or self._paddle is None:
            self._paddle = PaddleOCR(
                use_angle_cls=config["paddle_use_angle_cls"],
                lang=config["paddle_lang"],
                use_gpu=config["paddle_use_gpu"],
                show_log=False,
            )
        return self._paddle

    def _get_formula_pipeline(self) -> Any:
        if FormulaRecognitionPipeline is None:
            return None
        if not hasattr(self, "_formula_pipeline") or self._formula_pipeline is None:
            self._formula_pipeline = FormulaRecognitionPipeline(device=config["paddle_formula_device"])
        return self._formula_pipeline

    def _extract_formulas_from_pipeline(self, outputs: Any, img: Image.Image) -> List[Dict[str, Any]]:
        if outputs is None:
            return []
        if not isinstance(outputs, list):
            outputs = [outputs]

        formulas: List[Dict[str, Any]] = []

        def load_result_json(res: Any) -> Any:
            if isinstance(res, (dict, list)):
                return res
            with tempfile.TemporaryDirectory() as tmpdir:
                if hasattr(res, "save_to_json"):
                    try:
                        res.save_to_json(save_path=tmpdir)
                        json_files = [
                            f for f in os.listdir(tmpdir) if f.lower().endswith(".json")
                        ]
                        if json_files:
                            json_files.sort(
                                key=lambda f: os.path.getmtime(os.path.join(tmpdir, f)),
                                reverse=True,
                            )
                            with open(os.path.join(tmpdir, json_files[0]), "r", encoding="utf-8") as f:
                                return json.load(f)
                    except Exception as exc:
                        logging.warning("读取公式管线 JSON 失败: %s", exc)
            for attr in ("json", "to_json", "to_dict", "dict", "result"):
                if not hasattr(res, attr):
                    continue
                try:
                    val = getattr(res, attr)
                    val = val() if callable(val) else val
                    if isinstance(val, (dict, list)):
                        return val
                    if isinstance(val, str):
                        return json.loads(val)
                except Exception:
                    continue
            return None

        def collect(node: Any, path: str) -> None:
            if isinstance(node, dict):
                label = str(
                    node.get("label") or node.get("type") or node.get("category") or node.get("class") or ""
                ).lower()
                text = None
                if isinstance(node.get("latex"), str):
                    text = node.get("latex")
                elif isinstance(node.get("formula"), str):
                    text = node.get("formula")
                elif isinstance(node.get("text"), str) and (
                    "formula" in label or "formula" in path or "latex" in path
                ):
                    text = node.get("text")
                if text:
                    bbox = _bbox_from_any(
                        node.get("bbox") or node.get("box") or node.get("position") or node.get("points")
                    )
                    if bbox is not None:
                        score = node.get("score") or node.get("conf") or node.get("confidence")
                        conf = None
                        if isinstance(score, (int, float)):
                            conf = float(score) * 100.0 if float(score) <= 1.0 else float(score)
                        if conf is None or conf >= config["formula_detector_conf_threshold"] * 100.0:
                            formulas.append(
                                {
                                    "bbox": bbox,
                                    "latex": text,
                                    "conf": conf,
                                }
                            )
                for k, v in node.items():
                    collect(v, f"{path}/{str(k).lower()}")
            elif isinstance(node, list):
                for v in node:
                    collect(v, path)

        for res in outputs:
            data = load_result_json(res)
            if data is None:
                continue
            collect(data, "")

        # 去重（同 bbox + latex）
        uniq: Dict[Tuple[float, float, float, float, str], Dict[str, Any]] = {}
        for f in formulas:
            x0, y0, x1, y1 = f["bbox"]
            key = (round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2), f["latex"])
            if key not in uniq:
                uniq[key] = f
        return list(uniq.values())

    def _render_and_ocr_paddle_formula(self, pdf_path: str) -> List[Dict[str, Any]]:
        if convert_from_path is None or Image is None or np is None:
            logging.warning("缺少 pdf2image/PIL/numpy，跳过 PaddleOCR + 公式识别")
            return []
        if PaddleOCR is None or FormulaRecognitionPipeline is None:
            logging.warning("缺少 PaddleOCR/FormulaRecognitionPipeline，跳过 PaddleOCR + 公式识别")
            if PADDLE_IMPORT_ERROR is not None:
                logging.warning("PaddleOCR 导入失败: %s", PADDLE_IMPORT_ERROR)
            if FORMULA_PIPELINE_IMPORT_ERROR is not None:
                logging.warning("FormulaRecognitionPipeline 导入失败: %s", FORMULA_PIPELINE_IMPORT_ERROR)
            return []

        ocr = self._get_paddle()
        pipeline = self._get_formula_pipeline()
        if ocr is None or pipeline is None:
            return []

        logging.info("开始渲染 PDF 并调用 PaddleOCR + 公式检测 + LaTeX-OCR")
        results: List[Dict[str, Any]] = []
        with tempfile.TemporaryDirectory() as tmpdir:
            kwargs = {"dpi": config["dpi"], "output_folder": tmpdir, "fmt": "png"}
            if config.get("poppler_path"):
                kwargs["poppler_path"] = config["poppler_path"]
            images = convert_from_path(pdf_path, **kwargs)
            for page_idx, img in enumerate(images):
                page_h = float(img.size[1])
                np_img = np.array(img)

                # 1) 文本 OCR
                ocr_res = ocr.ocr(np_img, cls=config["paddle_use_angle_cls"])
                if isinstance(ocr_res, list) and len(ocr_res) == 1 and isinstance(ocr_res[0], list):
                    ocr_res = ocr_res[0]

                line_entries: List[Dict[str, Any]] = []
                for line in ocr_res or []:
                    if not line or len(line) < 2:
                        continue
                    bbox = _bbox_from_any(line[0])
                    if bbox is None:
                        continue
                    if _is_header_footer(bbox[1], bbox[3], page_h):
                        continue
                    text_info = line[1]
                    if isinstance(text_info, (list, tuple)) and len(text_info) >= 2:
                        text = str(text_info[0]).strip()
                        conf = float(text_info[1]) * 100.0
                    else:
                        text = str(text_info).strip()
                        conf = None
                    if not text:
                        continue
                    x0, y0, x1, y1 = bbox
                    line_entries.append(
                        {
                            "parts": [((x0 + x1) / 2.0, text)],
                            "bbox": [x0, y0, x1, y1],
                            "confs": [conf] if conf is not None else [],
                            "heights": [y1 - y0],
                            "page_num": page_idx + 1,
                            "force_newline": False,
                        }
                    )

                # 2) 公式识别（PaddleOCR 公式管线）
                formula_boxes: List[Dict[str, Any]] = []
                try:
                    formula_output = pipeline.predict(
                        np_img,
                        use_layout_detection=config["paddle_formula_use_layout_detection"],
                        use_doc_orientation_classify=config["paddle_formula_use_doc_orientation"],
                        use_doc_unwarping=config["paddle_formula_use_doc_unwarping"],
                    )
                except Exception as exc:
                    logging.warning("公式识别管线失败: %s", exc)
                    formula_output = []

                formula_boxes = self._extract_formulas_from_pipeline(formula_output, img)

                if formula_boxes:
                    filtered_lines = []
                    for entry in line_entries:
                        text_len = sum(len(part[1]) for part in entry.get("parts", []))
                        overlapped = any(
                            _overlap_ratio(entry["bbox"], f["bbox"]) >= 0.6 for f in formula_boxes
                        )
                        if overlapped and text_len <= 6:
                            continue
                        filtered_lines.append(entry)
                    line_entries = filtered_lines

                for f in formula_boxes:
                    fx0, fy0, fx1, fy1 = f["bbox"]
                    latex = f.get("latex", "")
                    if not latex:
                        continue
                    best = None
                    best_score = 0.0
                    for entry in line_entries:
                        overlap = _overlap_ratio(entry["bbox"], f["bbox"])
                        if overlap > best_score:
                            best_score = overlap
                            best = entry
                    is_inline = best is not None and best_score >= config["formula_inline_overlap_threshold"]
                    if is_inline:
                        text = f"${latex}$"
                    else:
                        text = f"$${latex}$$"
                    line_entry = {
                        "parts": [((fx0 + fx1) / 2.0, text)],
                        "bbox": [fx0, fy0, fx1, fy1],
                        "confs": [f["conf"]] if isinstance(f.get("conf"), (int, float)) else [],
                        "heights": [fy1 - fy0],
                        "page_num": page_idx + 1,
                        "force_newline": not is_inline,
                    }
                    if is_inline and best is not None:
                        best["parts"].append(((fx0 + fx1) / 2.0, text))
                        best["confs"].extend(line_entry["confs"])
                        best["heights"].extend(line_entry["heights"])
                        best["bbox"][0] = min(best["bbox"][0], fx0)
                        best["bbox"][1] = min(best["bbox"][1], fy0)
                        best["bbox"][2] = max(best["bbox"][2], fx1)
                        best["bbox"][3] = max(best["bbox"][3], fy1)
                        continue
                    line_entries.append(line_entry)

                # 3) 合并成行级 block
                line_entries.sort(key=lambda e: (e["page_num"], e["bbox"][1], e["bbox"][0]))
                for entry in line_entries:
                    line_text = " ".join(text for _, text in sorted(entry["parts"], key=lambda t: t[0])).strip()
                    if not line_text:
                        continue
                    avg_conf = sum(entry["confs"]) / max(len(entry["confs"]), 1) if entry["confs"] else None
                    avg_height_px = sum(entry["heights"]) / max(len(entry["heights"]), 1)
                    font_size_pt = _pt_from_px(avg_height_px, config["dpi"])
                    x0, y0, x1, y1 = entry["bbox"]
                    results.append(
                        {
                            "text": line_text,
                            "bbox": [x0, y0 + page_idx * 10000, x1, y1 + page_idx * 10000],
                            "font_size": font_size_pt,
                            "bold": False,
                            "conf": avg_conf,
                            "page_num": page_idx + 1,
                        }
                    )

        logging.info("PaddleOCR + 公式识别 完成，提取行数: %d", len(results))
        return results

    def _render_and_ocr(self, pdf_path: str) -> List[Dict[str, Any]]:
        if convert_from_path is None or pytesseract is None or Image is None:
            logging.warning("缺少 pdf2image/pytesseract，跳过渲染 OCR")
            return []
        pytesseract.pytesseract.tesseract_cmd = config["tesseract_cmd"]
        ocr_config = f"--oem {config['tesseract_oem']} --psm {config['tesseract_psm']}"
        logging.info("开始渲染 PDF 并调用 Tesseract OCR")
        results: List[Dict[str, Any]] = []
        with tempfile.TemporaryDirectory() as tmpdir:
            kwargs = {"dpi": config["dpi"], "output_folder": tmpdir, "fmt": "png"}
            if config.get("poppler_path"):
                kwargs["poppler_path"] = config["poppler_path"]
            images = convert_from_path(pdf_path, **kwargs)
            for page_idx, img in enumerate(images):
                page_w, page_h = img.size
                data = pytesseract.image_to_data(
                    img, lang="chi_sim+eng", config=ocr_config, output_type=pytesseract.Output.DICT
                )
                # 1) 组装行
                lines: Dict[Tuple[int, int, int], Dict[str, Any]] = {}
                n = len(data["text"])
                for i in range(n):
                    txt = data["text"][i].strip()
                    if not txt:
                        continue
                    conf = float(data.get("conf", [0])[i]) if data.get("conf") else 0.0
                    if conf < 0:
                        continue
                    if conf < config["tesseract_conf_threshold"]:
                        continue
                    block_num = int(data.get("block_num", [0])[i])
                    par_num = int(data.get("par_num", [0])[i])
                    line_num = int(data.get("line_num", [0])[i])
                    word_num = int(data.get("word_num", [0])[i])
                    x, y, w, h = data["left"][i], data["top"][i], data["width"][i], data["height"][i]
                    if _is_header_footer(y, y + h, page_h):
                        continue
                    key = (block_num, par_num, line_num)
                    entry = lines.get(key)
                    if entry is None:
                        entry = {
                            "words": [],
                            "bbox": [x, y, x + w, y + h],
                            "confs": [],
                        }
                        lines[key] = entry
                    entry["words"].append((word_num, txt))
                    entry["confs"].append(conf)
                    entry["bbox"][0] = min(entry["bbox"][0], x)
                    entry["bbox"][1] = min(entry["bbox"][1], y)
                    entry["bbox"][2] = max(entry["bbox"][2], x + w)
                    entry["bbox"][3] = max(entry["bbox"][3], y + h)

                # 2) 合并行为段落
                paras: Dict[Tuple[int, int], Dict[str, Any]] = {}
                for (block_num, par_num, line_num), entry in lines.items():
                    words = " ".join(w for _, w in sorted(entry["words"], key=lambda t: t[0]))
                    line_conf = sum(entry["confs"]) / max(len(entry["confs"]), 1)
                    x0, y0, x1, y1 = entry["bbox"]
                    key = (block_num, par_num)
                    para = paras.get(key)
                    if para is None:
                        para = {
                            "lines": [],
                            "bbox": [x0, y0, x1, y1],
                            "confs": [],
                            "heights": [],
                        }
                        paras[key] = para
                    para["lines"].append(words)
                    para["confs"].append(line_conf)
                    para["heights"].append(y1 - y0)
                    para["bbox"][0] = min(para["bbox"][0], x0)
                    para["bbox"][1] = min(para["bbox"][1], y0)
                    para["bbox"][2] = max(para["bbox"][2], x1)
                    para["bbox"][3] = max(para["bbox"][3], y1)

                for para in paras.values():
                    text = " ".join(para["lines"]).strip()
                    if not text:
                        continue
                    avg_conf = sum(para["confs"]) / max(len(para["confs"]), 1)
                    avg_height_px = sum(para["heights"]) / max(len(para["heights"]), 1)
                    font_size_pt = _pt_from_px(avg_height_px, config["dpi"])
                    x0, y0, x1, y1 = para["bbox"]
                    results.append(
                        {
                            "text": text,
                            "bbox": [x0, y0 + page_idx * 10000, x1, y1 + page_idx * 10000],
                            "font_size": font_size_pt,
                            "bold": False,
                            "conf": avg_conf,
                            "page_num": page_idx + 1,
                        }
                    )

        logging.info("Tesseract OCR 完成，提取段落数: %d", len(results))
        return results

    def load(self, pdf_path: str) -> DocumentContext:
        logging.info("加载 PDF: %s", pdf_path)
        backend = str(config.get("ocr_backend", "auto")).lower()

        # 1) PaddleOCR + 公式检测 + LaTeX-OCR
        if backend in ("auto", "paddle_formula") and os.path.exists(pdf_path):
            ocr_blocks = self._render_and_ocr_paddle_formula(pdf_path)
            if ocr_blocks:
                return DocumentContext(blocks=ocr_blocks, source="paddle_formula")
            if backend == "paddle_formula":
                logging.warning("PaddleOCR + 公式识别 未生效，继续回退到其他后端")

        # 2) PyMuPDF 文字层
        if backend in ("auto", "pymupdf") and os.path.exists(pdf_path) and fitz is not None:
            try:
                doc = fitz.open(pdf_path)
                blocks: List[Dict[str, Any]] = []
                for page_idx, page in enumerate(doc):
                    page_h = float(page.rect.height)
                    text_dict = page.get_text("dict")
                    for b in text_dict.get("blocks", []):
                        for line in b.get("lines", []):
                            spans = line.get("spans", [])
                            if not spans:
                                continue
                            text = "".join(span.get("text", "") for span in spans).strip()
                            if not text:
                                continue
                            bbox = b.get("bbox", [0, 0, 0, 0])
                            if _is_header_footer(bbox[1], bbox[3], page_h):
                                continue
                            font_size = max(span.get("size", 12) for span in spans)
                            bold = any("Bold" in (span.get("font", "") or "") for span in spans)
                            blocks.append(
                                {
                                    "text": text,
                                    "bbox": bbox,
                                    "font_size": font_size,
                                    "bold": bold,
                                    "page_num": page_idx + 1,
                                    "conf": 100.0,
                                }
                            )
                if blocks:
                    logging.info("使用 PyMuPDF 文本提取，共 %d 行", len(blocks))
                    return DocumentContext(blocks=blocks, source="pymupdf")
            except Exception as exc:  # pragma: no cover
                logging.warning("PyMuPDF 解析失败: %s", exc)

        # 3) 渲染图片 + Tesseract
        if backend in ("auto", "tesseract") and os.path.exists(pdf_path):
            ocr_blocks = self._render_and_ocr(pdf_path)
            if ocr_blocks:
                return DocumentContext(blocks=ocr_blocks, source="tesseract")

        # 3) 退化：按文本读
        if os.path.exists(pdf_path):
            try:
                with open(pdf_path, "r", encoding="utf-8", errors="ignore") as f:
                    txt = f.read()
                    logging.info("按纯文本读取 PDF（可能乱码）")
                    blocks = [
                        {"text": ln.strip(), "bbox": [0, 0, 0, 0], "font_size": 12, "bold": False, "page_num": 1, "conf": 100.0}
                        for ln in txt.splitlines()
                        if ln.strip()
                    ]
                    return DocumentContext(blocks=blocks, source="text")
            except Exception as exc:  # pragma: no cover
                logging.warning("读取失败，改用内置样例: %s", exc)

        # 4) 内置示例
        builtin = [
            {"text": "第一章 计算机视觉导论", "bbox": [0, 0, 0, 0], "font_size": 22, "bold": True, "page_num": 1, "conf": 100.0},
            {"text": "光学字符识别 (OCR) 是将图像中的文字转为可编辑文本的技术。", "bbox": [0, 0, 0, 0], "font_size": 12, "bold": False, "page_num": 1, "conf": 100.0},
            {"text": "1.1 OCR 概述", "bbox": [0, 0, 0, 0], "font_size": 18, "bold": True, "page_num": 1, "conf": 100.0},
            {"text": "在文档数字化场景，版面分析与字符识别同等重要。", "bbox": [0, 0, 0, 0], "font_size": 12, "bold": False, "page_num": 1, "conf": 100.0},
            {"text": "1.2 流水线设计", "bbox": [0, 0, 0, 0], "font_size": 18, "bold": True, "page_num": 1, "conf": 100.0},
            {"text": "典型流程包括采集、预处理、版面分析、识别与后处理。", "bbox": [0, 0, 0, 0], "font_size": 12, "bold": False, "page_num": 1, "conf": 100.0},
        ]
        return DocumentContext(blocks=builtin, source="builtin")


class OCREngine:
    """保持接口，直接返回 loader 的结构化结果。"""

    def run(self, pdf_path: str, raw_input: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return raw_input


class TextCleaner:
    """清洗 OCR 结果：去乱码、归一空白。"""

    allowed_pattern = re.compile(
        r"[\w\s\u4e00-\u9fa5“”‘’《》【】（）()<>\[\]{}，。,.、；;:：!！?？%％/\\+\-_=—…·•￥$#@&|~]+"
    )

    def clean(self, ocr_output: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        logging.info("开始清洗 OCR 结果")
        cleaned: List[Dict[str, Any]] = []
        for block in ocr_output:
            text = block["text"]
            allowed = "".join(self.allowed_pattern.findall(text))
            garbled_ratio = 1 - (len(allowed) / max(len(text), 1))
            if garbled_ratio > config["garbled_char_threshold"]:
                logging.info("过滤疑似乱码段落: %s", text[:40])
                continue
            # 常见 OCR 清洗：合并多空格、修复中英文空格
            normalized = re.sub(r"\s+", " ", allowed).strip()
            normalized = re.sub(r"([\u4e00-\u9fa5])\s+([\u4e00-\u9fa5])", r"\1\2", normalized)
            normalized = re.sub(r"\s+([，。；：、!！?？])", r"\1", normalized)
            if len(normalized) < 3:
                continue
            cleaned.append({**block, "text": normalized})
        return cleaned


class Chunker:
    """依据标题层级与长度控制分块。"""

    title_regex = re.compile(
        r"^(第[一二三四五六七八九十百千万0-9]+[章节篇]|[0-9]+(\.[0-9]+){0,3})"
    )

    def _heading_level(self, text: str) -> int:
        if re.match(r"^第[一二三四五六七八九十百千万0-9]+章", text):
            return 1
        if re.match(r"^第[一二三四五六七八九十百千万0-9]+节", text):
            return 2
        if re.match(r"^第[一二三四五六七八九十百千万0-9]+小节", text):
            return 3
        m = re.match(r"^([0-9]+(\.[0-9]+)*)", text)
        if m:
            return len(m.group(1).split("."))
        return 1

    def _fallback_chunks(self, cleaned: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        parts: List[str] = []
        spans: List[Dict[str, Any]] = []
        cursor = 0
        for block in cleaned:
            text = block.get("text", "").strip()
            if not text:
                continue
            start = cursor
            parts.append(text)
            cursor += len(text)
            end = cursor
            spans.append(
                {
                    "start": start,
                    "end": end,
                    "page": block.get("page_num", 1),
                    "conf": block.get("conf"),
                }
            )
            parts.append(" ")
            cursor += 1

        full_text = "".join(parts)
        if not full_text.strip():
            return []

        size = config["chunk_fallback_size"]
        overlap = config["chunk_fallback_overlap"]
        chunks: List[Dict[str, Any]] = []
        start = 0
        n = len(full_text)
        while start < n:
            end = min(start + size, n)
            raw_chunk = full_text[start:end]
            content = raw_chunk.strip()
            pages = set()
            confs: List[float] = []
            for sp in spans:
                if sp["end"] <= start or sp["start"] >= end:
                    continue
                pages.add(sp["page"])
                if isinstance(sp.get("conf"), (int, float)):
                    confs.append(float(sp["conf"]))
            avg_conf = sum(confs) / max(len(confs), 1) if confs else None
            if content:
                chunks.append(
                    {
                        "title": "Untitled",
                        "content": content,
                        "size": len(content),
                        "meta": {"page_nums": sorted(pages), "heading_level": 0, "avg_conf": avg_conf},
                    }
                )
            if end == n:
                break
            start = max(end - overlap, 0)
        return chunks

    def _merge_small_chunks(self, chunks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        merged: List[Dict[str, Any]] = []
        for ch in chunks:
            if ch.get("size", 0) < config["min_chunk_size"] and merged:
                prev = merged[-1]
                prev["content"] = (prev.get("content", "") + " " + ch.get("content", "")).strip()
                prev["size"] = len(prev.get("content", ""))
                prev_meta = prev.get("meta", {})
                ch_meta = ch.get("meta", {})
                prev_meta["page_nums"] = sorted(set(prev_meta.get("page_nums", []) + ch_meta.get("page_nums", [])))
                if "conf_list" in ch_meta:
                    prev_meta.setdefault("conf_list", []).extend(ch_meta.get("conf_list", []))
                prev["meta"] = prev_meta
            else:
                merged.append(ch)
        return merged

    def _split_large_chunks(self, chunks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        split: List[Dict[str, Any]] = []
        for ch in chunks:
            content = ch.get("content", "")
            if len(content) <= config["max_chunk_size"]:
                split.append(ch)
                continue
            size = config["max_chunk_size"]
            overlap = config["chunk_fallback_overlap"]
            start = 0
            part_idx = 1
            while start < len(content):
                end = min(start + size, len(content))
                part = content[start:end]
                new_ch = {**ch}
                new_ch["content"] = part
                new_ch["size"] = len(part)
                new_meta = dict(ch.get("meta", {}))
                new_meta["part_index"] = part_idx
                new_ch["meta"] = new_meta
                split.append(new_ch)
                if end == len(content):
                    break
                start = max(end - overlap, 0)
                part_idx += 1
        return split

    def chunk(self, cleaned: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        logging.info("执行分块")
        if not cleaned:
            return []
        heading_blocks = [b for b in cleaned if self._is_heading(b)]
        if not heading_blocks:
            return self._fallback_chunks(cleaned)

        chunks: List[Dict[str, Any]] = []
        current: Dict[str, Any] = {}
        for block in cleaned:
            if self._is_heading(block):
                if current:
                    current["size"] = len(current.get("content", ""))
                    chunks.append(current)
                current = {
                    "title": block["text"],
                    "content": "",
                    "meta": {
                        "font_size": block.get("font_size", 12),
                        "bold": block.get("bold", False),
                        "page_nums": [block.get("page_num", 1)],
                        "heading_level": self._heading_level(block["text"]),
                        "conf_list": [],
                    },
                }
                self._append_conf(current["meta"], block.get("conf"))
            else:
                if not current:
                    current = {
                        "title": "Untitled",
                        "content": "",
                        "meta": {"page_nums": [block.get("page_num", 1)], "heading_level": 0, "conf_list": []},
                    }
                    self._append_conf(current["meta"], block.get("conf"))
                current["content"] += block["text"] + " "
                current_meta = current.get("meta", {})
                current_meta["page_nums"] = sorted(set(current_meta.get("page_nums", []) + [block.get("page_num", 1)]))
                self._append_conf(current_meta, block.get("conf"))
                current["meta"] = current_meta

        if current:
            current["size"] = len(current.get("content", ""))
            chunks.append(current)

        chunks = self._merge_small_chunks(chunks)
        chunks = self._split_large_chunks(chunks)
        self._finalize_meta(chunks)
        return chunks

    def _is_heading(self, block: Dict[str, Any]) -> bool:
        text = block.get("text", "")
        font_size = float(block.get("font_size", 12))
        bold = bool(block.get("bold", False))
        if font_size >= config["heading_font_threshold"] and bold:
            return True
        if self.title_regex.match(text):
            return True
        return False

    @staticmethod
    def _append_conf(meta: Dict[str, Any], conf: Any) -> None:
        if isinstance(conf, (int, float)):
            meta.setdefault("conf_list", []).append(float(conf))

    @staticmethod
    def _finalize_meta(chunks: List[Dict[str, Any]]) -> None:
        for ch in chunks:
            meta = ch.get("meta", {})
            if "conf_list" in meta:
                confs = meta.get("conf_list", [])
                meta["avg_conf"] = sum(confs) / max(len(confs), 1) if confs else None
                meta.pop("conf_list", None)
            ch["meta"] = meta


class Saver:
    """保存处理结果为 JSONL。"""

    def save_jsonl(self, chunks: List[Dict[str, Any]], path: str) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        logging.info("写入处理结果: %s", path)
        with open(path, "w", encoding="utf-8") as f:
            for ch in chunks:
                f.write(json.dumps(ch, ensure_ascii=False) + "\n")


@dataclass
class EvaluationResult:
    source: str
    cer: float | None
    effective_ratio: float
    title_recall: float | None
    heading_count: int
    avg_conf: float | None
    total_chunks: int
    avg_chunk_len: float
    invalid_chunks: int
    histogram: List[Tuple[str, int]]


class Evaluator:
    """自动化评估 OCR 流水线质量。"""

    def __init__(self) -> None:
        self.ground_truth = {
            "titles": ["第一章 计算机视觉导论", "1.1 OCR 概述", "1.2 流水线设计"],
            "body": (
                "第一章 计算机视觉导论 "
                "光学字符识别 (OCR) 是将图像中的文字转为可编辑文本的技术。 "
                "1.1 OCR 概述 在文档数字化场景，版面分析与字符识别同等重要。 "
                "1.2 流水线设计 典型流程包括采集、预处理、版面分析、识别与后处理。"
            ),
        }

    @staticmethod
    def _levenshtein(a: str, b: str) -> int:
        if len(a) < len(b):
            a, b = b, a
        previous = list(range(len(b) + 1))
        for i, ca in enumerate(a, 1):
            current = [i]
            for j, cb in enumerate(b, 1):
                insertions = previous[j] + 1
                deletions = current[j - 1] + 1
                substitutions = previous[j - 1] + (ca != cb)
                current.append(min(insertions, deletions, substitutions))
            previous = current
        return previous[-1]

    def _cer(self, pred: str, truth: str) -> float:
        if not truth:
            return 0.0
        dist = self._levenshtein(pred, truth)
        cer = dist / len(truth) * 100
        return max(0.0, min(cer, 100.0))

    def _effective_ratio(self, cleaned: str, raw: str) -> float:
        return len(cleaned) / max(len(raw), 1) * 100

    def _title_recall(self, recognized: List[str]) -> float:
        gt = set(t.lower() for t in self.ground_truth["titles"])
        rec = set(t.lower() for t in recognized)
        if not gt:
            return 0.0
        return len(gt & rec) / len(gt) * 100

    def _chunk_histogram(self, sizes: List[int]) -> Tuple[List[Tuple[str, int]], int]:
        bins: Dict[str, int] = {}
        invalid = 0
        for size in sizes:
            if size < config["min_chunk_size"] or size > config["max_chunk_size"]:
                invalid += 1
            bucket_start = (size // config["hist_bin"]) * config["hist_bin"]
            bucket_end = bucket_start + config["hist_bin"]
            key = f"{bucket_start}-{bucket_end}"
            bins[key] = bins.get(key, 0) + 1
        histogram = sorted(bins.items(), key=lambda kv: int(kv[0].split("-")[0]))
        return histogram, invalid

    def _avg_conf(self, ocr_output: List[Dict[str, Any]]) -> float | None:
        confs = [b.get("conf") for b in ocr_output if isinstance(b.get("conf"), (int, float))]
        if not confs:
            return None
        return sum(confs) / max(len(confs), 1)

    def evaluate(self, ctx: DocumentContext, cleaned: List[Dict[str, Any]], chunks: List[Dict[str, Any]]) -> EvaluationResult:
        raw_text = " ".join(seg.get("text", "") for seg in ctx.blocks)
        cleaned_text = " ".join(seg.get("text", "") for seg in cleaned)
        effective_ratio = self._effective_ratio(cleaned_text, raw_text)
        sizes = [c.get("size", 0) for c in chunks]
        histogram, invalid = self._chunk_histogram(sizes)
        valid_sizes = [s for s in sizes if config["min_chunk_size"] <= s <= config["max_chunk_size"]]
        avg_len = sum(valid_sizes) / max(len(valid_sizes), 1)
        heading_count = len([c for c in chunks if c.get("title") and c.get("title") != "Untitled"])
        avg_conf = self._avg_conf(ctx.blocks)

        cer = None
        title_recall = None
        if ctx.source == "builtin":
            cer = self._cer(cleaned_text, self.ground_truth["body"])
            title_recall = self._title_recall([c.get("title", "") for c in chunks])

        return EvaluationResult(
            source=ctx.source,
            cer=cer,
            effective_ratio=effective_ratio,
            title_recall=title_recall,
            heading_count=heading_count,
            avg_conf=avg_conf,
            total_chunks=len(chunks),
            avg_chunk_len=avg_len,
            invalid_chunks=invalid,
            histogram=histogram,
        )

    def print_report(self, result: EvaluationResult) -> None:
        print("==========================================")
        print("       OCR Pipeline 测试报告")
        print("==========================================")
        if result.source == "builtin":
            print("1. 文本质量:")
            print(f"   - 字符错误率 (CER): {result.cer:.1f}%")
            print(f"   - 有效文本占比: {result.effective_ratio:.1f}%")
            print("2. 结构识别:")
            print(f"   - 标题召回率: {result.title_recall:.1f}%")
        else:
            print("1. 文本质量:")
            print(f"   - 文本保留率: {result.effective_ratio:.1f}%")
            if result.avg_conf is None:
                print("   - OCR 平均置信度: N/A")
            else:
                print(f"   - OCR 平均置信度: {result.avg_conf:.1f}")
            print("2. 结构识别:")
            print(f"   - 标题识别数量: {result.heading_count}")
        print("3. 分块质量:")
        print(f"   - 总块数: {result.total_chunks}")
        print(f"   - 平均块长: {result.avg_chunk_len:.0f} 字")
        print(f"   - 不合格块数: {result.invalid_chunks}")
        print("   - 大小分布(字符区间:计数):")
        for rng, cnt in result.histogram:
            print(f"     * {rng}: {cnt}")
        print("==========================================")


def run_full_test(pdf_path: str) -> None:
    setup_logging()
    loader = DocumentLoader()
    ocr = OCREngine()
    cleaner = TextCleaner()
    chunker = Chunker()
    saver = Saver()
    evaluator = Evaluator()

    ctx = loader.load(pdf_path)
    ocr_result = ocr.run(pdf_path, ctx.blocks)
    cleaned = cleaner.clean(ocr_result)
    chunks = chunker.chunk(cleaned)

    output_path = os.path.join(config["output_dir"], "processed_output.jsonl")
    saver.save_jsonl(chunks, output_path)

    result = evaluator.evaluate(ctx, cleaned, chunks)
    evaluator.print_report(result)
    logging.info("处理完成，结果保存至: %s", output_path)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Simulated OCR pipeline test harness")
    parser.add_argument("--pdf_path", required=True, help="输入 PDF 路径")
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    run_full_test(args.pdf_path)
