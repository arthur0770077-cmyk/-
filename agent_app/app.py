# -*- coding: utf-8 -*-
"""Course-design prototype for lab report interpretation and follow-up.

The app is intentionally rule-backed and auditable. It demonstrates an
agent-style pipeline without claiming clinical diagnosis ability.
"""
from __future__ import annotations

import base64
import io
import importlib.util
import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from datetime import datetime, timedelta
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse


ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
DATA = ROOT / "data"
REVIEWS_PATH = DATA / "reviews.json"
FOLLOWUPS_PATH = DATA / "followups.json"
AUDIT_PATH = DATA / "audit_log.json"
HISTORY_PATH = DATA / "history.json"

UNIT_PATTERN = r"(?:10\^9/L|10\*9/L|g/L|U/L|umol/L|mmol/L|%|mg/L|ng/mL|mIU/L)"
VALUE_WITH_UNIT_RE = re.compile(rf"(?:^|[\s:：])([-+]?\d+(?:\.\d+)?)(?=\s*{UNIT_PATTERN}|\s*$)", re.I)


def load_json(name: str) -> Any:
    with (DATA / name).open("r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


KNOWLEDGE = load_json("knowledge_base.json")
SAMPLES = load_json("sample_reports.json")
DATASETS = load_json("datasets_catalog.json")


def now_iso() -> str:
    return datetime.now().replace(microsecond=0).isoformat()


def read_state(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8-sig") or "[]")


def append_audit(actor: str, action: str, target: str, detail: str = "") -> None:
    events = read_state(AUDIT_PATH)
    events.insert(
        0,
        {
            "event_id": short_id("AUD"),
            "time": now_iso(),
            "actor": actor,
            "action": action,
            "target": target,
            "detail": detail,
        },
    )
    save_json(AUDIT_PATH, events[:100])


def add_history(result: dict[str, Any]) -> None:
    history = read_state(HISTORY_PATH)
    history.insert(
        0,
        {
            "task_id": result["task_id"],
            "created_at": result["created_at"],
            "patient": result["patient"],
            "risk": result["risk"],
            "explanations": result["explanations"],
            "followup": result["followup"],
            "review_task": result["review_task"],
        },
    )
    save_json(HISTORY_PATH, history[:200])


def enriched_followups() -> list[dict[str, Any]]:
    today = datetime.now().date()
    items = read_state(FOLLOWUPS_PATH)
    for item in items:
        status = item.get("status", "")
        terminal = any(word in status for word in ["已反馈", "已完成"])
        try:
            due = datetime.strptime(item.get("due_date", ""), "%Y-%m-%d").date()
            item["overdue"] = due < today and not terminal
            if item["overdue"]:
                item["status"] = "逾期未反馈"
        except Exception:
            item["overdue"] = False
    return items


def compact_text(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def decode_data_url(image_data: str) -> bytes:
    if not image_data:
        return b""
    payload = image_data.split(",", 1)[1] if "," in image_data else image_data
    return base64.b64decode(payload)


def short_id(prefix: str) -> str:
    return prefix + "-" + uuid.uuid4().hex[:8].upper()


class OcrService:
    """Real local OCR adapter with transparent fallback for demos."""

    def __init__(self) -> None:
        self._rapid_engine: Any | None = None

    def status(self) -> dict[str, Any]:
        engines = []
        if importlib.util.find_spec("rapidocr_onnxruntime"):
            engines.append("rapidocr_onnxruntime")
        if importlib.util.find_spec("pypdf"):
            engines.append("pypdf_text_layer")
        if importlib.util.find_spec("fitz"):
            engines.append("pymupdf_pdf_render")
        if importlib.util.find_spec("pytesseract"):
            engines.append("pytesseract")
        if shutil.which("tesseract"):
            engines.append("tesseract_cli")
        return {
            "available": engines,
            "preferred": engines[0] if engines else "sample_ocr_fallback",
            "fallback": "sample_ocr_fallback",
        }

    def recognize(self, image_data: str, image_name: str, sample: dict[str, Any], patient: dict[str, Any]) -> dict[str, Any]:
        image_bytes = b""
        errors: list[str] = []
        try:
            image_bytes = decode_data_url(image_data)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"图片解码失败：{exc}")

        text = ""
        engine = "sample_ocr_fallback"
        confidence = None

        if image_bytes:
            is_pdf = image_name.lower().endswith(".pdf") or image_data.startswith("data:application/pdf")
            if is_pdf:
                pdf_result = self._recognize_pdf(image_bytes, errors)
                if pdf_result["text"]:
                    text = pdf_result["text"]
                    engine = pdf_result["engine"]
                    confidence = pdf_result["confidence"]
            if not compact_text(text) and not is_pdf:
                rapid = self._recognize_with_rapidocr(image_bytes, errors)
                if rapid["text"]:
                    text = rapid["text"]
                    engine = "rapidocr_onnxruntime"
                    confidence = rapid["confidence"]
            if not compact_text(text) and not is_pdf:
                tess = self._recognize_with_tesseract(image_bytes, errors)
                if tess["text"]:
                    text = tess["text"]
                    engine = tess["engine"]
                    confidence = tess["confidence"]

        if not compact_text(text):
            text = sample["report_text"]
            patient = sample["patient"]
            message = "未检测到可用图片OCR结果，已使用课程样例OCR回填。"
        elif engine == "pypdf_text_layer":
            message = "已从 PDF 真实文本层提取报告内容，并转换为结构化指标。"
        elif engine.startswith("pymupdf_pdf_render"):
            message = "已将扫描 PDF 页面渲染成图片，并调用本地 OCR 转换为结构化指标。"
        else:
            message = "已使用本地OCR引擎识别图片，并尝试转换为结构化指标。"

        rows = rows_from_report_text(text)
        return {
            "text": text,
            "rows": rows,
            "patient": patient or sample["patient"],
            "engine": engine,
            "engine_status": self.status(),
            "confidence": confidence,
            "image_name": image_name,
            "image_bytes": len(image_bytes),
            "message": message,
            "errors": errors[-3:],
        }

    def _recognize_with_rapidocr(self, image_bytes: bytes, errors: list[str]) -> dict[str, Any]:
        if not importlib.util.find_spec("rapidocr_onnxruntime"):
            return {"text": "", "confidence": None}
        try:
            from rapidocr_onnxruntime import RapidOCR

            if self._rapid_engine is None:
                self._rapid_engine = RapidOCR()
            best = {"text": "", "confidence": None, "score": -1.0}
            for variant_name, variant_bytes in self._image_variants(image_bytes, errors):
                with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
                    tmp.write(variant_bytes)
                    image_path = Path(tmp.name)
                try:
                    result, _ = self._rapid_engine(str(image_path))
                finally:
                    image_path.unlink(missing_ok=True)
                if not result:
                    continue
                lines = [str(row[1]).strip() for row in result if len(row) > 1 and str(row[1]).strip()]
                confidences = [float(row[2]) for row in result if len(row) > 2 and isinstance(row[2], (int, float))]
                text = normalize_ocr_text("\n".join(lines))
                confidence = round(sum(confidences) / len(confidences), 3) if confidences else None
                score = len(rows_from_report_text(text)) * 10 + (confidence or 0) + min(len(text), 1000) / 1000
                if score > best["score"]:
                    best = {"text": text, "confidence": confidence, "score": score, "variant": variant_name}
            return {"text": best["text"], "confidence": best["confidence"]}
        except Exception as exc:  # noqa: BLE001
            errors.append(f"RapidOCR失败：{exc}")
            return {"text": "", "confidence": None}

    @staticmethod
    def _image_variants(image_bytes: bytes, errors: list[str]) -> list[tuple[str, bytes]]:
        variants = [("original", image_bytes)]
        try:
            from PIL import Image, ImageEnhance, ImageFilter, ImageOps

            with Image.open(io.BytesIO(image_bytes)) as img:
                rgb = img.convert("RGB")
                scale = max(1.0, min(3.0, 1600 / max(rgb.width, 1)))
                if scale > 1.05:
                    rgb = rgb.resize((int(rgb.width * scale), int(rgb.height * scale)))
                gray = ImageOps.grayscale(rgb)
                enhanced = ImageEnhance.Contrast(gray).enhance(1.8).filter(ImageFilter.SHARPEN)
                buf = io.BytesIO()
                enhanced.save(buf, format="PNG")
                variants.append(("enhanced", buf.getvalue()))

                if importlib.util.find_spec("cv2") and importlib.util.find_spec("numpy"):
                    import cv2
                    import numpy as np

                    arr = np.array(enhanced)
                    binary = cv2.adaptiveThreshold(arr, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 35, 11)
                    ok, encoded = cv2.imencode(".png", binary)
                    if ok:
                        variants.append(("adaptive_threshold", encoded.tobytes()))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"图片预处理失败：{exc}")
        return variants

    def _recognize_pdf(self, pdf_bytes: bytes, errors: list[str]) -> dict[str, Any]:
        text = self._extract_pdf_text_layer(pdf_bytes, errors)
        if compact_text(text):
            return {"text": normalize_ocr_text(text), "confidence": 1.0, "engine": "pypdf_text_layer"}

        if not importlib.util.find_spec("fitz"):
            errors.append("扫描版PDF需要PyMuPDF渲染后再OCR，当前环境未安装PyMuPDF。")
            return {"text": "", "confidence": None, "engine": "sample_ocr_fallback"}

        try:
            import fitz

            doc = fitz.open(stream=pdf_bytes, filetype="pdf")
            page_texts = []
            confidences = []
            for page in doc[: min(len(doc), 5)]:
                pix = page.get_pixmap(matrix=fitz.Matrix(2.0, 2.0), alpha=False)
                png_bytes = pix.tobytes("png")
                result = self._recognize_with_rapidocr(png_bytes, errors)
                if result["text"]:
                    page_texts.append(result["text"])
                    if result["confidence"] is not None:
                        confidences.append(result["confidence"])
            doc.close()
            return {
                "text": normalize_ocr_text("\n".join(page_texts)),
                "confidence": round(sum(confidences) / len(confidences), 3) if confidences else None,
                "engine": "pymupdf_pdf_render+rapidocr_onnxruntime",
            }
        except Exception as exc:  # noqa: BLE001
            errors.append(f"PDF渲染OCR失败：{exc}")
            return {"text": "", "confidence": None, "engine": "sample_ocr_fallback"}

    @staticmethod
    def _extract_pdf_text_layer(pdf_bytes: bytes, errors: list[str]) -> str:
        if not importlib.util.find_spec("pypdf"):
            return ""
        try:
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(pdf_bytes))
            pages = []
            for page in reader.pages[:10]:
                pages.append(page.extract_text() or "")
            return "\n".join(pages)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"PDF文本层提取失败：{exc}")
            return ""

    def _recognize_with_tesseract(self, image_bytes: bytes, errors: list[str]) -> dict[str, Any]:
        try:
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
                tmp.write(image_bytes)
                image_path = Path(tmp.name)
            try:
                if importlib.util.find_spec("pytesseract"):
                    from PIL import Image, ImageEnhance, ImageOps
                    import pytesseract

                    with Image.open(image_path) as img:
                        processed = ImageOps.grayscale(img)
                        processed = ImageEnhance.Contrast(processed).enhance(1.6)
                        text = pytesseract.image_to_string(processed, lang="chi_sim+eng")
                    return {"text": normalize_ocr_text(text), "confidence": None, "engine": "pytesseract"}

                exe = shutil.which("tesseract")
                if exe:
                    proc = subprocess.run(
                        [exe, str(image_path), "stdout", "-l", "chi_sim+eng", "--psm", "6"],
                        capture_output=True,
                        text=True,
                        timeout=20,
                        check=False,
                    )
                    if proc.returncode == 0:
                        return {"text": normalize_ocr_text(proc.stdout), "confidence": None, "engine": "tesseract_cli"}
                    errors.append(f"Tesseract失败：{proc.stderr.strip()[:120]}")
            finally:
                image_path.unlink(missing_ok=True)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"Tesseract调用失败：{exc}")
        return {"text": "", "confidence": None, "engine": "sample_ocr_fallback"}


