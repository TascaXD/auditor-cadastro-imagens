import html
import http.cookiejar
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from syma_ecosystem import lookup_sku_in_catalog

# Prefer IPv4 on Windows to avoid 21s IPv6 connect stalls on Shopify/Cloudflare
_ORIG_GETADDRINFO = socket.getaddrinfo


def _prefer_ipv4_getaddrinfo(*args, **kwargs):
    res = _ORIG_GETADDRINFO(*args, **kwargs)
    v4 = [r for r in res if r[0] == socket.AF_INET]
    return v4 if v4 else res


socket.getaddrinfo = _prefer_ipv4_getaddrinfo

BASE_URL = "https://www.syma.com.br"
USER_AGENT = "Mozilla/5.0"

_RATE_LOCK = threading.Lock()
_LAST_REQ_TS = 0.0
_MIN_INTERVAL = 0.30
_HANDLE_CACHE_FILE = Path(__file__).resolve().parent / "sku_handle_cache.json"


def _load_handle_cache() -> Dict[str, str]:
    if _HANDLE_CACHE_FILE.exists():
        try:
            return json.loads(_HANDLE_CACHE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def _save_handle_cache(cache: Dict[str, str]):
    try:
        _HANDLE_CACHE_FILE.write_text(json.dumps(cache, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _http_get(url: str, timeout: int = 15, retries: int = 3) -> str:
    global _LAST_REQ_TS
    last_exc = None
    for attempt in range(retries):
        with _RATE_LOCK:
            now = time.monotonic()
            wait = _MIN_INTERVAL - (now - _LAST_REQ_TS)
            if wait > 0:
                time.sleep(wait)
            _LAST_REQ_TS = time.monotonic()

        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                charset = resp.headers.get_content_charset() or "utf-8"
                return resp.read().decode(charset, errors="replace")
        except urllib.error.HTTPError as e:
            last_exc = e
            if e.code in (429, 500, 502, 503, 504):
                delay = 2.0 * (attempt + 1)
                time.sleep(delay)
                continue
            raise
        except urllib.error.URLError as e:
            last_exc = e
            if isinstance(getattr(e, "reason", None), socket.gaierror):
                raise
            time.sleep(1.0 * (attempt + 1))
        except Exception as e:
            last_exc = e
            time.sleep(1.0 * (attempt + 1))
    raise last_exc if last_exc else RuntimeError(f"Falha ao acessar {url}")


def _strip_html(raw_html: str) -> str:
    if not raw_html:
        return ""
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw_html, flags=re.I | re.S)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</(p|div|li|tr|h[1-6])>", "\n", text, flags=re.I)
    text = re.sub(r"<li[^>]*>", "- ", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    lines = [ln for ln in lines if ln]
    return "\n".join(lines)


class _ElementExtractor(HTMLParser):
    """Lightweight HTML parser to extract short desc, tabs, H1, brand link, and JSON-LD."""

    VOID_TAGS = {
        "area", "base", "br", "col", "embed", "hr", "img",
        "input", "link", "meta", "param", "source", "track", "wbr",
    }

    def __init__(self):
        super().__init__()
        self.json_ld_blocks: List[str] = []
        self._in_json_ld = False
        self._json_buf: List[str] = []

        self.h1_text = ""
        self._in_h1 = False
        self._h1_buf: List[str] = []

        self.short_desc = ""
        self._capture_stack: List[Dict[str, Any]] = []
        self.has_brand_link = False
        self.tab_buttons: List[str] = []
        self.tab_panels: List[Dict[str, str]] = []
        self._current_tab_btn = False
        self._tab_btn_buf: List[str] = []

    def _append_to_buffers(self, txt: str):
        for item in self._capture_stack:
            item["buf"].append(txt)

    def handle_starttag(self, tag: str, attrs: List[tuple]):
        tag_low = tag.lower()
        attr_map = dict(attrs)
        cls = attr_map.get("class", "") or ""
        el_id = attr_map.get("id", "") or ""

        if tag_low == "script" and (attr_map.get("type", "") or "").lower() == "application/ld+json":
            self._in_json_ld = True
            self._json_buf = []

        if tag_low == "h1" and not self.h1_text:
            self._in_h1 = True
            self._h1_buf = []

        if "product-page__brand-link" in cls:
            self.has_brand_link = True

        # Capture short description block
        if "product-page__short-desc" in cls:
            self._capture_stack.append({"kind": "short_desc", "depth": 1, "buf": []})
        elif any(k in cls for k in ("product-tabs__panel", "product-page__tab-panel", "tab-panel")) or (
            attr_map.get("role") == "tabpanel"
        ):
            self._capture_stack.append(
                {
                    "kind": "tabpanel",
                    "id": el_id,
                    "cls": cls,
                    "aria": attr_map.get("aria-labelledby", ""),
                    "depth": 1,
                    "buf": [],
                }
            )
        elif tag_low not in self.VOID_TAGS:
            for item in self._capture_stack:
                item["depth"] += 1

        if tag_low == "br":
            self._append_to_buffers("\n")

        if (attr_map.get("role") == "tab") or ("product-tabs__btn" in cls) or ("tab-btn" in cls):
            self._current_tab_btn = True
            self._tab_btn_buf = []

    def handle_startendtag(self, tag: str, attrs: List[tuple]):
        tag_low = tag.lower()
        if tag_low == "br":
            self._append_to_buffers("\n")

    def handle_endtag(self, tag: str):
        tag_low = tag.lower()
        if tag_low in self.VOID_TAGS:
            return
        if tag == "script" and self._in_json_ld:
            self._in_json_ld = False
            self.json_ld_blocks.append("".join(self._json_buf).strip())

        if tag == "h1" and self._in_h1:
            self._in_h1 = False
            self.h1_text = re.sub(r"\s+", " ", "".join(self._h1_buf)).strip()

        if self._current_tab_btn and tag in ("button", "a", "li", "span"):
            txt = re.sub(r"\s+", " ", "".join(self._tab_btn_buf)).strip()
            if txt:
                self.tab_buttons.append(txt)
            self._current_tab_btn = False

        remaining = []
        for item in self._capture_stack:
            item["depth"] -= 1
            if item["depth"] <= 0:
                text = _strip_html("".join(item["buf"]))
                if item["kind"] == "short_desc":
                    self.short_desc = text
                elif item["kind"] == "tabpanel":
                    self.tab_panels.append(
                        {
                            "id": item.get("id", ""),
                            "aria": item.get("aria", ""),
                            "text": text,
                        }
                    )
            else:
                remaining.append(item)
        self._capture_stack = remaining

    def handle_data(self, data: str):
        if self._in_json_ld:
            self._json_buf.append(data)
        if self._in_h1:
            self._h1_buf.append(data)
        if self._current_tab_btn:
            self._tab_btn_buf.append(data)
        for item in self._capture_stack:
            item["buf"].append(data)


def _find_handles_for_sku(sku: str) -> Tuple[List[str], Optional[str]]:
    handles: List[str] = []
    q = urllib.parse.quote(sku.strip())
    net_errors: List[str] = []

    # 1. Shopify predictive search JSON
    try:
        suggest_url = f"{BASE_URL}/search/suggest.json?q={q}&resources[type]=product&resources[limit]=10"
        data = json.loads(_http_get(suggest_url))
        products = data.get("resources", {}).get("results", {}).get("products", [])
        for p in products:
            h = p.get("handle")
            if not h and p.get("url"):
                m = re.search(r"/products/([^/?#]+)", p["url"])
                if m:
                    h = m.group(1)
            if h and h not in handles:
                handles.append(h)
    except Exception as exc:
        net_errors.append(f"suggest.json: {exc}")

    # 2. Fallback HTML search
    if not handles:
        try:
            search_html = _http_get(f"{BASE_URL}/search?q={q}&type=product")
            for m in re.finditer(r"/products/([a-zA-Z0-9\-_]+)", search_html):
                h = m.group(1)
                if h not in handles:
                    handles.append(h)
        except Exception as exc:
            net_errors.append(f"search: {exc}")

    return handles, ("; ".join(net_errors) if (not handles and net_errors) else None)


def _fetch_product_js(handle: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Uses Shopify's CDN-cached storefront .js endpoint (fast & avoids .json 429 limits)."""
    try:
        raw = _http_get(f"{BASE_URL}/products/{urllib.parse.quote(handle)}.js")
        return json.loads(raw), None
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None, None
        return None, f"HTTP {exc.code} ao acessar /products/{handle}.js"
    except Exception as exc:
        return None, f"Falha de rede em /products/{handle}.js: {exc}"


def _extract_specs_and_desc_from_html(page_html: str, body_html: str) -> Dict[str, Any]:
    parser = _ElementExtractor()
    parser.feed(page_html)

    json_ld_product: Dict[str, Any] = {}
    json_ld_breadcrumbs: List[str] = []

    for blk in parser.json_ld_blocks:
        try:
            obj = json.loads(blk)
        except Exception:
            continue
        items = obj if isinstance(obj, list) else (obj.get("@graph", [obj]) if isinstance(obj, dict) else [])
        for item in items:
            if not isinstance(item, dict):
                continue
            t = item.get("@type")
            if t == "Product" or (isinstance(t, list) and "Product" in t):
                json_ld_product = item
            elif t == "BreadcrumbList":
                els = item.get("itemListElement", [])
                names = [e.get("name", "") for e in els if isinstance(e, dict) and e.get("name")]
                if names:
                    json_ld_breadcrumbs = names

    # Check separate Especificações tab
    has_specs_tab = any("especifica" in b.lower() for b in parser.tab_buttons)
    if not has_specs_tab:
        has_specs_tab = bool(
            re.search(r">\s*Especifica[çc][õo]es\s*<", page_html, flags=re.I)
        )

    # Extract description and specs text
    desc_text = ""
    specs_text = ""

    # Try tab panels first
    for idx, panel in enumerate(parser.tab_panels):
        label = (parser.tab_buttons[idx] if idx < len(parser.tab_buttons) else panel.get("id", "")).lower()
        if "especifica" in label or "spec" in label:
            specs_text = panel["text"]
        elif "descri" in label or not desc_text:
            desc_text = panel["text"]

    # Fallback regex for Syma's custom theme tabs/panels if role="tabpanel" wasn't used
    if not specs_text and has_specs_tab:
        m = re.search(
            r'id=["\'][^"\']*(?:spec|especifica)[^"\']*["\'][^>]*>(.*?)</div>',
            page_html,
            flags=re.I | re.S,
        )
        if m:
            specs_text = _strip_html(m.group(1))

    # Also fallback to Shopify body_html
    body_text = _strip_html(body_html)
    if not desc_text:
        desc_text = body_text

    # Extract short description fallback via regex if nested structure wasn't matched
    short_desc = parser.short_desc
    if not short_desc:
        m_sd = re.search(
            r'class=["\'][^"\']*product-page__short-desc[^"\']*["\'][^>]*>(.*?)</(?:div|p|section)>',
            page_html,
            flags=re.I | re.S,
        )
        if m_sd:
            short_desc = _strip_html(m_sd.group(1))

    # Try extracting key-value specs list directly from HTML if still empty
    if has_specs_tab and not specs_text:
        m_ul = re.search(
            r'data-tab-panel=["\'](?:specs|specifications|especificacoes)["\'][^>]*>(.*?)</(?:div|section)>',
            page_html,
            flags=re.I | re.S,
        )
        if m_ul:
            specs_text = _strip_html(m_ul.group(1))

    # Detect translation missing UI bugs
    translation_missing = list(set(re.findall(r"Translation missing:[^\n\"'<>]+", page_html)))

    return {
        "h1": parser.h1_text,
        "short_desc": short_desc,
        "desc_text": desc_text,
        "specs_text": specs_text,
        "has_specs_tab": has_specs_tab,
        "has_brand_link": parser.has_brand_link,
        "json_ld_product": json_ld_product,
        "json_ld_breadcrumbs": json_ld_breadcrumbs,
        "translation_missing": translation_missing,
        "body_text": body_text,
    }


def fetch_sku_data(sku: str, local_catalog: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    sku_clean = str(sku).strip()
    cache = _load_handle_cache()
    handles: List[str] = []

    cat_lookup = lookup_sku_in_catalog(local_catalog, sku_clean)
    csv_ambiguous = bool(cat_lookup.get("ambiguous"))
    csv_records = cat_lookup.get("records") or []
    if cat_lookup.get("handle"):
        handles.append(cat_lookup["handle"])

    if sku_clean in cache and cache[sku_clean] not in handles:
        handles.append(cache[sku_clean])

    matched_product = None
    matched_variant = None
    matched_handle = None
    net_errors: List[str] = []

    def _try_handles(cand_handles: List[str]):
        nonlocal matched_product, matched_variant, matched_handle
        for h in cand_handles:
            prod, err = _fetch_product_js(h)
            if err:
                net_errors.append(err)
                continue
            if not prod:
                continue
            for v in prod.get("variants", []):
                if str(v.get("sku", "")).strip().lower() == sku_clean.lower():
                    matched_product = prod
                    matched_variant = v
                    matched_handle = h
                    return

    if handles and not csv_ambiguous:
        _try_handles(handles)

    if not matched_product:
        found_handles, search_err = _find_handles_for_sku(sku_clean)
        if search_err:
            net_errors.append(search_err)
        cand = [h for h in found_handles if h not in handles]
        if cand:
            _try_handles(cand)

    if not matched_product or not matched_variant or not matched_handle:
        if net_errors:
            return {
                "sku": sku_clean,
                "found": False,
                "fetch_status": "network_error",
                "csv_ambiguous": csv_ambiguous,
                "csv_records": csv_records,
                "error": f"Falha de conexão ao consultar vitrine para SKU '{sku_clean}': {net_errors[0]}",
            }
        return {
            "sku": sku_clean,
            "found": False,
            "fetch_status": "not_found",
            "csv_ambiguous": csv_ambiguous,
            "csv_records": csv_records,
            "error": f"SKU '{sku_clean}' não encontrado na vitrine pública da Syma.",
        }

    cache[sku_clean] = matched_handle
    _save_handle_cache(cache)

    product_url = f"{BASE_URL}/products/{matched_handle}"
    page_html = ""
    page_fetch_err = None
    try:
        page_html = _http_get(product_url)
    except Exception as exc:
        page_html = ""
        page_fetch_err = str(exc)

    html_info = _extract_specs_and_desc_from_html(page_html, matched_product.get("description", ""))

    # Availability from variant or JSON-LD
    in_stock = bool(matched_variant.get("available", True))

    # Tags list
    raw_tags = matched_product.get("tags", [])
    if isinstance(raw_tags, str):
        tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
    elif isinstance(raw_tags, list):
        tags = [str(t).strip() for t in raw_tags if str(t).strip()]
    else:
        tags = []

    variants_count = len(matched_product.get("variants") or [])
    variant_title = str(matched_variant.get("title") or "").strip()
    is_multi_variant = variants_count > 1 and variant_title.lower() != "default title"

    feat_img = matched_variant.get("featured_image") or {}
    feat_media = matched_variant.get("featured_media") or {}
    variant_media_ids = set()
    variant_srcs = set()
    if isinstance(feat_img, dict):
        if feat_img.get("id"):
            variant_media_ids.add(feat_img["id"])
        if feat_img.get("src"):
            variant_srcs.add(feat_img["src"].split("?")[0].lstrip("/"))
    if isinstance(feat_media, dict) and feat_media.get("id"):
        variant_media_ids.add(feat_media["id"])

    images = []
    media_list = matched_product.get("media") or []
    if media_list:
        idx = 0
        for m in media_list:
            if m.get("media_type", "image") != "image":
                continue
            idx += 1
            src = m.get("src", "")
            if src.startswith("//"):
                src = "https:" + src
            clean_src = src.split("?")[0].lstrip("/")
            is_var_img = (m.get("id") in variant_media_ids) or (clean_src in variant_srcs)
            scope = "single" if not is_multi_variant else ("variant" if is_var_img else "shared")
            images.append(
                {
                    "index": idx,
                    "src": src,
                    "width": m.get("width"),
                    "height": m.get("height"),
                    "alt": m.get("alt"),
                    "variant_scope": scope,
                }
            )
    else:
        for idx, src in enumerate(matched_product.get("images", []), 1):
            if isinstance(src, str) and src.startswith("//"):
                src = "https:" + src
            clean_src = str(src).split("?")[0].lstrip("/")
            is_var_img = clean_src in variant_srcs
            scope = "single" if not is_multi_variant else ("variant" if is_var_img else "shared")
            images.append(
                {
                    "index": idx,
                    "src": src,
                    "width": None,
                    "height": None,
                    "alt": None,
                    "variant_scope": scope,
                }
            )

    # Parse price (Shopify .js returns integer cents)
    def _cents_to_str(val: Any, zero_as_empty: bool = False) -> str:
        if val is None or val == "":
            return ""
        try:
            ival = int(val)
            if zero_as_empty and ival <= 0:
                return ""
            return f"{ival / 100.0:.2f}"
        except Exception:
            return str(val)

    price_str = _cents_to_str(matched_variant.get("price"))
    comp_str = _cents_to_str(matched_variant.get("compare_at_price"), zero_as_empty=True)
    weight_grams = matched_variant.get("weight")
    base_title = html_info["h1"] or matched_product.get("title", "")
    display_title = f"{base_title} [Variante: {variant_title}]" if is_multi_variant else base_title

    return {
        "sku": sku_clean,
        "found": True,
        "fetch_status": "partial_page" if page_fetch_err else "ok",
        "page_fetch_error": page_fetch_err or "",
        "csv_ambiguous": csv_ambiguous,
        "csv_records": csv_records,
        "product_id": matched_product.get("id"),
        "handle": matched_handle,
        "url": product_url,
        "title": display_title,
        "base_title": base_title,
        "variant_title": variant_title if is_multi_variant else "",
        "variants_count": variants_count,
        "shopify_title": matched_product.get("title", ""),
        "vendor": matched_product.get("vendor", ""),
        "product_type": matched_product.get("type", ""),
        "tags": tags,
        "barcode": str(matched_variant.get("barcode") or html_info["json_ld_product"].get("gtin") or "").strip(),
        "price": price_str,
        "compare_at_price": comp_str,
        "weight_grams": weight_grams,
        "in_stock": in_stock,
        "short_desc": html_info["short_desc"],
        "desc_text": html_info["desc_text"],
        "specs_text": html_info["specs_text"],
        "body_text": html_info["body_text"],
        "has_specs_tab": html_info["has_specs_tab"],
        "has_brand_link": html_info["has_brand_link"],
        "json_ld_category": html_info["json_ld_product"].get("category", ""),
        "json_ld_breadcrumbs": html_info["json_ld_breadcrumbs"],
        "translation_missing": html_info["translation_missing"],
        "images": images,
    }
