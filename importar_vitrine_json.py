import hashlib
import json
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

from catalog_auditor import _recompute_statuses, audit_catalog_rules, recompute_combined_status
from image_auditor import download_and_audit_images

CACHE_DIR = BASE_DIR / "cache_images"
BATCHES_DIR = BASE_DIR / "lotes_salvos"
RESULTS_FILE = BASE_DIR / "ultimo_lote.json"

CACHE_DIR.mkdir(parents=True, exist_ok=True)
BATCHES_DIR.mkdir(parents=True, exist_ok=True)


def _atomic_write_text(path: Path, text: str):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _compute_content_signature(prod: dict, images: list) -> str:
    payload = {
        "handle": prod.get("handle", ""),
        "title": prod.get("base_title") or prod.get("title", ""),
        "variant_title": prod.get("variant_title", ""),
        "vendor": prod.get("vendor", ""),
        "barcode": prod.get("barcode", ""),
        "price": prod.get("price", ""),
        "compare_at_price": prod.get("compare_at_price", ""),
        "short_desc": prod.get("short_desc", ""),
        "desc_text": prod.get("desc_text", ""),
        "specs_text": prod.get("specs_text", ""),
        "images": [(im.get("url", ""), im.get("md5", "")) for im in (images or [])],
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _check_cross_sku_duplicates(store: dict):
    md5_map = {}
    for sku, it in store.items():
        if not it or not it.get("found"):
            continue
        for im in it.get("images", []):
            md5 = im.get("md5")
            if md5:
                md5_map.setdefault(md5, []).append(f"SKU {sku} (#{im['index']})")

    for sku, it in store.items():
        if not it or not it.get("found"):
            continue
        imgs = it.get("images", [])
        added = False
        for im in imgs:
            md5 = im.get("md5")
            if md5 and len(md5_map.get(md5, [])) > 1:
                others = [x for x in md5_map[md5] if not x.startswith(f"SKU {sku} ")]
                if others:
                    im["issues"].append(
                        {
                            "severity": "warning",
                            "msg": f"Mesma foto usada em outro produto carregado: {', '.join(others[:3])}.",
                        }
                    )
                    added = True
            if im.get("download_failed"):
                im["status"] = "INCONCLUSIVO"
            else:
                sevs = [x["severity"] for x in im.get("issues", [])]
                im["status"] = "ERRO" if "critical" in sevs else ("ATENÇÃO" if "warning" in sevs else "OK")
        if added:
            aud = it.get("audit", {})
            it["audit"] = _recompute_statuses(
                aud.get("catalog_issues", []),
                aud.get("image_summary_issues", []),
                imgs,
                aud.get("actions", []),
            )
            it["audit"]["final_status"] = recompute_combined_status(it["audit"]["overall_status"], it.get("ai"))


def find_input_json() -> Path:
    if len(sys.argv) > 1:
        p = Path(sys.argv[1]).expanduser()
        if p.exists():
            return p
        raise FileNotFoundError(f"Arquivo nao encontrado: {p}")

    candidates = [
        BASE_DIR / "auditoria_49_skus_vitrine.json",
        Path.home() / "Downloads" / "auditoria_49_skus_vitrine.json",
    ]
    for c in candidates:
        if c.exists():
            return c
    raise FileNotFoundError(
        "Coloque 'auditoria_49_skus_vitrine.json' na pasta do Auditor Syma ou em Downloads, "
        "ou execute: python importar_vitrine_json.py caminho\\para\\arquivo.json"
    )


def _strip_cdn_size_params(url: str) -> str:
    if not url or ("cdn/shop/" not in url and "cdn.shopify.com" not in url):
        return url
    import urllib.parse as _up
    parts = _up.urlsplit(url)
    if not parts.query:
        return url
    kept = [(k, v) for k, v in _up.parse_qsl(parts.query, keep_blank_values=True) if k.lower() not in ("width", "height", "crop")]
    return _up.urlunsplit((parts.scheme, parts.netloc, parts.path, _up.urlencode(kept), parts.fragment))


def build_product_record(sku: str, raw: dict) -> dict:
    imgs = []
    for idx, im in enumerate(raw.get("images") or [], 1):
        imgs.append(
            {
                "index": im.get("index", idx),
                "src": _strip_cdn_size_params(im.get("src", "")),
                "width": im.get("width"),
                "height": im.get("height"),
                "alt": im.get("alt"),
                "variant_scope": im.get("variant_scope", "single"),
            }
        )

    title = raw.get("title") or raw.get("shopify_title") or ""
    return {
        "sku": sku,
        "found": bool(raw.get("found", True)),
        "fetch_status": "ok" if raw.get("page_status", 200) == 200 else "partial_page",
        "page_fetch_error": "" if raw.get("page_status", 200) == 200 else f"HTTP {raw.get('page_status')}",
        "csv_ambiguous": False,
        "csv_records": [],
        "product_id": raw.get("product_id"),
        "handle": raw.get("handle", ""),
        "url": raw.get("url", ""),
        "title": title,
        "base_title": title,
        "variant_title": raw.get("variant_title", ""),
        "variants_count": int(raw.get("variants_count") or 1),
        "shopify_title": raw.get("shopify_title", title),
        "vendor": raw.get("vendor", ""),
        "product_type": raw.get("product_type", ""),
        "tags": raw.get("tags") or [],
        "barcode": str(raw.get("barcode") or "").strip(),
        "price": str(raw.get("price") or ""),
        "compare_at_price": str(raw.get("compare_at_price") or ""),
        "weight_grams": raw.get("weight_grams"),
        "in_stock": bool(raw.get("in_stock", True)),
        "short_desc": raw.get("short_desc", ""),
        "desc_text": raw.get("desc_text", ""),
        "specs_text": raw.get("specs_text", ""),
        "body_text": raw.get("body_text", ""),
        "has_specs_tab": bool(raw.get("has_specs_tab", False)),
        "has_brand_link": bool(raw.get("has_brand_link", False)),
        "json_ld_category": "",
        "json_ld_breadcrumbs": raw.get("json_ld_breadcrumbs") or [],
        "translation_missing": [],
        "images": imgs,
    }


def main():
    json_path = find_input_json()
    print(f"Lendo dados ao vivo de: {json_path}")
    raw_data = json.loads(json_path.read_text(encoding="utf-8"))

    store = {}
    skus = list(raw_data.keys())
    total = len(skus)
    print(f"Importando {total} SKUs e baixando fotos direto da cdn.shopify.com (sem HTTP 429)...")

    for i, sku in enumerate(skus, 1):
        rec = raw_data[sku]
        if not rec.get("found"):
            print(f"[{i}/{total}] SKU {sku}: nao encontrado no JSON (pulando)")
            continue

        prod = build_product_record(sku, rec)
        imgs_meta = prod.get("images") or []
        print(f"[{i}/{total}] SKU {sku} — {prod['title'][:52]} ({len(imgs_meta)} foto(s))...", end=" ", flush=True)

        images = download_and_audit_images(sku, imgs_meta, CACHE_DIR, force_refresh=False)
        audit = audit_catalog_rules(prod, images)
        audit["final_status"] = recompute_combined_status(audit["overall_status"], None)
        sig = _compute_content_signature(prod, images)

        store[sku] = {
            "sku": sku,
            "found": True,
            "fetch_status": prod["fetch_status"],
            "content_signature": sig,
            "reviewed": False,
            "review_invalidated": False,
            "ai_stale": False,
            "previous_ai": None,
            "history": [],
            "painel_diff": {"has_painel": False, "all_match": False, "diffs": []},
            "intersig_receipt": None,
            "product": prod,
            "images": images,
            "audit": audit,
            "ai": None,
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        print(f"OK | Fotos: {audit['image_status']} | Cadastro: {audit['catalog_status']}")

    print("\nVerificando fotos duplicadas entre SKUs...")
    _check_cross_sku_duplicates(store)
    serialized = json.dumps(store, indent=2, ensure_ascii=False)
    _atomic_write_text(RESULTS_FILE, serialized)

    batch_name = f"Lote_{len(store)}_SKUs_Vitrine"
    batch_path = BATCHES_DIR / f"{batch_name}.json"
    _atomic_write_text(batch_path, serialized)

    img_crit = sum(1 for it in store.values() if it["audit"]["image_status"] == "ERRO CRÍTICO")
    img_warn = sum(1 for it in store.values() if it["audit"]["image_status"] == "ATENÇÃO")
    img_ok = sum(1 for it in store.values() if it["audit"]["image_status"] == "APROVADO")

    print("=" * 68)
    print(f"CONCLUIDO! {len(store)} SKUs carregados no Auditor Syma.")
    print(f"Fotos (triagem tecnica 0 tokens): {img_crit} critico(s) | {img_warn} atencao | {img_ok} aprovado(s)")
    print(f"Salvo em ultimo_lote.json e em lotes_salvos/{batch_name}.json")
    print("Agora abra o 'iniciar_auditor.bat' para ver todas as fotos e rodar 'IA: So Fotos' ou 'IA: Completa'.")
    print("=" * 68)


if __name__ == "__main__":
    main()