def normalize_ocr_text(text: str) -> str:
    text = (text or "").replace("｜", "|").replace("：", " ")
    text = re.sub(r"(?i)hba\s*1\s*c", "HbA1c", text)
    text = re.sub(r"([A-Za-z]{2,8})([-+]?\d+(?:\.\d+)?)(?=\s|$)", r"\1 \2", text)
    text = re.sub(r"\s*\|\s*", " ", text)
    return "\n".join(compact_text(line) for line in text.splitlines() if compact_text(line))


class ReportParserAgent:
    def __init__(self, knowledge: list[dict[str, Any]]):
        self.knowledge = knowledge

    def parse(self, report_text: str, patient: dict[str, Any]) -> dict[str, Any]:
        lines = [compact_text(line) for line in report_text.splitlines() if compact_text(line)]
        matches: list[dict[str, Any]] = []
        for item in self.knowledge:
            found_line = self._find_line(lines, item)
            if not found_line:
                continue
            value = self._extract_value(found_line, item)
            if value is None:
                continue
            matches.append(
                {
                    "code": item["code"],
                    "name": item["name"],
                    "value": value,
                    "unit": item["unit"],
                    "line": found_line,
                    "confidence": 0.92 if any(alias.upper() in found_line.upper() for alias in item["aliases"]) else 0.78,
                }
            )
        return {
            "patient": patient,
            "raw_text": report_text,
            "items": matches,
            "unparsed_lines": [line for line in lines if not any(m["line"] == line for m in matches)],
        }

    @staticmethod
    def _find_line(lines: list[str], item: dict[str, Any]) -> str | None:
        aliases = [item["name"], item["code"], *item.get("aliases", [])]
        for line in lines:
            if any(ReportParserAgent._alias_span(line, alias) for alias in aliases):
                return line
        return None

    @staticmethod
    def _extract_value(line: str, item: dict[str, Any]) -> float | None:
        aliases = sorted([item["name"], item["code"], *item.get("aliases", [])], key=len, reverse=True)
        for alias in aliases:
            span = ReportParserAgent._alias_span(line, alias)
            if span:
                tail = line[span[1]:]
                match = VALUE_WITH_UNIT_RE.search(tail) or re.search(r"[-+]?\d+(?:\.\d+)?", tail)
                if match:
                    return float(match.group(1) if match.lastindex else match.group(0))
        match = VALUE_WITH_UNIT_RE.search(line) or re.search(r"[-+]?\d+(?:\.\d+)?", line)
        if not match:
            return None
        return float(match.group(1) if match.lastindex else match.group(0))

    @staticmethod
    def _alias_span(line: str, alias: str) -> tuple[int, int] | None:
        if re.fullmatch(r"[A-Za-z0-9]+", alias):
            match = re.search(rf"(?<![A-Za-z0-9]){re.escape(alias)}(?![A-Za-z0-9])", line, re.I)
            return match.span() if match else None
        idx = line.upper().find(alias.upper())
        return (idx, idx + len(alias)) if idx >= 0 else None


