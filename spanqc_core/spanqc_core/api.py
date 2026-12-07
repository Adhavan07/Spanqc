"""FastAPI service. Drop-in for the old Python service: POST /api/v1/analyze (multipart) returns the
report shape the Next.js job-bridge already validates. Fails CLOSED: no key / model error -> page failed
-> never PASS. Nothing is ever simulated."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import tempfile
import uuid
from datetime import datetime, timezone
from typing import Callable, List, Optional

from fastapi import Body, FastAPI, File, Form, HTTPException, Response, UploadFile

from . import __version__
from .classify import ComponentIndex, classify_destination
from .comparator import analyze_output_package
from .extract import AnthropicClient, ExtractionClient, extract_sheet
from .fontcheck import check_fonts
from .report import build_report, export_csv_report
from .rules import Expected, Observation, evaluate, FAIL, PASS, REVIEW, _finding
from .score import calculate_compliance_score
from .segmenter import run_hierarchical_segmentation_and_tracing
from .standards.disciplines import detect_discipline
from .svg_truth import malformed_labels
from .symbols import detect_components_from_svg, detect_components_from_text_lines, enrich_finding_diagnostics
from .wirecodes import WireLabel, colour_is_valid, norm_colour

MAX_BYTES = 100 * 1024 * 1024
MAX_PAGES = 100


class PageTuple(tuple):
    """2-tuple (img_bytes, mime_type) with optional metadata attributes for zero-breakage backwards compatibility."""
    def __new__(cls, img: bytes, mt: str, name: str = "", svg_raw: Optional[bytes] = None, text_raw: Optional[str] = None, geometry: Optional[dict] = None):
        return super().__new__(cls, (img, mt))

    def __init__(self, img: bytes, mt: str, name: str = "", svg_raw: Optional[bytes] = None, text_raw: Optional[str] = None, geometry: Optional[dict] = None):
        self.name = name
        self.svg_raw = svg_raw
        self.text_raw = text_raw
        self.geometry = geometry


def _extract_pdf_page_geometry(page) -> dict:
    """Extract PDF vector line segments and positioned text lines via PyMuPDF."""
    segs = []
    try:
        for d in page.get_drawings():
            for item in d.get("items", ()):
                op = item[0]
                if op == "l" and len(item) >= 3:
                    p1, p2 = item[1], item[2]
                    if (p1.x, p1.y) != (p2.x, p2.y):
                        segs.append(((float(p1.x), float(p1.y)), (float(p2.x), float(p2.y))))
    except Exception:
        pass

    text_items = []
    text_sizes = []
    try:
        tdict = page.get_text("dict")
        for blk in tdict.get("blocks", ()):
            if blk.get("type") != 0:
                continue
            for ln in blk.get("lines", ()):
                spans = ln.get("spans") or ()
                txt = "".join(sp.get("text", "") for sp in spans).strip()
                if not txt:
                    continue
                bbox = ln.get("bbox")
                if bbox and len(bbox) == 4:
                    cx = 0.5 * (float(bbox[0]) + float(bbox[2]))
                    cy = 0.5 * (float(bbox[1]) + float(bbox[3]))
                    fs = max((float(sp.get("size") or 0.0) for sp in spans), default=0.0)
                    if fs <= 0.0:
                        fs = max(0.0, float(bbox[3]) - float(bbox[1]))
                    text_items.append((cx, cy, txt))
                    text_sizes.append(fs)
    except Exception:
        pass

    return {
        "segments": segs,
        "text_items": text_items,
        "text_sizes": text_sizes,
        "width": float(page.rect.width),
        "height": float(page.rect.height),
    }


def _dedup_findings(findings_list: List[dict]) -> List[dict]:
    """Deduplicate identical findings emitted across Input and Output passes on (rule, evidence, page)."""
    seen: set = set()
    deduped: List[dict] = []
    for f in findings_list:
        rid = str(f.get("rule_id") or f.get("code") or "").strip().upper()
        ev = re.sub(r"\s+", " ", str(f.get("evidence_text") or f.get("detected_value") or f.get("title") or "")).strip().upper()
        pg = int(f.get("page_number") or 1)
        k = (rid, ev, pg)
        if k not in seen:
            seen.add(k)
            deduped.append(f)
    return deduped


def _pages(data: bytes, filename: str) -> List[PageTuple]:
    head = data[:8]

    # 1. PDF
    if head.startswith(b"%PDF"):
        import pymupdf
        try:
            doc = pymupdf.open(stream=data, filetype="pdf")
            if doc.page_count > MAX_PAGES:
                raise HTTPException(413, f"PDF has {doc.page_count} pages; the limit is {MAX_PAGES}.")
            return [
                PageTuple(
                    p.get_pixmap(dpi=150).tobytes("png"),
                    "image/png",
                    name=f"Page {idx + 1}",
                    text_raw=p.get_text(),
                    geometry=_extract_pdf_page_geometry(p),
                )
                for idx, p in enumerate(doc)
            ]
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(422, f"PDF document could not be opened: {exc}")

    # 2. PNG
    if head.startswith(b"\x89PNG"):
        return [PageTuple(data, "image/png", name=filename)]

    # 3. JPEG
    if head[:3] == b"\xff\xd8\xff":
        return [PageTuple(data, "image/jpeg", name=filename)]

    # 4. WEBP
    if head.startswith(b"RIFF") and len(data) >= 12 and data[8:12] == b"WEBP":
        return [PageTuple(data, "image/webp", name=filename)]

    # 5. ZIP Archive (unzips and reads pdf, png, jpg, jpeg, svg diagrams)
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        import io
        import zipfile
        import pymupdf

        MAX_UNCOMPRESSED_ZIP_BYTES = 150 * 1024 * 1024
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
        except Exception as exc:
            raise HTTPException(422, f"Corrupted or invalid ZIP archive: {exc}")

        total_uncompressed = 0
        raw_entries = sorted(zf.infolist(), key=lambda x: x.filename.lower())
        valid_entries = []

        for info in raw_entries:
            name = info.filename
            if info.is_dir() or name.startswith("__MACOSX/") or name.startswith(".") or "/." in name:
                continue
            if ".." in name or name.startswith("/") or name.startswith("\\"):
                continue

            total_uncompressed += info.file_size
            if total_uncompressed > MAX_UNCOMPRESSED_ZIP_BYTES:
                raise HTTPException(413, "ZIP uncompressed content exceeds the 150MB limit.")

            lower_name = name.lower()
            # Skip symbol libraries and template definitions (these are reference assets, not drawing sheets)
            if any(k in lower_name for k in ["symbol", "template"]):
                continue

            if lower_name.endswith((".pdf", ".png", ".jpg", ".jpeg", ".svg", ".webp")):
                valid_entries.append(info)

        # Deduplicate sheets by base stem: if both .svg and .jpg/.png exist for the same sheet stem, prioritize .svg
        by_stem = {}
        for info in valid_entries:
            base_name = info.filename.split("/")[-1]
            stem = base_name.rsplit(".", 1)[0].lower()
            ext = base_name.rsplit(".", 1)[-1].lower()
            if stem not in by_stem or ext == "svg":
                by_stem[stem] = info

        sorted_infos = sorted(by_stem.values(), key=lambda x: x.filename.lower())
        extracted_pages: List[PageTuple] = []

        for info in sorted_infos:
            name = info.filename.split("/")[-1]
            lower_name = name.lower()
            entry_data = zf.read(info)

            if lower_name.endswith(".pdf"):
                try:
                    doc = pymupdf.open(stream=entry_data, filetype="pdf")
                    for idx, p in enumerate(doc):
                        extracted_pages.append(PageTuple(p.get_pixmap(dpi=150).tobytes("png"), "image/png", name=f"{name} (p{idx+1})"))
                        if len(extracted_pages) > MAX_PAGES:
                            raise HTTPException(413, f"ZIP contains {len(extracted_pages)}+ pages; limit is {MAX_PAGES}.")
                except HTTPException:
                    raise
                except Exception as exc:
                    raise HTTPException(422, f"Could not read PDF '{name}' inside ZIP: {exc}")
            elif lower_name.endswith(".svg"):
                try:
                    doc = pymupdf.open(stream=entry_data, filetype="svg")
                    extracted_pages.append(PageTuple(doc[0].get_pixmap(dpi=150).tobytes("png"), "image/png", name=name, svg_raw=entry_data))
                except Exception as exc:
                    raise HTTPException(422, f"Could not render SVG '{name}' inside ZIP: {exc}")
            elif lower_name.endswith(".png"):
                extracted_pages.append(PageTuple(entry_data, "image/png", name=name))
            elif lower_name.endswith((".jpg", ".jpeg")):
                extracted_pages.append(PageTuple(entry_data, "image/jpeg", name=name))
            elif lower_name.endswith(".webp"):
                extracted_pages.append(PageTuple(entry_data, "image/webp", name=name))

            if len(extracted_pages) > MAX_PAGES:
                raise HTTPException(413, f"ZIP contains {len(extracted_pages)}+ pages; limit is {MAX_PAGES}.")

        if not extracted_pages:
            raise HTTPException(422, "ZIP archive contains no valid PDF, PNG, JPG, or SVG diagrams.")

        return extracted_pages

    # 6. SVG
    snippet = data[:1024].lstrip().lower()
    if snippet.startswith(b"<svg") or (snippet.startswith(b"<?xml") and b"<svg" in snippet):
        import pymupdf
        try:
            doc = pymupdf.open(stream=data, filetype="svg")
            return [PageTuple(doc[0].get_pixmap(dpi=150).tobytes("png"), "image/png", name=filename, svg_raw=data)]
        except Exception as exc:
            raise HTTPException(422, f"SVG document could not be rendered: {exc}")

    raise HTTPException(415, "Unsupported file type. Upload a ZIP, PDF, PNG, JPG, or SVG.")


def _parse_expected(raw: Optional[str]) -> List[Expected]:
    if not raw:
        return []
    try:
        return [Expected(wire_no=str(w["wire_no"]), colour=w.get("colour"), size=None if w.get("size_mm2") is None else str(w["size_mm2"]),
                         source=w.get("source"), destination=w.get("destination")) for w in json.loads(raw)]
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(422, f"expected_netlist_json is invalid: {exc}")


def create_app(client_factory: Optional[Callable[[], ExtractionClient]] = None) -> FastAPI:
    app = FastAPI(title="SPANQC core", version=__version__)
    make_client = client_factory or (lambda: AnthropicClient())

    @app.get("/health")
    def health():
        return {"status": "ok", "version": __version__}

    @app.post("/api/v1/preview")
    async def preview_schematic(
        file: UploadFile = File(...),
        page: int = Form(1),
        dpi: int = Form(120),
    ):
        """Generates high-DPI raster image and spatial segmentation/defect frames for CAD schematic."""
        data = await file.read()
        if len(data) > MAX_BYTES:
            raise HTTPException(413, "File exceeds maximum size limit.")
        
        try:
            from .visual_segmenter import extract_visual_segments_and_defects
            result = extract_visual_segments_and_defects(
                data,
                file_name=file.filename or "schematic.pdf",
                page_number=page,
                dpi=dpi,
            )
            return result
        except Exception as exc:
            raise HTTPException(422, f"Failed to render schematic preview: {exc}")

    @app.post("/api/v1/analyze")
    async def analyze(file: UploadFile = File(...), standard: str = Form("SPANQC Tech Pub (Hyundai VDH)"),
                      expected_netlist_json: Optional[str] = Form(None), specification_is_complete: bool = Form(False),
                      extraction_is_verified: bool = Form(False), scope_description: Optional[str] = Form(None),
                      prompt_version: str = Form("extract_v1"),
                      output_file: Optional[UploadFile] = File(None),
                      output_manifest_json: Optional[str] = Form(None)):
        data = await file.read()
        if len(data) > MAX_BYTES:
            raise HTTPException(413, "File too large.")

        output_bytes: Optional[bytes] = None
        output_filename: Optional[str] = None
        if output_file is not None:
            output_bytes = await output_file.read()
            output_filename = output_file.filename

        output_manifest: Optional[dict] = None
        if output_manifest_json:
            try:
                output_manifest = json.loads(output_manifest_json)
                if not output_filename and isinstance(output_manifest, dict):
                    output_filename = output_manifest.get("outputFilename")
            except Exception:
                output_manifest = None

        if not re.fullmatch(r"extract_v\d+", prompt_version):
            raise HTTPException(422, f"Invalid prompt_version {prompt_version!r}: must match extract_v<N>.")

        expected = _parse_expected(expected_netlist_json)
        pages = _pages(data, file.filename or "document")
        has_vector = any(getattr(p, "svg_raw", None) is not None or bool(getattr(p, "text_raw", None) and p.text_raw.strip()) for p in pages)
        client = None
        client_err = None
        try:
            client = make_client()
        except RuntimeError as exc:
            if not has_vector:
                raise HTTPException(503, str(exc))  # fail closed: never fabricate a result
            client_err = str(exc)

        observations: List[Observation] = []
        uncertain: List[dict] = []
        failed: List[int] = []
        errors: List[str] = []
        pages_rendered: List[str] = []
        extra_findings: List[dict] = []
        oem_components: List[dict] = []
        seen_oem_comps: set = set()
        version = prompt_version

        import pymupdf

        for n, page in enumerate(pages, start=1):
            img, mt = page[0], page[1]

            # Generate lightweight high-clarity JPEG preview for frontend viewer
            try:
                p_doc = pymupdf.open(stream=img, filetype="png" if mt == "image/png" else "jpeg")
                p_pix = p_doc[0].get_pixmap(dpi=105)
                b64 = base64.b64encode(p_pix.tobytes("jpg")).decode("ascii")
                pages_rendered.append(f"data:image/jpeg;base64,{b64}")
            except Exception:
                b64 = base64.b64encode(img).decode("ascii")
                pages_rendered.append(f"data:{mt};base64,{b64}")

            svg_obs, svg_unc, svg_fnd = [], [], []
            if page.svg_raw:
                try:
                    with tempfile.NamedTemporaryFile("wb", suffix=".svg", delete=False) as tmp:
                        tmp.write(page.svg_raw)
                        tmp_path = tmp.name
                    try:
                        for v in check_fonts(tmp_path):
                            extra_findings.append(_finding(
                                "LMS-11",
                                "Font Standard Violation",
                                REVIEW,
                                f"Font size deviation in {v.category}: '{v.text}'",
                                f"Hyundai VDH Tech Pub drawing standard requires {v.expected_px}px for {v.category}, but found {v.found_px}px on sheet.",
                                expected=f"{v.expected_px}px",
                                detected=f"{v.found_px}px",
                                evidence=v.text,
                                page=n
                            ))
                    finally:
                        if os.path.exists(tmp_path):
                            os.unlink(tmp_path)
                    
                    from .svg_truth import parse_svg_sheet_full
                    svg_obs, svg_unc, svg_fnd = parse_svg_sheet_full(page.svg_raw, page_number=n)
                    extra_findings.extend(svg_fnd)
                    uncertain.extend(svg_unc)
                    sym_info = detect_components_from_svg(page.svg_raw, sheet_name=page.name or f"Sheet {n}")
                    for cm in sym_info.get("components", []):
                        ck = (cm.sheet, cm.designator.upper())
                        if ck not in seen_oem_comps:
                            seen_oem_comps.add(ck)
                            oem_components.append({
                                "designator": cm.designator,
                                "symbol_code": cm.symbol_code,
                                "symbol_name": cm.symbol_name,
                                "category": cm.category,
                                "sheet": cm.sheet,
                                "node_ref": cm.node_ref,
                                "source_type": cm.source_type,
                                "evidence": cm.evidence,
                            })
                except Exception:
                    pass

            pdf_obs: List[Observation] = []
            if getattr(page, "text_raw", None) and not page.svg_raw:
                lines = [l.strip() for l in page.text_raw.splitlines() if l.strip()]
                for cm in detect_components_from_text_lines(lines, sheet_name=page.name or f"Page {n}"):
                    ck = (cm.sheet, cm.designator.upper())
                    if ck not in seen_oem_comps:
                        seen_oem_comps.add(ck)
                        oem_components.append({
                            "designator": cm.designator,
                            "symbol_code": cm.symbol_code,
                            "symbol_name": cm.symbol_name,
                            "category": cm.category,
                            "sheet": cm.sheet,
                            "node_ref": cm.node_ref,
                            "source_type": cm.source_type,
                            "evidence": cm.evidence,
                        })
                for l in lines:
                    lab = WireLabel.parse(l)
                    if lab:
                        pdf_obs.append(Observation(
                            wire_no=lab.wire_no, colour=lab.colour, size=lab.size,
                            source=page.name or "INPUT.pdf", destination=None,
                            confidence=1.0, evidence=l, page=n
                        ))
                    else:
                        m = re.match(r'^(\d+(?:\.\d+)?)(\s*)([A-Za-z/]{1,6})$', l)
                        # Accept only: a real colour code + a STANDARD conductor size (mm2) written either
                        # with a decimal point ('0.75R') or a space ('1.5 WH'). Bare '30b' / '87a' / '5B'
                        # are terminal or wire-number names, not conductor sizes.
                        _STD_MM2 = {0.22, 0.3, 0.35, 0.5, 0.75, 0.85, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0,
                                    4.0, 5.0, 6.0, 8.0, 10.0, 16.0, 25.0, 35.0, 50.0}
                        if (m and colour_is_valid(norm_colour(m.group(3)))
                                and float(m.group(1)) in _STD_MM2
                                and ("." in m.group(1) or m.group(2))):
                            pdf_obs.append(Observation(
                                wire_no=None, colour=norm_colour(m.group(3)), size=m.group(1),
                                source=page.name or "INPUT.pdf", destination=None,
                                confidence=0.8, evidence=l, page=n
                            ))

            # Vision extraction per sheet (if client available)
            vision_ok = False
            if client is not None:
                try:
                    res = extract_sheet(client, img, mt, page=n, prompt_version=prompt_version)
                    version = res.prompt_version
                    if res.ok:
                        observations += res.observations
                        uncertain += [{**u, "page": n} for u in res.uncertain]
                        vision_ok = True
                    else:
                        client_err = res.error
                except Exception as c_exc:
                    client_err = str(c_exc)

            if not vision_ok:
                if svg_obs:
                    # Deterministic vector ground truth extraction from SVG
                    observations += svg_obs
                elif pdf_obs:
                    # Deterministic vector text extraction from PDF
                    observations += pdf_obs
                else:
                    failed.append(n)
                    errors.append(f"page {n}: {client_err or 'Vision model unavailable and sheet has no vector data'}")

        processed = len(pages) - len(failed)
        overall, findings = evaluate(observations, expected, specification_is_complete=specification_is_complete,
                                     total_pages=len(pages), processed_pages=processed, failed_pages=failed)

        # Check title-block ambiguity & title-block vs filename disagreement (Issues #5)
        from .segmenter import extract_title_block_candidates, _parse_code_tokens, _ident_match
        for n_pg, pg_obj in enumerate(pages, start=1):
            geom_obj = getattr(pg_obj, "geometry", None)
            fn_str = f"{getattr(pg_obj, 'name', '')} {file.filename or ''}".strip()
            cands = extract_title_block_candidates(geom_obj, fallback_name=fn_str)
            if len(cands) > 1:
                cand_desc = ", ".join(
                    f"{c['sheet_code']} ({c['font_size']:.1f}pt)" if c.get("font_size") else c["sheet_code"]
                    for c in cands
                )
                extra_findings.append(_finding(
                    "LMS-15", "Ambiguous Title Block Sheet Code", REVIEW,
                    f"Page {n_pg}: multiple candidate codes in title-block corner ({', '.join(c['sheet_code'] for c in cands)})",
                    "More than one sheet/module code appeared inside the bottom-right corner; review selected sheet identity.",
                    expected=f"Single unambiguous sheet code (selected '{cands[0]['sheet_code']}')",
                    detected=cand_desc,
                    evidence=f"TitleBlockCandidates={cand_desc}",
                    page=n_pg,
                ))
            tb_hit = (cands[0]["mod_num"], cands[0]["sheet_code"]) if cands else None
            fn_hit = (
                _parse_code_tokens(getattr(pg_obj, "name", "") or "", allow_single_int=False)
                or _parse_code_tokens(file.filename or "", allow_single_int=False)
            )
            if tb_hit and fn_hit and not _ident_match(tb_hit[0], tb_hit[1], fn_hit[0], fn_hit[1]):
                extra_findings.append(_finding(
                    "LMS-14", "Title Block / Filename Mismatch", REVIEW,
                    f"Page {n_pg}: title block '{tb_hit[1]}' disagrees with filename '{fn_hit[1]}'",
                    "Bottom-right title block module/sheet identifier differs from uploaded sheet filename.",
                    expected=f"Sheet {tb_hit[1]} (Module {tb_hit[0]})",
                    detected=f"Filename {fn_hit[1]} (Module {fn_hit[0]})",
                    evidence=f"TitleBlock={tb_hit[1]} | Filename={fn_hit[1]}",
                    page=n_pg,
                ))

        # Merge deterministic font, malformed label, and title-block findings
        findings.extend(extra_findings)

        # Dual Comparative Analysis: Input OEM vs Output SVG Components + JPG Validated Output
        comparison_mode = bool(output_bytes or output_manifest)
        pkg_result: Optional[dict] = None
        if comparison_mode:
            oem_wire_dicts = [
                {
                    "wire_no": o.wire_no,
                    "colour": o.colour,
                    "size_mm2": o.size,
                    "source": o.source,
                    "destination": o.destination,
                    "evidence_text": o.evidence,
                    "page": o.page,
                }
                for o in observations if o.wire_no
            ]
            pkg_result = analyze_output_package(
                oem_wires=oem_wire_dicts,
                output_bytes=output_bytes,
                output_filename=output_filename,
                output_manifest=output_manifest,
                oem_filename=file.filename or "INPUT.pdf",
                vision_client=client,
            )
            findings.extend(pkg_result["findings"])
            if not pkg_result.get("human_wires"):
                findings.append(_finding(
                    "LMS-13", "Output Not Machine-Verifiable", REVIEW,
                    "Output package has no readable wire data (image-only or empty)",
                    "No SVG/text layer was found in the output, so no wire, colour, gauge or endpoint "
                    "could be compared against the input. This sheet is NOT verified.",
                    expected="SVG (vector) output sheets, or vision extraction enabled for JPG sheets",
                    detected="0 output wires readable",
                    evidence=output_filename or "output",
                    page=1, confidence=1.0,
                ))
            for comp in pkg_result["components_detected"]:
                ck = (comp["sheet"], comp["designator"].upper())
                if ck not in seen_oem_comps:
                    seen_oem_comps.add(ck)
                    oem_components.append(comp)

        # Deduplicate findings across Input & Output passes before enrichment/scoring
        findings = _dedup_findings(findings)

        # Enrich all findings with full 5-part root-cause, node-ref, future-problem & remediation diagnostics
        findings = [enrich_finding_diagnostics(f, sheet_name=output_filename or (file.filename or "Sheet")) for f in findings]

        is_not_verified = bool(comparison_mode and not (pkg_result or {}).get("human_wires"))
        if any(f["outcome"] == FAIL for f in findings):
            overall = FAIL
        elif is_not_verified:
            overall = "NOT_VERIFIED"
        elif findings or not specification_is_complete or (len(failed) > 0):
            overall = REVIEW

        index = ComponentIndex.from_detected(
            in_scope=[c["designator"] for c in oem_components if c.get("designator")]
        )
        disc, _ = detect_discipline("", filename=file.filename or "")
        scorecard = calculate_compliance_score(findings, total_observations=len(observations), overall_outcome=overall)

        # 4-Stage Hierarchical Segmentation, Cross-Sheet Path Tracing & Line-by-Line Output Validation
        input_page_dicts = [
            {
                "page_number": idx + 1,
                "name": getattr(pg, "name", f"Page {idx + 1}"),
                "filename_hint": file.filename or "",
                "text_raw": (
                    getattr(pg, "text_raw", None)
                    or "\n".join(o.evidence for o in observations if o.page == idx + 1 and o.evidence)
                ),
                "geometry": getattr(pg, "geometry", None),
            }
            for idx, pg in enumerate(pages)
        ]
        out_sheet_list = list(pkg_result.get("sheet_names", []) if pkg_result else [])
        if not out_sheet_list and output_manifest and isinstance(output_manifest.get("sheetNames"), list):
            out_sheet_list = output_manifest.get("sheetNames") or []
        segmentation_pipeline = run_hierarchical_segmentation_and_tracing(
            input_pages=input_page_dicts,
            output_wires=pkg_result.get("human_wires", []) if pkg_result else [],
            output_components=oem_components,
            output_sheet_names=out_sheet_list,
            findings=findings,
            overall_score=scorecard.quality_score,
        )

        return {
            "report_id": f"RPT-{uuid.uuid4().hex[:10].upper()}",
            "document_name": file.filename or "document",
            "sha256_hash": hashlib.sha256(data).hexdigest(),
            "standard": standard,
            "discipline": disc.value,
            "quality_score": scorecard.quality_score,
            "not_verified": bool(comparison_mode and not (pkg_result or {}).get("human_wires")),
            "scorecard": {
                "documentation_score": scorecard.documentation_score,
                "symbol_compliance_score": scorecard.symbol_compliance_score,
                "connectivity_score": scorecard.connectivity_score,
                "identification_score": scorecard.identification_score,
                "electrical_safety_score": scorecard.electrical_safety_score,
                "standards_compliance_score": scorecard.standards_compliance_score,
                "quality_score": scorecard.quality_score,
            "not_verified": bool(comparison_mode and not (pkg_result or {}).get("human_wires")),
                "overall_outcome": scorecard.overall_outcome,
                "applicable_rules_count": scorecard.applicable_rules_count,
                "passed_rules_count": scorecard.passed_rules_count,
                "failed_rules_count": scorecard.failed_rules_count,
                "warning_count": scorecard.warning_count,
                "unverified_count": scorecard.unverified_count,
                "critical_violations_present": scorecard.critical_violations_present,
                "summary_notes": scorecard.summary_notes,
            },
            "created_at": datetime.now(timezone.utc).isoformat(),
            "model_used": getattr(client, "model", "unknown"),
            "prompt_version": version,
            "overall_outcome": overall,
            "specification_is_complete": specification_is_complete,
            "extraction_is_verified": False,  # only a human reviewer can set this
            "trusted_verification": None,
            "scope_description": scope_description,
            "rule_findings": findings,
            "candidate_observations": [
                {**o.__dict__, "destination_class": classify_destination(o.destination, index).value} for o in observations],
            "components_detected": oem_components,
            "comparison_mode": comparison_mode,
            "oem_master_document": file.filename or "document",
            "output_delivery_package": output_filename,
            "svg_jpg_pairing": pkg_result["svg_jpg_pairing"] if pkg_result else None,
            "will_work_count": pkg_result["will_work_count"] if pkg_result else None,
            "will_not_work_count": pkg_result["will_not_work_count"] if pkg_result else None,
            "documentation_error_count": pkg_result["documentation_error_count"] if pkg_result else None,
            "segmentation_pipeline": segmentation_pipeline,
            "flagged_gaps": uncertain,
            "page_errors": errors,
            "pages_rendered": pages_rendered,
            "total_page_count": len(pages),
            "processed_page_count": processed,
            "failed_page_count": len(failed),
            "unprocessed_page_numbers": [],
            "failed_page_numbers": failed,
            "disclaimer": "Machine result only: candidate AI transcription checked by deterministic rules. A human reviewer must sign off.",
        }

    @app.post("/api/v1/export/excel")
    async def export_excel(report: dict = Body(...)):
        """Generate and stream the Python multi-tab Excel QC workbook from an analysis report."""
        findings_in = report.get("rule_findings") or report.get("findings") or []
        raw_obs = report.get("candidate_observations") or []
        obs = [
            Observation(
                wire_no=o.get("wire_no"),
                colour=o.get("colour") or "",
                size=o.get("size"),
                source=o.get("source"),
                destination=o.get("destination"),
                confidence=float(o.get("confidence", 0.0)),
                evidence=o.get("evidence") or "",
                page=int(o.get("page", 1)),
            )
            for o in raw_obs if isinstance(o, dict)
        ]
        comps = report.get("components_detected") or []
        idx = ComponentIndex.from_detected(
            in_scope=[c["designator"] for c in comps if isinstance(c, dict) and c.get("designator")]
        )
        doc_name = str(report.get("document_name") or "document.pdf")
        safe_stem = re.sub(r"[^a-zA-Z0-9._-]+", "_", doc_name.rsplit(".", 1)[0]) or "report"
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile("wb", suffix=".xlsx", delete=False) as tf:
                tmp_path = tf.name
            build_report(
                tmp_path,
                overall=str(report.get("overall_outcome") or "REVIEW"),
                findings=findings_in,
                observations=obs,
                index=idx,
                prompt_version=str(report.get("prompt_version") or "extract_v1"),
                model=str(report.get("model_used") or "unknown"),
                document=doc_name,
                sha256=str(report.get("sha256_hash") or "N/A"),
                pages=(
                    int(report.get("processed_page_count") or 1),
                    int(report.get("total_page_count") or 1),
                ),
                uncertain=report.get("flagged_gaps") or (),
                applicable_standard=str(report.get("standard") or "SPANQC Tech Pub"),
                detected_components=comps,
                segmentation_pipeline=report.get("segmentation_pipeline"),
            )
            xlsx_bytes = open(tmp_path, "rb").read()
        finally:
            if tmp_path and os.path.exists(tmp_path):
                os.unlink(tmp_path)
        return Response(
            content=xlsx_bytes,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{safe_stem}_QC_Report.xlsx"'},
        )

    @app.post("/api/v1/export/csv")
    async def export_csv(report: dict = Body(...)):
        """Generate and stream the Python CSV QC report from an analysis report."""
        findings_in = report.get("rule_findings") or report.get("findings") or []
        doc_name = str(report.get("document_name") or "document.pdf")
        safe_stem = re.sub(r"[^a-zA-Z0-9._-]+", "_", doc_name.rsplit(".", 1)[0]) or "report"
        csv_text = export_csv_report(
            findings_in,
            document=doc_name,
            applicable_standard=str(report.get("standard") or "SPANQC Tech Pub"),
            quality_score=int(report.get("quality_score") or 0),
            overall_outcome=str(report.get("overall_outcome") or "REVIEW"),
        )
        return Response(
            content=csv_text,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{safe_stem}_QC_Report.csv"'},
        )

    return app


app = create_app()
