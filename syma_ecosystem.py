import csv
import html
import json
import re
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional


def find_marketplace_dir(configured_dir: str = "") -> Optional[Path]:
    """Localiza a pasta 'Marketplace cadastro' do ecossistema Syma."""
    candidates = []
    if configured_dir and str(configured_dir).strip():
        candidates.append(Path(str(configured_dir).strip()))
    base = Path(__file__).resolve().parent
    candidates.append(base.parent / "Marketplace cadastro")
    candidates.append(Path(r"C:\Users\Master\Documents\ChatGPT\Marketplace cadastro"))
    for c in candidates:
        if c.exists() and c.is_dir():
            return c
    return None


def load_local_catalog(marketplace_dir: Optional[Path]) -> Dict[str, Any]:
    """
    Carrega o catálogo Shopify local priorizando extensao/catalogo-inicial.csv (11 colunas)
    com fallback para Catalogo-Shopify-completo.csv (7 colunas).
    Preserva zeros à esquerda no SKU e sinaliza SKUs duplicados/ambíguos.
    """
    empty = {"loaded": False, "source": "", "by_sku": {}, "total_rows": 0, "unique_skus": 0, "duplicate_skus": 0}
    if not marketplace_dir:
        return empty

    candidates = [
        marketplace_dir / "extensao" / "catalogo-inicial.csv",
        marketplace_dir / "Catalogo-Shopify-completo.csv",
    ]
    csv_path = next((p for p in candidates if p.exists() and p.is_file()), None)
    if not csv_path:
        return empty

    by_sku: Dict[str, List[Dict[str, str]]] = {}
    total_rows = 0
    try:
        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                total_rows += 1
                sku = str(row.get("Variant SKU") or "").strip()
                if not sku:
                    continue
                rec = {
                    "sku": sku,
                    "handle": str(row.get("Handle") or "").strip(),
                    "title": str(row.get("Title") or "").strip(),
                    "option1": str(row.get("Option1 Value") or "").strip(),
                    "option2": str(row.get("Option2 Value") or "").strip(),
                    "option3": str(row.get("Option3 Value") or "").strip(),
                    "barcode": str(row.get("Variant Barcodes") or "").strip(),
                    "vendor": str(row.get("Vendor") or "").strip(),
                    "description": str(row.get("Description") or "").strip(),
                    "image_src": str(row.get("Image Src") or "").strip(),
                    "variant_image": str(row.get("Variant Image") or "").strip(),
                }
                by_sku.setdefault(sku, []).append(rec)
    except Exception:
        return empty

    dup_skus = sum(1 for rows in by_sku.values() if len(rows) > 1)
    return {
        "loaded": True,
        "source": str(csv_path),
        "by_sku": by_sku,
        "total_rows": total_rows,
        "unique_skus": len(by_sku),
        "duplicate_skus": dup_skus,
    }


def lookup_sku_in_catalog(catalog: Optional[Dict[str, Any]], sku: str) -> Dict[str, Any]:
    """
    Consulta um SKU no catálogo local carregado.
    Nunca escolhe silenciosamente quando há mais de um registro para o mesmo SKU.
    """
    if not catalog or not catalog.get("loaded"):
        return {"found": False, "ambiguous": False, "records": [], "handle": ""}

    sku_clean = str(sku or "").strip()
    rows = catalog.get("by_sku", {}).get(sku_clean, [])
    if not rows:
        return {"found": False, "ambiguous": False, "records": [], "handle": ""}

    if len(rows) > 1:
        handles = list(dict.fromkeys(r["handle"] for r in rows if r.get("handle")))
        return {
            "found": True,
            "ambiguous": True,
            "records": rows,
            "handles": handles,
            "handle": "",
        }

    return {
        "found": True,
        "ambiguous": False,
        "records": rows,
        "handles": [rows[0]["handle"]] if rows[0].get("handle") else [],
        "handle": rows[0].get("handle", ""),
    }