class RiskStratificationAgent:
    def __init__(self, knowledge: list[dict[str, Any]]):
        self.by_code = {item["code"]: item for item in knowledge}

    def stratify(self, parsed: dict[str, Any]) -> dict[str, Any]:
        symptoms = compact_text(parsed.get("patient", {}).get("symptoms", ""))
        red_symptom_terms = ["胸痛", "呼吸困难", "意识", "昏迷", "呕血", "黑便", "剧烈腹痛"]
        red_symptom_hits = [term for term in red_symptom_terms if self._has_unnegated_term(symptoms, term)]
        interpreted = []
        score = 0
        red_flags = []

        for obs in parsed["items"]:
            item = self.by_code[obs["code"]]
            value = obs["value"]
            status = "normal"
            severity = 0
            if value < item["reference_min"]:
                status = "low"
                severity = self._severity(item["reference_min"] - value, item)
            elif value > item["reference_max"]:
                status = "high"
                severity = self._severity(value - item["reference_max"], item)
            if item.get("red_flag_low") is not None and value <= item["red_flag_low"]:
                red_flags.append(f"{item['name']}低于红旗阈值")
                severity = max(severity, 3)
            if item.get("red_flag_high") is not None and value >= item["red_flag_high"]:
                red_flags.append(f"{item['name']}高于红旗阈值")
                severity = max(severity, 3)
            score += severity
            interpreted.append({**obs, "status": status, "severity": severity, "knowledge": item})

        if red_symptom_hits:
            red_flags.append("出现红旗症状：" + "、".join(red_symptom_hits))
            score += 4

        if red_flags:
            level = "red"
        elif score >= 5:
            level = "high"
        elif score >= 2:
            level = "medium"
        else:
            level = "low"
        requires_review = level in {"high", "red"} or any(item["confidence"] < 0.85 for item in parsed["items"])
        return {
            "risk_level": level,
            "risk_score": score,
            "red_flags": red_flags,
            "requires_review": requires_review,
            "items": interpreted,
        }

    @staticmethod
    def _severity(delta: float, item: dict[str, Any]) -> int:
        span = max(item["reference_max"] - item["reference_min"], 1)
        ratio = delta / span
        if ratio > 1.2:
            return 3
        if ratio > 0.35:
            return 2
        return 1

    @staticmethod
    def _has_unnegated_term(text: str, term: str) -> bool:
        idx = text.find(term)
        while idx >= 0:
            prefix = text[max(0, idx - 6):idx]
            if not any(neg in prefix for neg in ["无", "未见", "否认", "没有", "无明显"]):
                return True
            idx = text.find(term, idx + len(term))
        return False


