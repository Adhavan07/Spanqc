"""Modular Electrical Segmentation Engine for Heavy Vehicles (Hyundai VDH / Off-Highway).

Divides complex multi-page vehicle schematics into 6 functional electrical segments:
1. SEG_FB1: Fuse Box FB1 & Power Distribution (fuses F1-F36, relays CK*/CR*, KL30/KL15/KL31)
2. SEG_CMCU: Central Machine Control Unit & Cluster (connectors CN-51, CN-52, CN-56)
3. SEG_ENGINE: Engine ECU, Alternator, Battery Relay, Starter circuits
4. SEG_CABIN: Cabin controls, lighting, switches, instrumentation
5. SEG_HYDRAULIC: Transmission and Hydraulic control solenoids
6. SEG_CHASSIS: Chassis controller CA30, connector CN-93 (90+ pins), CA80 sensor/motor
7. SEG_RELAYS: Auxiliary Relay Matrix CCR1-CCR36
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple


class FunctionalSegment(str, Enum):
    FB1_FUSEBOX = "FB1_FUSEBOX"
    CMCU_CONTROLLER = "CMCU_CONTROLLER"
    ENGINE_POWER = "ENGINE_POWER"
    CABIN_LIGHTING = "CABIN_LIGHTING"
    HYDRAULIC_TRANS = "HYDRAULIC_TRANS"
    CHASSIS_CA30 = "CHASSIS_CA30"
    RELAYS_AUX = "RELAYS_AUX"
    GENERAL = "GENERAL"


@dataclass
class SegmentPin:
    component: str
    connector: str
    pin: str
    wire_id: Optional[str] = None
    function_note: str = ""


@dataclass
class SegmentWire:
    wire_no: str
    colour: Optional[str] = None
    size_mm2: Optional[float] = None
    source_comp: Optional[str] = None
    source_pin: Optional[str] = None
    dest_comp: Optional[str] = None
    dest_pin: Optional[str] = None
    sheet_name: str = ""
    evidence_text: str = ""
    is_malformed: bool = False
    malformed_reason: str = ""


@dataclass
class SegmentModel:
    segment_type: FunctionalSegment
    segment_name: str
    sheets: List[str] = field(default_factory=list)
    components: Set[str] = field(default_factory=set)
    fuses: Dict[str, str] = field(default_factory=dict)  # fuse_id -> rating (e.g. F1 -> 30A)
    wires: List[SegmentWire] = field(default_factory=list)
    pins: List[SegmentPin] = field(default_factory=list)
    unconfirmed_boundaries: List[str] = field(default_factory=list)


def classify_sheet_segment(sheet_name: str, sheet_text: str = "") -> FunctionalSegment:
    """Classify an individual sheet into its primary functional electrical segment."""
    s = sheet_name.upper()
    t = sheet_text.upper()

    if "FB1" in s or "FUSE" in s or "CFB1" in t:
        return FunctionalSegment.FB1_FUSEBOX
    elif s.startswith("2-") or "CMCU" in t:
        return FunctionalSegment.CMCU_CONTROLLER
    elif s.startswith("3-") or "ENGINE" in t or "STARTER" in t:
        return FunctionalSegment.ENGINE_POWER
    elif s.startswith("4-") or "CAB" in t or "LIGHT" in t:
        return FunctionalSegment.CABIN_LIGHTING
    elif s.startswith("5") or "HYDRAULIC" in t or "TRANS" in t:
        return FunctionalSegment.HYDRAULIC_TRANS
    elif s.startswith("7") or "CA30" in t or "CN-93" in t:
        return FunctionalSegment.CHASSIS_CA30
    elif s.startswith("12-") or "CCR" in t:
        return FunctionalSegment.RELAYS_AUX
    else:
        return FunctionalSegment.GENERAL


def segment_drawing_package(
    sheets_data: Dict[str, Dict[str, Any]]
) -> Dict[FunctionalSegment, SegmentModel]:
    """Segment a collection of extracted sheet data into functional segment models."""
    segments: Dict[FunctionalSegment, SegmentModel] = {
        FunctionalSegment.FB1_FUSEBOX: SegmentModel(FunctionalSegment.FB1_FUSEBOX, "Module 1: FB1 Fuse Box & Power Rails"),
        FunctionalSegment.CMCU_CONTROLLER: SegmentModel(FunctionalSegment.CMCU_CONTROLLER, "Module 2: CMCU Master Controller"),
        FunctionalSegment.ENGINE_POWER: SegmentModel(FunctionalSegment.ENGINE_POWER, "Module 3: Engine & Main Battery Distribution"),
        FunctionalSegment.CABIN_LIGHTING: SegmentModel(FunctionalSegment.CABIN_LIGHTING, "Module 4: Cabin & Lighting Circuits"),
        FunctionalSegment.HYDRAULIC_TRANS: SegmentModel(FunctionalSegment.HYDRAULIC_TRANS, "Module 5: Hydraulic & Transmission Controls"),
        FunctionalSegment.CHASSIS_CA30: SegmentModel(FunctionalSegment.CHASSIS_CA30, "Module 7: CA30 Chassis Controller & CN-93"),
        FunctionalSegment.RELAYS_AUX: SegmentModel(FunctionalSegment.RELAYS_AUX, "Module 12: CCR Auxiliary Relay Matrix"),
        FunctionalSegment.GENERAL: SegmentModel(FunctionalSegment.GENERAL, "General Vehicle Wiring"),
    }

    for sheet_name, sheet_info in sheets_data.items():
        text_content = sheet_info.get("text", "")
        seg_type = classify_sheet_segment(sheet_name, text_content)
        seg = segments[seg_type]
        seg.sheets.append(sheet_name)

        # Harvest components
        for c in sheet_info.get("components", []):
            seg.components.add(c)

        # Harvest fuses
        for f_id, rating in sheet_info.get("fuses", {}).items():
            seg.fuses[f_id] = rating

        # Harvest wires
        for w in sheet_info.get("wires", []):
            seg.wires.append(w)

        # Harvest pins
        for p in sheet_info.get("pins", []):
            seg.pins.append(p)

    return segments


_SHEET_CODE_RE = re.compile(r"\b(1\s*FB1-\d+|\d{1,2}-\d{1,2}(?:-\d{1,2})?)\b", re.I)


def derive_module_title(
    mod_num: str,
    sheet_code: str = "",
    func_seg: FunctionalSegment = FunctionalSegment.GENERAL,
    components: Optional[List[str]] = None,
) -> str:
    """Derive a descriptive, data-driven module title from detected components and zone rather than vendor hardcoding."""
    zone_labels = {
        FunctionalSegment.FB1_FUSEBOX: "Power Distribution & Fuse Bus",
        FunctionalSegment.CMCU_CONTROLLER: "Master Controller & Logic I/O",
        FunctionalSegment.ENGINE_POWER: "Primary Power, Starter & Feeders",
        FunctionalSegment.CABIN_LIGHTING: "Control Switches, Panel & Lighting",
        FunctionalSegment.HYDRAULIC_TRANS: "Actuators, Solenoids & Drive Control",
        FunctionalSegment.CHASSIS_CA30: "Controller Interconnects & Connectors",
        FunctionalSegment.RELAYS_AUX: "Auxiliary Relay Matrix",
        FunctionalSegment.GENERAL: "Electrical Circuitry",
    }
    label = zone_labels.get(func_seg, "Electrical Circuitry")
    comps = [c for c in (components or []) if c][:3]
    if comps:
        return f"Module {mod_num}: {label} ({', '.join(comps)})"
    if sheet_code and sheet_code != mod_num:
        return f"Module {mod_num}: {label} [{sheet_code}]"
    return f"Module {mod_num}: {label}"


def _parse_code_tokens(raw_text: str, allow_single_int: bool = False) -> Optional[Tuple[str, str]]:
    if not raw_text:
        return None
    if re.search(r"\bFB1\b", raw_text, re.I):
        m_fb = re.search(r"\b(1\s*FB1-\d+|FB1-\d+)\b", raw_text, re.I)
        return "1", (m_fb.group(1).upper() if m_fb else "1 FB1")
    m = _SHEET_CODE_RE.search(raw_text)
    if m:
        code = m.group(1).strip()
        mod_num = code.split("-", 1)[0].split()[0]
        return mod_num, code
    if allow_single_int:
        m_single = re.match(r"^(?:Page\s+)?(\d{1,2})\b", raw_text.strip(), re.I)
        if m_single:
            n = m_single.group(1)
            return n, n
    return None


_TITLE_LABEL_RE = re.compile(
    r"\b(?:SHEET(?:\s*NO\.?)?|DWG(?:\s*NO\.?)?|DRAWING(?:\s*NO\.?)?|PAGE(?:\s*NO\.?)?|TITLE)\b",
    re.I,
)
_CROSS_REF_RE = re.compile(r"\b(?:REF|SEE|TO|FROM)\b", re.I)


def _ident_norm(code: str) -> str:
    return re.sub(r"[\s_]+", "", code or "").upper()


def _ident_match(a_mod: str, a_code: str, b_mod: str, b_code: str) -> bool:
    if a_mod != b_mod:
        return False
    na, nb = _ident_norm(a_code), _ident_norm(b_code)
    return bool(na and nb and (na == nb or na.endswith(nb) or nb.endswith(na)))


def extract_title_block_candidates(
    geometry: Optional[Dict[str, Any]],
    fallback_name: str = "",
) -> List[Dict[str, Any]]:
    """Return distinct candidate sheet codes in the bottom-right title-block corner
    (right 35%, bottom 15%), ranked by title label ('SHEET'/'DWG NO.'), font size,
    non-cross-reference text, and filename tie-breaking — NOT proximity to border."""
    if not geometry:
        return []
    text_items = geometry.get("text_items") or []
    if not text_items:
        return []
    text_sizes = geometry.get("text_sizes") or []
    w = float(geometry.get("width") or 0.0)
    h = float(geometry.get("height") or 0.0)
    if w <= 0 or h <= 0:
        xs = [float(it[0]) for it in text_items] + [float(pt[0]) for seg in (geometry.get("segments") or []) for pt in seg]
        ys = [float(it[1]) for it in text_items] + [float(pt[1]) for seg in (geometry.get("segments") or []) for pt in seg]
        w = max(xs, default=0.0)
        h = max(ys, default=0.0)
    if w <= 0 or h <= 0:
        return []

    tb_rows: List[Tuple[float, float, str, float]] = []
    for idx, it in enumerate(text_items):
        x, y, txt = float(it[0]), float(it[1]), str(it[2])
        if x >= 0.65 * w and y >= 0.85 * h:
            fs = float(it[3]) if len(it) > 3 else (float(text_sizes[idx]) if idx < len(text_sizes) else 0.0)
            tb_rows.append((x, y, txt, fs))
    if not tb_rows:
        return []

    label_anchors = [
        (ax, ay)
        for ax, ay, atxt, _ in tb_rows
        if _TITLE_LABEL_RE.search(atxt) and not _parse_code_tokens(atxt, allow_single_int=False)
    ]
    fn_hit = _parse_code_tokens(fallback_name or "", allow_single_int=False)

    # Match each title label anchor ('SHEET', 'DWG NO.', ...) to its single closest nearby code
    parsed_rows = []
    for x, y, txt, fs in tb_rows:
        hit = _parse_code_tokens(txt, allow_single_int=False)
        if hit:
            parsed_rows.append((x, y, txt, fs, hit))

    anchored_coords: Set[Tuple[float, float]] = set()
    for ax, ay in label_anchors:
        nearby = [
            (
                ((ax - px) / w) ** 2 + ((ay - py) / h) ** 2,
                (px, py),
            )
            for px, py, _, _, _ in parsed_rows
            if abs(ax - px) <= 0.15 * w and abs(ay - py) <= 0.06 * h
        ]
        if nearby:
            nearby.sort(key=lambda item: item[0])
            anchored_coords.add(nearby[0][1])

    by_code: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for x, y, txt, fs, (mod_num, sheet_code) in parsed_rows:
        has_label = bool(_TITLE_LABEL_RE.search(txt)) or (x, y) in anchored_coords
        not_cross_ref = not bool(_CROSS_REF_RE.search(txt))
        matches_fn = bool(fn_hit and _ident_match(mod_num, sheet_code, fn_hit[0], fn_hit[1]))
        cand = {
            "mod_num": mod_num,
            "sheet_code": sheet_code,
            "text": txt,
            "font_size": fs,
            "has_label": has_label,
            "not_cross_ref": not_cross_ref,
            "matches_filename": matches_fn,
        }
        key = (mod_num, _ident_norm(sheet_code))
        prev = by_code.get(key)
        score_cur = (1 if has_label else 0, round(fs, 1), 1 if not_cross_ref else 0, 1 if matches_fn else 0)
        if prev is None or score_cur > (
            1 if prev["has_label"] else 0,
            round(prev["font_size"], 1),
            1 if prev["not_cross_ref"] else 0,
            1 if prev["matches_filename"] else 0,
        ):
            by_code[key] = cand

    candidates = list(by_code.values())
    candidates.sort(
        key=lambda c: (
            1 if c["has_label"] else 0,
            round(c["font_size"], 1),
            1 if c["not_cross_ref"] else 0,
            1 if c["matches_filename"] else 0,
        ),
        reverse=True,
    )
    return candidates


def extract_title_block_text(geometry: Optional[Dict[str, Any]]) -> str:
    """Extract text items in the narrow bottom-right CAD title block (right 35%, bottom 15%),
    prioritizing labeled or larger-font title text over border cross-references."""
    cands = extract_title_block_candidates(geometry)
    if cands:
        return "\n".join(c["text"] for c in cands)
    if not geometry:
        return ""
    text_items = geometry.get("text_items") or []
    if not text_items:
        return ""
    w = float(geometry.get("width") or 0.0)
    h = float(geometry.get("height") or 0.0)
    if w <= 0 or h <= 0:
        xs = [float(it[0]) for it in text_items] + [float(pt[0]) for seg in (geometry.get("segments") or []) for pt in seg]
        ys = [float(it[1]) for it in text_items] + [float(pt[1]) for seg in (geometry.get("segments") or []) for pt in seg]
        w = max(xs, default=0.0)
        h = max(ys, default=0.0)
    if w <= 0 or h <= 0:
        return ""
    return "\n".join(str(it[2]) for it in text_items if float(it[0]) >= 0.65 * w and float(it[1]) >= 0.85 * h)


def extract_module_and_sheet_code(
    text: str,
    fallback_name: str = "",
    geometry: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str]:
    """Identify primary module number and sheet code: bottom-right title block (by label/font/filename tie-break) first, then page lines, then filename."""
    # 1. Bottom-right title block region (preferred authoritative source)
    cands = extract_title_block_candidates(geometry, fallback_name=fallback_name)
    if cands:
        return cands[0]["mod_num"], cands[0]["sheet_code"]

    # 2. Explicit page header / drawing text lines
    lines = [l.strip() for l in (text or "").splitlines() if l.strip()]
    head_text = "\n".join(lines[:20])
    hit = _parse_code_tokens(head_text, allow_single_int=False)
    if hit:
        return hit

    # 3. Filename fallback
    hit_fn = _parse_code_tokens(fallback_name or "", allow_single_int=True)
    if hit_fn:
        return hit_fn

    return "0", fallback_name or "Sheet 1"


def run_hierarchical_segmentation_and_tracing(
    *,
    input_pages: List[Dict[str, Any]],
    output_wires: List[Dict[str, Any]] = (),
    output_components: List[Dict[str, Any]] = (),
    output_sheet_names: List[str] = (),
    findings: List[Dict[str, Any]] = (),
    overall_score: int = 100,
) -> Dict[str, Any]:
    """Execute the 4-stage hierarchical QC pipeline:
    1. Document Module-Level Segmentation (group N pages by module number)
    2. Page-Level Segmentation (zones, sheet codes, components per page)
    3. Functional Segmentation & Line-by-Line Electrical Path Tracing
    4. Cross-Validation vs Output SVG/JPG Package + Scoring ('Fine' vs 'Wrong')
    """
    from .symbols import classify_designator, detect_components_from_text_lines
    from .wirecodes import WireLabel, norm_colour, norm_size, norm_wire_no

    module_map: Dict[str, Dict[str, Any]] = {}
    page_segments: List[Dict[str, Any]] = []
    functional_map: Dict[str, Dict[str, Any]] = {}
    all_traced_lines: List[Dict[str, Any]] = []

    # Index findings by wire number / component / page for accurate line-level attribution
    finding_by_wire: Dict[str, List[Dict[str, Any]]] = {}
    for f in findings or []:
        haystack = " ".join([
            str(f.get("title") or ""),
            str(f.get("expected_value") or ""),
            str(f.get("detected_value") or ""),
            str(f.get("evidence_text") or ""),
        ]).upper()
        for tok in re.findall(r"\b[A-Z]?\d{1,4}[A-Z]?\b|\bF\d+\b|\bCR\d+\b|\bCA\d+[A-Z]?\b|\bCN-\d+\b", haystack):
            finding_by_wire.setdefault(tok, []).append(f)

    # Index output wires by normalized wire_no and sheet/colour/size
    out_by_wire_no: Dict[str, List[Dict[str, Any]]] = {}
    out_by_sig: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for ow in output_wires or []:
        wn = norm_wire_no(ow.get("wire_no"))
        if wn:
            out_by_wire_no.setdefault(wn, []).append(ow)
        oc = norm_colour(ow.get("colour")) or ""
        osize = norm_size(ow.get("size_mm2") or ow.get("size")) or ""
        if oc and osize:
            out_by_sig.setdefault((oc, osize), []).append(ow)

    # Track component occurrences across pages/modules for cross-sheet tracing
    comp_locations: Dict[str, List[str]] = {}
    raw_page_records: List[Dict[str, Any]] = []

    line_seq = 0
    for page in input_pages:
        pnum = int(page.get("page_number") or 1)
        pname = str(page.get("name") or f"Page {pnum}")
        fname_hint = str(page.get("filename_hint") or "")
        text_raw = str(page.get("text_raw") or "")
        lines = [l.strip() for l in text_raw.splitlines() if l.strip()]

        geom = page.get("geometry") or {}
        tb_fallback = f"{pname} {fname_hint}".strip() if fname_hint else pname
        mod_num, sheet_code = extract_module_and_sheet_code(text_raw, tb_fallback, geometry=geom)
        func_seg = classify_sheet_segment(sheet_code, text_raw)
        page_comps = detect_components_from_text_lines(lines, sheet_name=f"Page {pnum} ({sheet_code})")
        mod_title = derive_module_title(mod_num, sheet_code, func_seg, [pc.designator for pc in page_comps])

        # Identify matched output sheets by module/sheet code
        # Exact match on the parsed (module, sheet) identity -- never substring/prefix
        # ("2-" used to match "12-1.jpg", and module "1" matched "12-1").
        def _ident(code: str) -> str:
            return re.sub(r"[\s_]+", "", code or "").upper()
        matched_out = []
        for s_name in (output_sheet_names or []):
            o_mod_k, o_code_k = extract_module_and_sheet_code("", s_name)
            if o_mod_k == mod_num and _ident(o_code_k) == _ident(sheet_code):
                matched_out.append(s_name)

        # Track components on this page for cross-sheet tracing
        for pc in page_comps:
            comp_locations.setdefault(pc.designator.upper(), []).append(f"M{mod_num}/P{pnum} ({sheet_code})")

        geom_segs = geom.get("segments") or []
        geom_texts = geom.get("text_items") or []

        geom_node_coords: List[Tuple[float, float, str]] = []
        geom_net_points: Dict[int, List[Tuple[float, float]]] = {}
        geom_parent: List[int] = list(range(len(geom_segs)))

        def _gfind(i: int) -> int:
            while geom_parent[i] != i:
                geom_parent[i] = geom_parent[geom_parent[i]]
                i = geom_parent[i]
            return i

        if len(geom_segs) > 1:
            g_cells: Dict[Tuple[int, int], int] = {}
            for s_idx, (pa, pb) in enumerate(geom_segs):
                for pt in (pa, pb):
                    cx, cy = int(round(pt[0] / 6.0)), int(round(pt[1] / 6.0))
                    for dx in (-1, 0, 1):
                        for dy in (-1, 0, 1):
                            hit = g_cells.get((cx + dx, cy + dy))
                            if hit is not None:
                                ri, rj = _gfind(s_idx), _gfind(hit)
                                if ri != rj:
                                    geom_parent[ri] = rj
                    g_cells.setdefault((cx, cy), s_idx)
        for s_idx, (pa, pb) in enumerate(geom_segs):
            geom_net_points.setdefault(_gfind(s_idx), []).extend((pa, pb))

        if geom_texts:
            for item in geom_texts:
                gx, gy, gt = item[0], item[1], item[2]
                for gtok in re.split(r"[\s,;]+", gt):
                    gtok_c = gtok.strip()
                    if classify_designator(gtok_c):
                        geom_node_coords.append((float(gx), float(gy), gtok_c))

        def _seg_dist_sq(px: float, py: float, a: Tuple[float, float], b: Tuple[float, float]) -> float:
            vx, vy = b[0] - a[0], b[1] - a[1]
            wx, wy = px - a[0], py - a[1]
            lsq = vx * vx + vy * vy
            if lsq <= 1e-6:
                return wx * wx + wy * wy
            t = max(0.0, min(1.0, (wx * vx + wy * vy) / lsq))
            return (px - (a[0] + t * vx)) ** 2 + (py - (a[1] + t * vy)) ** 2

        used_geom_text_indices: set[int] = set()

        def _trace_geom_endpoints(line_txt: str, wire_no_tok: Optional[str]) -> Tuple[str, str, bool]:
            """Trace PDF wire endpoints strictly via connected drawing geometry; return 'unknown' if untraceable."""
            if not geom_node_coords or not geom_segs:
                return "unknown", "unknown", False

            candidate_idx = None
            for idx_g, item in enumerate(geom_texts):
                if idx_g in used_geom_text_indices:
                    continue
                gt = item[2]
                if gt == line_txt or line_txt in gt:
                    candidate_idx = idx_g
                    break
            if candidate_idx is None and wire_no_tok:
                for idx_g, item in enumerate(geom_texts):
                    if idx_g in used_geom_text_indices:
                        continue
                    gt = item[2]
                    if re.search(rf"\b{re.escape(wire_no_tok)}\b", gt):
                        candidate_idx = idx_g
                        break
            if candidate_idx is None:
                return "unknown", "unknown", False

            used_geom_text_indices.add(candidate_idx)
            wx, wy = float(geom_texts[candidate_idx][0]), float(geom_texts[candidate_idx][1])
            best_i = min(range(len(geom_segs)), key=lambda i: _seg_dist_sq(wx, wy, geom_segs[i][0], geom_segs[i][1]))
            if _seg_dist_sq(wx, wy, geom_segs[best_i][0], geom_segs[best_i][1]) > 1800.0:
                return "unknown", "unknown", False

            pts = geom_net_points.get(_gfind(best_i), [])
            if not pts:
                return "unknown", "unknown", False

            nd = []
            for nx, ny, nt in geom_node_coords:
                d2 = min((nx - px) ** 2 + (ny - py) ** 2 for px, py in pts)
                if d2 <= 3600.0:
                    nd.append((d2, nt))
            nd.sort(key=lambda item: item[0])
            uniq: List[str] = []
            for _, nt in nd:
                if nt not in uniq:
                    uniq.append(nt)
            if len(uniq) >= 2:
                return uniq[0], uniq[1], True
            if len(uniq) == 1:
                return uniq[0], "unknown", False
            return "unknown", "unknown", False

        page_wire_count = 0
        seen_page_wire_keys: set = set()
        for idx_l, l in enumerate(lines):
            lab = WireLabel.parse(l) or WireLabel.parse_oem_compact(l)
            if not lab:
                continue
            src_node, dst_node, is_traced = _trace_geom_endpoints(l, lab.wire_no)
            w_key = (lab.wire_no or "", lab.colour, lab.size or "", src_node, dst_node, idx_l if not is_traced else 0)
            if w_key in seen_page_wire_keys:
                continue
            seen_page_wire_keys.add(w_key)
            page_wire_count += 1
            line_seq += 1

            raw_page_records.append({
                "line_no": line_seq,
                "page": pnum,
                "sheet_code": sheet_code,
                "sheet_ident": (mod_num, _ident(sheet_code)),
                "matched_out": list(matched_out),
                "module_number": mod_num,
                "module_title": mod_title,
                "functional_segment": func_seg.value,
                "wire_no": lab.wire_no or f"W-P{pnum}-{page_wire_count}",
                "has_explicit_wire_no": bool(lab.wire_no),
                "colour": lab.colour,
                "size_mm2": lab.size,
                "from_node": f"{sheet_code}: {src_node}" if src_node != "unknown" else "unknown",
                "to_node": f"{sheet_code}: {dst_node}" if dst_node != "unknown" else "unknown",
                "src_raw": src_node,
                "dst_raw": dst_node,
                "is_traced": is_traced,
                "evidence": l,
            })

        # Ensure Module bucket exists
        if mod_num not in module_map:
            module_map[mod_num] = {
                "module_number": mod_num,
                "module_title": mod_title,
                "pages": [],
                "sheet_codes": [],
                "output_sheets": set(),
                "component_count": 0,
                "wire_count": 0,
                "confirmed_fine": 0,
                "wrong_count": 0,
                "score": 100,
                "status": "FINE",
            }
        m_entry = module_map[mod_num]
        m_entry["pages"].append(pnum)
        m_entry["sheet_codes"].append(sheet_code)
        m_entry["output_sheets"].update(matched_out)
        m_entry["component_count"] += len(page_comps)
        m_entry["wire_count"] += page_wire_count

        # Record Page-Level Segmentation
        page_segments.append({
            "page_number": pnum,
            "sheet_code": sheet_code,
            "module_number": mod_num,
            "functional_segment": func_seg.value,
            "component_count": len(page_comps),
            "wire_count": page_wire_count,
            "matched_output_sheets": matched_out[:5],
            "status": (
                "NO_OUTPUT_UPLOADED" if not output_sheet_names
                else "OUTPUT_SHEET_UNMATCHED" if not matched_out
                else "IMAGE_ONLY_NOT_VERIFIED" if not output_wires
                else "COMPARED"
            ),
        })

        # Record Functional Zone Segmentation
        f_key = func_seg.value
        if f_key not in functional_map:
            functional_map[f_key] = {
                "functional_segment": f_key,
                "modules": set(),
                "sheets": [],
                "components": set(),
                "wire_count": 0,
            }
        fm = functional_map[f_key]
        fm["modules"].add(f"Module {mod_num}")
        fm["sheets"].append(sheet_code)
        fm["components"].update(pc.designator for pc in page_comps[:40])
        fm["wire_count"] += page_wire_count

    # Register all Output SVG/JPG sheets across modules and functional zones
    for sname in output_sheet_names or []:
        o_mod, o_code = extract_module_and_sheet_code("", sname)
        o_seg = classify_sheet_segment(o_code, sname)
        o_title = derive_module_title(o_mod, o_code, o_seg)
        if o_mod not in module_map:
            module_map[o_mod] = {
                "module_number": o_mod,
                "module_title": o_title,
                "pages": [],
                "sheet_codes": [o_code],
                "output_sheets": {sname},
                "component_count": 0,
                "wire_count": 0,
                "confirmed_fine": 0,
                "wrong_count": 0,
                "score": 100,
                "status": "FINE",
            }
        else:
            module_map[o_mod]["output_sheets"].add(sname)
            if o_code not in module_map[o_mod]["sheet_codes"]:
                module_map[o_mod]["sheet_codes"].append(o_code)

        if o_seg.value not in functional_map:
            functional_map[o_seg.value] = {
                "functional_segment": o_seg.value,
                "modules": set(),
                "sheets": [],
                "components": set(),
                "wire_count": 0,
            }
        functional_map[o_seg.value]["modules"].add(f"Module {o_mod}")
        if o_code not in functional_map[o_seg.value]["sheets"]:
            functional_map[o_seg.value]["sheets"].append(o_code)

    for ow in output_wires or []:
        o_sh = str(ow.get("source") or ow.get("sheet") or "")
        if o_sh:
            o_mod, _ = extract_module_and_sheet_code("", o_sh)
            if o_mod in module_map and raw_page_records:
                module_map[o_mod]["wire_count"] += 1
                module_map[o_mod]["confirmed_fine"] += 1

    for oc in output_components or []:
        c_sh = str(oc.get("sheet") or "")
        c_mod, c_code = extract_module_and_sheet_code("", c_sh)
        if c_mod in module_map:
            module_map[c_mod]["component_count"] += 1
        c_seg = classify_sheet_segment(c_code, f"{oc.get('designator', '')} {oc.get('category', '')}")
        if c_seg.value in functional_map:
            functional_map[c_seg.value]["components"].add(str(oc.get("designator") or ""))

    # Also synthesize traced lines from Output SVGs if Input PDF was scanned/image-only
    if not raw_page_records and output_wires:
        for idx_ow, ow in enumerate(output_wires[:200], 1):
            sh = str(ow.get("source") or ow.get("sheet") or "Sheet 1")
            mod_num, sheet_code = extract_module_and_sheet_code("", sh)
            func_seg = classify_sheet_segment(sheet_code, sh)
            mod_title = derive_module_title(
                mod_num,
                sheet_code,
                func_seg,
                [str(ow.get("source_comp") or ow.get("dest_comp") or "")],
            )
            if mod_num not in module_map:
                module_map[mod_num] = {
                    "module_number": mod_num,
                    "module_title": mod_title,
                    "pages": [ow.get("page", 1)],
                    "sheet_codes": [sheet_code],
                    "output_sheets": {sh},
                    "component_count": 0,
                    "wire_count": 0,
                    "confirmed_fine": 0,
                    "wrong_count": 0,
                    "score": 100,
                    "status": "FINE",
                }
            module_map[mod_num]["wire_count"] += 1
            raw_page_records.append({
                "line_no": idx_ow,
                "page": ow.get("page", 1),
                "sheet_code": sheet_code,
                "module_number": mod_num,
                "module_title": mod_title,
                "functional_segment": func_seg.value,
                "wire_no": ow.get("wire_no") or f"W-{idx_ow}",
                "has_explicit_wire_no": bool(ow.get("wire_no")),
                "colour": ow.get("colour") or "",
                "size_mm2": ow.get("size_mm2") or ow.get("size") or "",
                "from_node": f"{sheet_code}: {ow.get('source_comp') or ow.get('source') or 'unknown'}",
                "to_node": f"{sheet_code}: {ow.get('dest_comp') or ow.get('destination') or 'unknown'}",
                "src_raw": str(ow.get("source_comp") or ow.get("source") or ""),
                "dst_raw": str(ow.get("dest_comp") or ow.get('destination') or ""),
                "evidence": ow.get("evidence_text") or ow.get("evidence") or "",
            })

    # Stage 3 & 4: Cross-Sheet Path Tracing + Line-by-Line Output Validation & Scoring
    has_output = bool(output_wires or output_sheet_names)
    confirmed_fine_count = 0
    wrong_count = 0
    unverified_count = 0
    cross_sheet_paths: List[Dict[str, Any]] = []
    seen_cross: set = set()
    seen_cross_nodes: set = set()

    for rec in raw_page_records[:250]:
        wn = norm_wire_no(rec["wire_no"]) if rec["has_explicit_wire_no"] else None
        col = norm_colour(rec["colour"]) or ""
        sz = norm_size(rec["size_mm2"]) or ""

        # Check cross-sheet component / node continuity
        cross_path = None
        for node_tok in (rec["src_raw"].upper(), rec["dst_raw"].upper()):
            if not node_tok or node_tok == "UNKNOWN":
                continue
            locs = sorted(set(comp_locations.get(node_tok, [])))
            if len(locs) >= 2:
                cross_path = f"{node_tok}: {' <-> '.join(locs[:4])}"
                if node_tok not in seen_cross_nodes:
                    seen_cross_nodes.add(node_tok)
                    seen_cross.add(cross_path)
                    cross_sheet_paths.append({
                        "node": node_tok,
                        "path": " -> ".join(locs[:5]),
                        "sheet_count": len(locs),
                        "status": "CROSS_SHEET_CONTINUOUS",
                    })
                break

        # Determine Line-by-Line Validation Verdict vs Findings & Output Package
        related_findings = []
        if wn and wn in finding_by_wire:
            related_findings.extend(finding_by_wire[wn])
        for tok in (rec["src_raw"].upper(), rec["dst_raw"].upper()):
            if tok in finding_by_wire:
                related_findings.extend(finding_by_wire[tok])

        crit_f = next((f for f in related_findings if f.get("severity") == "CRITICAL" or f.get("outcome") == "FAIL"), None)
        rev_f = next((f for f in related_findings if f.get("outcome") == "REVIEW"), None)

        out_match = None
        same_sheet_cands = []
        if wn and wn in out_by_wire_no:
            rec_ident = rec.get("sheet_ident")
            matched_sheets_set = set(rec.get("matched_out") or [])
            for hw in out_by_wire_no[wn]:
                hw_src = str(hw.get("source") or hw.get("sheet") or "")
                hw_mod, hw_code = extract_module_and_sheet_code("", hw_src)
                hw_ident = (hw_mod, re.sub(r"[\s_]+", "", hw_code or "").upper())
                if hw_src in matched_sheets_set or (rec_ident and hw_ident == rec_ident):
                    same_sheet_cands.append(hw)
            for hw in same_sheet_cands:
                hw_col = norm_colour(hw.get("colour")) or ""
                hw_sz = norm_size(str(hw.get("size_mm2") or hw.get("size") or "")) or ""
                if hw_col == col and hw_sz == sz:
                    out_match = hw
                    break

        same_sheet_colour_diff = None
        same_sheet_size_diff = None
        if not out_match and same_sheet_cands:
            for hw in same_sheet_cands:
                hw_col = norm_colour(hw.get("colour")) or ""
                hw_sz = norm_size(str(hw.get("size_mm2") or hw.get("size") or "")) or ""
                if hw_col != col:
                    same_sheet_colour_diff = hw_col
                    break
                if hw_sz != sz:
                    same_sheet_size_diff = hw_sz
                    break

        if crit_f:
            v_status = "WRONG_CRITICAL"
            verdict = f"WRONG: {crit_f.get('title')} — {crit_f.get('root_cause') or crit_f.get('reason')}"
            fix_hint = crit_f.get("remediation_required") or "Fix conductor / pin mismatch to match OEM."
            wrong_count += 1
            module_map[rec["module_number"]]["wrong_count"] += 1
            module_map[rec["module_number"]]["critical_count"] = module_map[rec["module_number"]].get("critical_count", 0) + 1
            module_map[rec["module_number"]]["score"] = max(40, module_map[rec["module_number"]]["score"] - 15)
        elif rev_f:
            v_status = "WRONG_REVIEW"
            verdict = f"ISSUE / REVIEW: {rev_f.get('title')} — {rev_f.get('reason')}"
            fix_hint = rev_f.get("remediation_required") or "Verify drafting/component designation."
            wrong_count += 1
            module_map[rec["module_number"]]["wrong_count"] += 1
            module_map[rec["module_number"]]["score"] = max(55, module_map[rec["module_number"]]["score"] - 7)
        elif same_sheet_colour_diff is not None:
            v_status = "WRONG_CRITICAL"
            verdict = f"WRONG: Colour Mismatch on Wire [{rec['wire_no']}]: Output {same_sheet_colour_diff or '?'} vs OEM {col or '?'}"
            fix_hint = f"Change output wire [{rec['wire_no']}] colour to match OEM specification ({col})."
            wrong_count += 1
            module_map[rec["module_number"]]["wrong_count"] += 1
            module_map[rec["module_number"]]["critical_count"] = module_map[rec["module_number"]].get("critical_count", 0) + 1
            module_map[rec["module_number"]]["score"] = max(40, module_map[rec["module_number"]]["score"] - 15)
        elif same_sheet_size_diff is not None:
            v_status = "WRONG_REVIEW"
            verdict = f"ISSUE / REVIEW: Gauge Mismatch on Wire [{rec['wire_no']}]: Output {same_sheet_size_diff or '?'}mm² vs OEM {sz or '?'}mm²"
            fix_hint = f"Update output wire [{rec['wire_no']}] gauge to match OEM specification ({sz}mm²)."
            wrong_count += 1
            module_map[rec["module_number"]]["wrong_count"] += 1
            module_map[rec["module_number"]]["score"] = max(55, module_map[rec["module_number"]]["score"] - 7)
        elif has_output and out_match:
            v_status = "CONFIRMED_FINE"
            out_sh = out_match.get("source") or out_match.get("sheet") or "Output SVG"
            verdict = f"FINE (CONFIRMED): Wire {rec['wire_no']} ({col} {sz or '?'}mm²) from {rec['from_node']} -> {rec['to_node']} matches Output [{out_sh}]."
            fix_hint = "None required — validated conforming."
            confirmed_fine_count += 1
            module_map[rec["module_number"]]["confirmed_fine"] += 1
        elif has_output and not output_wires:
            v_status = "UNVERIFIED_OUTPUT_NOT_READABLE"
            verdict = (f"NOT VERIFIED: output for {rec['sheet_code']} is image-only (no readable wire data); "
                       f"this input line was not compared.")
            fix_hint = "Provide the SVG for this sheet (or enable AI vision for JPG outputs)."
            unverified_count += 1
        elif has_output:
            v_status = "UNVERIFIED_INPUT_ONLY"
            verdict = f"NOT MATCHED IN OUTPUT SCOPE: Line extracted on {rec['sheet_code']}; verify corresponding sheet exists in uploaded Output."
            fix_hint = "Include matching sheet SVG/JPG in Output bundle or confirm optional attachment."
            unverified_count += 1
        else:
            v_status = "UNVERIFIED_INPUT_ONLY"
            verdict = f"UNVERIFIED (NO OUTPUT UPLOADED): Wire {rec['wire_no']} ({col} {sz or '?'}mm²) extracted on {rec['sheet_code']} ({rec['from_node']} -> {rec['to_node']})."
            fix_hint = "Upload Output SVG/JPG bundle to validate this wire connection."
            unverified_count += 1

        all_traced_lines.append({
            "line_no": rec["line_no"],
            "module_number": rec["module_number"],
            "sheet_code": rec["sheet_code"],
            "page": rec["page"],
            "functional_segment": rec["functional_segment"],
            "wire_no": rec["wire_no"],
            "colour": col,
            "size_mm2": sz,
            "from_node": rec["from_node"],
            "to_node": rec["to_node"],
            "is_traced": rec.get("is_traced", rec["from_node"] != "unknown" and rec["to_node"] != "unknown"),
            "cross_sheet_path": cross_path,
            "validation_status": v_status,
            "verdict": verdict,
            "remediation": fix_hint,
            "evidence": rec["evidence"],
        })

    # Include finding-linked discrepancies not already covered by input lines (e.g. Output SVG font/syntax/missing findings)
    covered_titles = {l["verdict"] for l in all_traced_lines}
    for idx_f, f in enumerate(findings or [], 1):
        ftitle = str(f.get("title") or "")
        if any(ftitle and ftitle in v for v in covered_titles):
            continue
        f_sheet = str(f.get("node_reference_redraw") or f.get("location") or f"Page {f.get('page_number', 1)}")
        f_mod, f_code = extract_module_and_sheet_code("", f_sheet)
        f_seg = classify_sheet_segment(f_code, ftitle)
        is_crit = f.get("severity") == "CRITICAL" or f.get("outcome") == "FAIL"
        wrong_count += 1
        if f_mod in module_map:
            module_map[f_mod]["wrong_count"] += 1
            if is_crit:
                module_map[f_mod]["critical_count"] = module_map[f_mod].get("critical_count", 0) + 1
            module_map[f_mod]["score"] = max(40, module_map[f_mod]["score"] - (15 if is_crit else 7))
        all_traced_lines.insert(0, {
            "line_no": idx_f,
            "module_number": f_mod,
            "sheet_code": f_code,
            "page": f.get("page_number") or 1,
            "functional_segment": f_seg.value,
            "wire_no": str(f.get("rule_id") or f.get("code") or "FINDING"),
            "colour": "",
            "size_mm2": "",
            "from_node": str(f.get("node_reference_oem") or f.get("expected_value") or "OEM Input"),
            "to_node": str(f.get("node_reference_redraw") or f.get("detected_value") or "Output Redraw"),
            "cross_sheet_path": None,
            "validation_status": "WRONG_CRITICAL" if is_crit else "WRONG_REVIEW",
            "verdict": f"WRONG: {ftitle} — {f.get('root_cause') or f.get('reason')}",
            "remediation": f.get("remediation_required") or "Align Output sheet with Input OEM specification.",
            "evidence": str(f.get("evidence_text") or ftitle),
        })

    # Also include multi-sheet component designators present on >=2 sheets/pages
    for node_tok, raw_locs in comp_locations.items():
        if node_tok in seen_cross_nodes:
            continue
        locs = sorted(set(raw_locs))
        if len(locs) >= 2:
            seen_cross_nodes.add(node_tok)
            cross_sheet_paths.append({
                "node": node_tok,
                "path": " -> ".join(locs[:5]),
                "sheet_count": len(locs),
                "status": "CROSS_SHEET_CONTINUOUS",
            })

    # Re-index line numbers sequentially
    for i_ln, ln in enumerate(all_traced_lines, 1):
        ln["line_no"] = i_ln

    # Finalize Module summary list sorted numerically
    module_segments = []
    for m_num in sorted(module_map.keys(), key=lambda x: (int(x) if x.isdigit() else 999, x)):
        m = module_map[m_num]
        if m["wrong_count"] > 0:
            has_crit = m.get("critical_count", 0) > 0
            m["status"] = "CRITICAL_FAIL" if (has_crit and m["score"] < 70) else "ISSUES_FOUND"
        elif m["confirmed_fine"] > 0:
            m["status"] = "FINE"
        else:
            m["status"] = "UNVERIFIED"
        module_segments.append({
            "module_number": m["module_number"],
            "module_title": m["module_title"],
            "pages": sorted(set(m["pages"])),
            "sheet_codes": list(dict.fromkeys(m["sheet_codes"])),
            "output_sheets": sorted(m["output_sheets"]),
            "component_count": m["component_count"],
            "wire_count": m["wire_count"],
            "confirmed_fine": m["confirmed_fine"],
            "wrong_count": m["wrong_count"],
            "score": m["score"],
            "status": m["status"],
        })

    functional_segments = [
        {
            "functional_segment": fm["functional_segment"],
            "modules": sorted(fm["modules"]),
            "sheets": list(dict.fromkeys(fm["sheets"])),
            "components": sorted(fm["components"])[:40],
            "wire_count": fm["wire_count"],
        }
        for fm in functional_map.values()
    ]

    total_traced = len(all_traced_lines)
    has_unreadable_output = bool(output_sheet_names and not output_wires)
    validation_summary = {
        "total_modules": len(module_segments),
        "total_pages_segmented": len(page_segments),
        "total_functional_zones": len(functional_segments),
        "total_lines_traced": total_traced,
        "confirmed_fine_count": confirmed_fine_count,
        "wrong_count": wrong_count,
        "unverified_count": unverified_count,
        "cross_sheet_paths_count": len(cross_sheet_paths),
        "overall_score": 0 if has_unreadable_output else overall_score,
        "not_verified": has_unreadable_output,
        "verdict_banner": (
            "OUTPUT IMAGE-ONLY — NOT VERIFIED (no readable wire data in output; add SVGs or enable AI vision)"
            if has_unreadable_output
            else (
                f"ALL CLEAR ({confirmed_fine_count}/{total_traced} wiring lines confirmed FINE)"
                if has_output and wrong_count == 0 and len(findings or []) == 0 and confirmed_fine_count > 0
                else (
                    "INPUT EXTRACTED ONLY — Upload Output SVG/JPG package to validate"
                    if not has_output and wrong_count == 0 and len(findings or []) == 0
                    else f"{max(wrong_count, len(findings or []))} ISSUES DETECTED across {len(module_segments)} modules ({confirmed_fine_count} lines confirmed FINE)"
                )
            )
        ),
    }

    return {
        "module_segments": module_segments,
        "page_segments": page_segments,
        "functional_segments": functional_segments,
        "cross_sheet_paths": cross_sheet_paths[:50],
        "line_by_line_validation": all_traced_lines,
        "validation_summary": validation_summary,
    }