def parse_grupo_texto(text: str) -> List[Dict[str, Any]]:
    """Faz o parse de um arquivo grupo-*.txt no padrão do Painel de anúncios."""
    source = str(text or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not source:
        return []

    headings = list(re.finditer(r"^SKU[ \t]+([^\s]+)[ \t]*$", source, flags=re.M))
    if not headings:
        return []

    marker_re = re.compile(
        r"^(TÍTULO|DESCRIÇÃO RESUMIDA|DESCRIÇÃO LONGA|ESPECIFICAÇÕES TÉCNICAS|OBS(?: DO GEMINI)?)[ \t]*$",
        flags=re.M,
    )
    expected = ["TÍTULO", "DESCRIÇÃO RESUMIDA", "DESCRIÇÃO LONGA", "ESPECIFICAÇÕES TÉCNICAS"]

    ads: List[Dict[str, Any]] = []
    for idx, h in enumerate(headings):
        sku = h.group(1).strip()
        end_pos = headings[idx + 1].start() if idx + 1 < len(headings) else len(source)
        block = source[h.end() : end_pos]
        matches = list(marker_re.finditer(block))
        if len(matches) < 4:
            continue
        names = [m.group(1) for m in matches[:4]]
        if names != expected:
            continue

        values = []
        for i in range(4):
            v_start = matches[i].end()
            v_end = matches[i + 1].start() if i + 1 < len(matches) else len(block)
            values.append(block[v_start:v_end].strip())

        obs_raw = ""
        if len(matches) >= 5:
            obs_raw = block[matches[4].end() :].strip()

        ads.append(
            {
                "sku": sku,
                "title": values[0],
                "short_desc": values[1],
                "long_desc": values[2],
                "specs": values[3],
                "obs": obs_raw,
            }
        )
    return ads


def list_painel_lotes(marketplace_dir: Optional[Path]) -> List[Dict[str, Any]]:
    """Lista lotes disponíveis em 'Lotes de anúncios/' ordenados do mais recente ao mais antigo."""
    if not marketplace_dir:
        return []
    lotes_dir = marketplace_dir / "Lotes de anúncios"
    if not lotes_dir.exists() or not lotes_dir.is_dir():
        return []

    out = []
    for p in sorted(lotes_dir.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
        if not p.is_dir():
            continue
        grupos = sorted(p.glob("grupo-*.txt"))
        pedido_file = p / "pedido.json"
        if not grupos and not pedido_file.exists():
            continue
        skus_count = 0
        if pedido_file.exists():
            try:
                pj = json.loads(pedido_file.read_text(encoding="utf-8"))
                skus_count = int(pj.get("total") or 0)
            except Exception:
                skus_count = 0
        if not skus_count and grupos:
            for g in grupos:
                try:
                    skus_count += len(parse_grupo_texto(g.read_text(encoding="utf-8")))
                except Exception:
                    pass
        receipts_count = len(list(p.glob("intersig-*.json")))
        out.append(
            {
                "id": p.name,
                "grupos": len(grupos),
                "skus_count": skus_count,
                "receipts_count": receipts_count,
            }
        )
    return out


def load_painel_lote(marketplace_dir: Optional[Path], lote_id: str) -> Dict[str, Any]:
    """Carrega todos os anúncios aprovados (grupo-*.txt), pedido.json e recibos intersig-*.json de um lote."""
    if not marketplace_dir or not lote_id:
        return {"found": False, "skus": [], "ads_by_sku": {}, "receipts_by_sku": {}}

    safe_id = Path(lote_id).name
    lote_dir = marketplace_dir / "Lotes de anúncios" / safe_id
    if not lote_dir.exists() or not lote_dir.is_dir():
        return {"found": False, "skus": [], "ads_by_sku": {}, "receipts_by_sku": {}}

    ads_by_sku: Dict[str, Dict[str, Any]] = {}
    skus: List[str] = []

    for g in sorted(lote_dir.glob("grupo-*.txt")):
        try:
            parsed = parse_grupo_texto(g.read_text(encoding="utf-8"))
            for ad in parsed:
                s = ad["sku"]
                ad["source_file"] = g.name
                ads_by_sku[s] = ad
                if s not in skus:
                    skus.append(s)
        except Exception:
            pass

    pedido_file = lote_dir / "pedido.json"
    if not skus and pedido_file.exists():
        try:
            pj = json.loads(pedido_file.read_text(encoding="utf-8"))
            for grp in pj.get("groups", []):
                for rec in grp.get("records", []):
                    s = str(rec.get("sku") or "").strip()
                    if s and s not in skus:
                        skus.append(s)
        except Exception:
            pass

    receipts_by_sku: Dict[str, Dict[str, Any]] = {}
    for rf in lote_dir.glob("intersig-*.json"):
        try:
            data = json.loads(rf.read_text(encoding="utf-8"))
            r_sku = str(data.get("sku") or rf.stem.replace("intersig-", "")).strip()
            if r_sku:
                receipts_by_sku[r_sku] = {
                    "file": rf.name,
                    "timestamp": data.get("timestamp") or data.get("updatedAt") or "",
                    "status": data.get("status") or "registrado",
                }
        except Exception:
            pass

    return {
        "found": True,
        "id": safe_id,
        "skus": skus,
        "ads_by_sku": ads_by_sku,
        "receipts_by_sku": receipts_by_sku,
    }


def _norm_compare_text(raw: str) -> str:
    """Normaliza HTML/espaços/acentos para comparação justa entre Painel e vitrine."""
    if not raw:
        return ""
    txt = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw, flags=re.I | re.S)
    txt = re.sub(r"<br\s*/?>", " ", txt, flags=re.I)
    txt = re.sub(r"</?[a-zA-Z][^>]*>", " ", txt)
    txt = html.unescape(txt)
    txt = unicodedata.normalize("NFKC", txt)
    txt = re.sub(r"\s+", " ", txt).strip().lower()
    return txt


def diff_painel_vs_vitrine(painel_ad: Optional[Dict[str, Any]], product: Dict[str, Any]) -> Dict[str, Any]:
    """
    Compara os 4 campos aprovados no Painel de anúncios contra o que foi publicado na vitrine.
    Executa localmente com 0 tokens.
    """
    if not painel_ad:
        return {"has_painel": False, "all_match": False, "diffs": []}

    checks = [
        ("TÍTULO", painel_ad.get("title", ""), product.get("base_title") or product.get("title", "")),
        ("DESCRIÇÃO RESUMIDA", painel_ad.get("short_desc", ""), product.get("short_desc", "")),
        ("DESCRIÇÃO LONGA", painel_ad.get("long_desc", ""), product.get("desc_text", "")),
        ("ESPECIFICAÇÕES TÉCNICAS", painel_ad.get("specs", ""), product.get("specs_text", "")),
    ]

    diffs = []
    all_match = True
    for field_name, expected_raw, actual_raw in checks:
        exp_norm = _norm_compare_text(expected_raw)
        act_norm = _norm_compare_text(actual_raw)

        if not act_norm and exp_norm:
            if field_name == "ESPECIFICAÇÕES TÉCNICAS" and product.get("has_specs_tab"):
                # Aba existe no site, mas o coletor não capturou o texto — não acusar divergência falsa
                status = "unreadable_on_site"
            else:
                status = "missing_on_site"
                all_match = False
        elif exp_norm == act_norm:
            status = "ok"
        elif field_name == "ESPECIFICAÇÕES TÉCNICAS" and exp_norm:
            # A vitrine às vezes omite o prefixo "Especificações técnicas:" no corpo da aba
            exp_no_hdr = re.sub(r"^especificacoes tecnicas:\s*", "", exp_norm.replace("ç", "c").replace("õ", "o").replace("é", "e"))
            act_clean = act_norm.replace("ç", "c").replace("õ", "o").replace("é", "e")
            if exp_no_hdr == act_clean or exp_no_hdr in act_clean:
                status = "ok"
            else:
                status = "divergent"
                all_match = False
        else:
            status = "divergent"
            all_match = False

        diffs.append(
            {
                "field": field_name,
                "status": status,
                "expected_preview": re.sub(r"</?[a-zA-Z][^>]*>", " ", expected_raw).strip()[:180],
                "actual_preview": re.sub(r"</?[a-zA-Z][^>]*>", " ", actual_raw).strip()[:180],
            }
        )

    return {
        "has_painel": True,
        "source_file": painel_ad.get("source_file", ""),
        "all_match": all_match,
        "diffs": diffs,
    }