class ExplanationAgent:
    def explain(self, risk: dict[str, Any]) -> list[dict[str, Any]]:
        explanations = []
        for obs in risk["items"]:
            item = obs["knowledge"]
            if obs["status"] == "normal":
                message = f"{item['name']}在参考范围内，本次样例未提示该指标异常。"
            elif obs["status"] == "high":
                message = item["high_explanation"]
            else:
                message = item["low_explanation"]
            explanations.append(
                {
                    "code": obs["code"],
                    "name": obs["name"],
                    "value": obs["value"],
                    "unit": obs["unit"],
                    "reference": f"{item['reference_min']} - {item['reference_max']} {item['unit']}",
                    "status": obs["status"],
                    "severity": obs["severity"],
                    "message": message,
                    "source": item["source"],
                }
            )
        return explanations


class FollowUpAgent:
    def plan(self, risk: dict[str, Any], patient: dict[str, Any]) -> dict[str, Any]:
        level = risk["risk_level"]
        if level == "red":
            days, priority, title = 0, "紧急", "建议立即联系医生或线下就诊"
        elif level == "high":
            days, priority, title = 7, "高", "一周内完成医生复核或复查"
        elif level == "medium":
            days, priority, title = 30, "中", "一个月内复查并提交反馈"
        else:
            days, priority, title = 90, "低", "按常规体检周期复查"
        due = datetime.now() + timedelta(days=days)
        return {
            "follow_id": short_id("FU"),
            "title": title,
            "priority": priority,
            "due_date": due.strftime("%Y-%m-%d"),
            "questions": [
                "是否已线下就诊或咨询医生？",
                "是否出现新的不适症状？",
                "是否完成复查或准备复查？",
            ],
            "owner": patient.get("name") or "模拟患者",
            "status": "待提醒" if days > 0 else "需立即处理",
        }


class LabReportAgent:
    def __init__(self) -> None:
        self.parser = ReportParserAgent(KNOWLEDGE)
        self.risk_agent = RiskStratificationAgent(KNOWLEDGE)
        self.explainer = ExplanationAgent()
        self.followup_agent = FollowUpAgent()

    def analyze(self, report_text: str, patient: dict[str, Any]) -> dict[str, Any]:
        parsed = self.parser.parse(report_text, patient)
        risk = self.risk_agent.stratify(parsed)
        explanations = self.explainer.explain(risk)
        followup = self.followup_agent.plan(risk, patient)
        task_id = short_id("CASE")
        created_at = now_iso()
        review_task = None

        result = {
            "task_id": task_id,
            "created_at": created_at,
            "patient": patient,
            "parsed": parsed,
            "risk": {k: v for k, v in risk.items() if k != "items"},
            "explanations": explanations,
            "followup": followup,
            "review_task": None,
            "safety_notice": "本系统仅用于课程设计中的报告解释与复诊随访辅助，不构成诊断、处方或治疗建议。",
        }

        if risk["requires_review"]:
            review_task = self._build_review_task(task_id, created_at, patient, parsed, explanations, risk, followup)
            reviews = read_state(REVIEWS_PATH)
            reviews.insert(0, review_task)
            save_json(REVIEWS_PATH, reviews[:50])
            result["review_task"] = {
                "review_id": review_task["review_id"],
                "case_no": review_task["case_no"],
                "status": review_task["status"],
                "reason": review_task["review_reason"],
            }

        followups = read_state(FOLLOWUPS_PATH)
        followups.insert(0, {**followup, "task_id": task_id, "created_at": created_at, "review_id": review_task["review_id"] if review_task else None})
        save_json(FOLLOWUPS_PATH, followups[:50])
        return result

    def _build_review_task(
        self,
        task_id: str,
        created_at: str,
        patient: dict[str, Any],
        parsed: dict[str, Any],
        explanations: list[dict[str, Any]],
        risk: dict[str, Any],
        followup: dict[str, Any],
    ) -> dict[str, Any]:
        abnormal = [e for e in explanations if e["status"] != "normal"]
        review_reason = "红旗风险需立即复核" if risk["risk_level"] == "red" else "高风险或低置信度结果需医生复核"
        return {
            "review_id": short_id("REV"),
            "task_id": task_id,
            "case_no": "病历复核-" + datetime.now().strftime("%Y%m%d") + "-" + uuid.uuid4().hex[:4].upper(),
            "patient": {
                "name": patient.get("name", "模拟患者"),
                "age": patient.get("age", ""),
                "sex": patient.get("sex", ""),
                "symptoms": patient.get("symptoms", ""),
            },
            "risk_level": risk["risk_level"],
            "risk_score": risk["risk_score"],
            "red_flags": risk["red_flags"],
            "status": "待医生复核",
            "created_at": created_at,
            "review_reason": review_reason,
            "summary": self._doctor_summary(explanations, risk),
            "patient_context": {
                "symptoms": patient.get("symptoms", ""),
                "raw_text": parsed.get("raw_text", ""),
                "unparsed_lines": parsed.get("unparsed_lines", []),
            },
            "all_items": [
                {
                    "code": e["code"],
                    "name": e["name"],
                    "value": e["value"],
                    "unit": e["unit"],
                    "reference": e["reference"],
                    "status": e["status"],
                    "severity": e["severity"],
                    "message": e["message"],
                    "source": e["source"],
                }
                for e in explanations
            ],
            "abnormal_items": [
                {
                    "code": e["code"],
                    "name": e["name"],
                    "value": e["value"],
                    "unit": e["unit"],
                    "status": e["status"],
                    "severity": e["severity"],
                    "message": e["message"],
                }
                for e in abnormal
            ],
            "proposed_followup": followup,
            "doctor_review": {
                "risk_level": risk["risk_level"],
                "decision": "需要复核",
                "due_date": followup["due_date"],
                "tests": self._default_tests(abnormal),
                "opinion": "",
                "patient_message": "",
            },
        }

    @staticmethod
    def _doctor_summary(explanations: list[dict[str, Any]], risk: dict[str, Any]) -> str:
        abnormal = [e for e in explanations if e["status"] != "normal"]
        parts = [f"{e['name']} {e['value']}{e['unit']}({e['status']})" for e in abnormal[:5]]
        if risk["red_flags"]:
            parts.extend(risk["red_flags"])
        return "；".join(parts) or "未见明显异常指标。"

    @staticmethod
    def _default_tests(abnormal: list[dict[str, Any]]) -> str:
        codes = {item["code"] for item in abnormal}
        tests = []
        if {"ALT", "AST", "TBIL"} & codes:
            tests.append("肝功能复查")
        if {"FPG", "HBA1C"} & codes:
            tests.append("空腹血糖/HbA1c复查")
        if {"HGB", "PLT", "WBC", "NEUT"} & codes:
            tests.append("血常规复查")
        if "CREA" in codes:
            tests.append("肾功能复查")
        return "、".join(tests) or "按体检科建议复查"


AGENT = LabReportAgent()
OCR = OcrService()


def rows_from_report_text(text: str) -> list[dict[str, Any]]:
    parsed = AGENT.parser.parse(text, {})
    rows = []
    by_code = {item["code"]: item for item in KNOWLEDGE}
    for obs in parsed["items"]:
        item = by_code[obs["code"]]
        rows.append(
            {
                "name": f"{obs['code']} {obs['name']}",
                "value": obs["value"],
                "unit": item["unit"],
                "abnormal": "unknown",
            }
        )
    return rows


def update_followup_from_review(review: dict[str, Any], body: dict[str, Any]) -> None:
    followups = read_state(FOLLOWUPS_PATH)
    changed = False
    for item in followups:
        if item.get("task_id") == review.get("task_id"):
            item["title"] = body.get("followupTitle") or item.get("title")
            item["due_date"] = body.get("dueDate") or item.get("due_date")
            item["status"] = "医生已调整随访计划"
            message = body.get("patientMessage")
            tests = body.get("tests")
            if message or tests:
                item["questions"] = [
                    q
                    for q in [
                        f"请确认是否已按医生建议完成：{tests}" if tests else "",
                        message or "",
                        "是否出现新的不适症状？",
                    ]
                    if q
                ]
            item["doctor_reviewed"] = True
            changed = True
    if changed:
        save_json(FOLLOWUPS_PATH, followups)


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, directory=str(STATIC), **kwargs)

    def do_GET(self) -> None:  # noqa: N802
        parsed_url = urlparse(self.path)
        path = parsed_url.path
        query = parse_qs(parsed_url.query)
        if path == "/api/health":
            return self.json_response({"ok": True, "time": now_iso()})
        if path == "/api/ocr/status":
            return self.json_response(OCR.status())
        if path == "/api/sample-reports":
            return self.json_response(SAMPLES)
        if path == "/api/datasets":
            return self.json_response(DATASETS)
        if path == "/api/reviews":
            return self.json_response(read_state(REVIEWS_PATH))
        if path == "/api/reviews/detail":
            review_id = (query.get("reviewId") or query.get("taskId") or [""])[0]
            for item in read_state(REVIEWS_PATH):
                if review_id in {item.get("review_id"), item.get("task_id")}:
                    return self.json_response(item)
            return self.json_response({"error": "未找到审核任务"}, status=404)
        if path == "/api/followups":
            return self.json_response(enriched_followups())
        if path == "/api/audit":
            return self.json_response(read_state(AUDIT_PATH))
        if path == "/api/history":
            patient_name = (query.get("patient") or [""])[0]
            history = read_state(HISTORY_PATH)
            if patient_name:
                history = [item for item in history if item.get("patient", {}).get("name") == patient_name]
            return self.json_response(history[:50])
        if path == "/":
            self.path = "/index.html"
        return super().do_GET()

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        body = self.read_body()
        if path == "/api/analyze":
            report_text = body.get("reportText", "")
            if body.get("sampleId"):
                sample = next((s for s in SAMPLES if s["id"] == body["sampleId"]), None)
                if sample:
                    report_text = sample["report_text"]
            patient = body.get("patient") or {}
            if not compact_text(report_text):
                return self.json_response({"error": "报告文本不能为空"}, status=400)
            result = AGENT.analyze(report_text, patient)
            add_history(result)
            append_audit(patient.get("name") or "患者端", "生成报告解读", result["task_id"], result["risk"]["risk_level"])
            return self.json_response(result)
        if path == "/api/ocr":
            sample = next((s for s in SAMPLES if s["id"] == body.get("sampleId")), SAMPLES[0])
            patient = body.get("patient") or {}
            result = OCR.recognize(
                body.get("imageData", ""),
                body.get("imageName") or "uploaded-report-image",
                sample,
                patient,
            )
            append_audit(patient.get("name") or "患者端", "OCR识别", result["image_name"], result["engine"])
            return self.json_response(result)
        if path == "/api/parse-text":
            text = body.get("text", "")
            return self.json_response({"text": text, "rows": rows_from_report_text(text)})
        if path == "/api/reset":
            save_json(REVIEWS_PATH, [])
            save_json(FOLLOWUPS_PATH, [])
            save_json(AUDIT_PATH, [])
            save_json(HISTORY_PATH, [])
            return self.json_response({"ok": True, "time": now_iso()})
        if path == "/api/followups/feedback":
            followups = read_state(FOLLOWUPS_PATH)
            key = body.get("followId") or body.get("taskId")
            for item in followups:
                if key in {item.get("follow_id"), item.get("task_id")}:
                    item["status"] = "已反馈"
                    item["feedback"] = {
                        "completed": bool(body.get("completed")),
                        "new_symptoms": body.get("newSymptoms", ""),
                        "note": body.get("note", ""),
                        "answers": body.get("answers", []),
                        "submitted_at": now_iso(),
                    }
                    item["updated_at"] = now_iso()
                    save_json(FOLLOWUPS_PATH, followups)
                    append_audit(item.get("owner", "患者端"), "提交随访反馈", item.get("follow_id", ""), item["status"])
                    return self.json_response(item)
            return self.json_response({"error": "未找到随访任务"}, status=404)
        if path == "/api/reviews/decision":
            reviews = read_state(REVIEWS_PATH)
            key = body.get("reviewId") or body.get("taskId")
            for item in reviews:
                if key in {item.get("review_id"), item.get("task_id")}:
                    doctor_review = {
                        "risk_level": body.get("riskLevel", item.get("risk_level")),
                        "decision": body.get("decision", "提交复核意见"),
                        "due_date": body.get("dueDate") or item.get("doctor_review", {}).get("due_date"),
                        "tests": body.get("tests", ""),
                        "opinion": body.get("opinion", ""),
                        "patient_message": body.get("patientMessage", ""),
                        "reviewer": body.get("reviewer", "课程设计医生端"),
                        "updated_at": now_iso(),
                    }
                    item["status"] = body.get("status") or ("已保存草稿" if body.get("draft") else "已提交审核意见")
                    item["risk_level"] = doctor_review["risk_level"]
                    item["doctor_review"] = doctor_review
                    item["updated_at"] = doctor_review["updated_at"]
                    save_json(REVIEWS_PATH, reviews)
                    update_followup_from_review(item, body)
                    append_audit(doctor_review["reviewer"], "提交医生复核" if not body.get("draft") else "保存医生草稿", item.get("review_id", ""), item["status"])
                    return self.json_response(item)
            return self.json_response({"error": "未找到审核任务"}, status=404)
        return self.json_response({"error": "Not found"}, status=404)

    def read_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8") if length else "{}"
        return json.loads(raw or "{}")

    def json_response(self, value: Any, status: int = 200) -> None:
        data = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def main() -> None:
    DATA.mkdir(exist_ok=True)
    for path in [REVIEWS_PATH, FOLLOWUPS_PATH, AUDIT_PATH, HISTORY_PATH]:
        if not path.exists():
            save_json(path, [])
    default_host = "0.0.0.0" if "PORT" in os.environ else "127.0.0.1"
    host = os.environ.get("HOST", default_host)
    port = int(os.environ.get("PORT", "8787"))
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"Lab report agent prototype: http://{host}:{port}")
    server.serve_forever()


if __name__ == "__main__":
    main()
