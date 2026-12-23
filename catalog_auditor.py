import re
import unicodedata
from typing import Any, Dict, List


COLORS = {
    "preto": "preto",
    "preta": "preto",
    "black": "preto",
    "branco": "branco",
    "branca": "branco",
    "white": "branco",
    "azul": "azul",
    "blue": "azul",
    "rosa": "rosa",
    "pink": "rosa",
    "roxo": "roxo",
    "roxa": "roxo",
    "purple": "roxo",
    "cinza": "cinza",
    "gray": "cinza",
    "grey": "cinza",
    "prata": "prata",
    "silver": "prata",
    "vermelho": "vermelho",
    "vermelha": "vermelho",
    "red": "vermelho",
    "verde": "verde",
    "green": "verde",
    "amarelo": "amarelo",
    "amarela": "amarelo",
    "dourado": "dourado",
    "dourada": "dourado",
    "bordo": "bordo",
    "vinho": "vinho",
    "laranja": "laranja",
    "bege": "bege",
    "marrom": "marrom",
    "grafite": "grafite",
    "lilás": "lilas",
    "lilas": "lilas",
}


def _norm(text: str) -> str:
    if not text:
        return ""
    nfkd = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in nfkd if not unicodedata.combining(c))


def validate_ean(code: str, sku: str = "") -> Dict[str, Any]:
    digits = re.sub(r"\D", "", code or "")
    sku_digits = re.sub(r"\D", "", str(sku or ""))
    if not digits:
        return {"valid": False, "kind": "missing", "ean": "", "reason": "EAN/GTIN ausente."}
    if sku_digits and len(digits) <= 6 and (digits == sku_digits.zfill(6) or digits.lstrip("0") == sku_digits.lstrip("0")):
        return {
            "valid": False,
            "kind": "internal_sku_code",
            "ean": digits,
            "reason": f"Código '{digits}' corresponde ao SKU interno preenchido com zeros (não é EAN).",
        }
    if len(digits) not in (8, 12, 13, 14):
        return {
            "valid": False,
            "kind": "invalid_length",
            "ean": digits,
            "reason": f"EAN '{digits}' com quantidade de dígitos inválida ({len(digits)}).",
        }
    body = [int(d) for d in digits[:-1]]
    check = int(digits[-1])
    total = 0
    for idx, val in enumerate(reversed(body)):
        total += val * (3 if idx % 2 == 0 else 1)
    expected = (10 - (total % 10)) % 10
    if expected != check:
        return {
            "valid": False,
            "kind": "invalid_checksum",
            "ean": digits,
            "reason": f"EAN '{digits}' com dígito verificador inválido (esperado {expected}).",
        }
    return {"valid": True, "kind": "valid", "ean": digits}


def _extract_colors(text: str) -> set:
    tokens = re.findall(r"[a-z]+", _norm(text))
    return {COLORS[t] for t in tokens if t in COLORS}


def _extract_model_codes(text: str) -> set:
    """Extracts alphanumeric model identifiers like h40, h50, mk235, h620, m2539e1."""
    tokens = re.findall(r"\b[a-z]{1,4}\d{2,5}[a-z0-9]*\b", _norm(text))
    ignore = {
        "127v", "220v", "110v", "1080p", "2160p", "50hz", "60hz", "20hz", "20khz",
        "40mm", "75mm", "1000mah", "5200mah", "ddr4", "ddr5", "usb2", "usb3", "pcie4", "pcie5",
    }
    return {t for t in tokens if t not in ignore and not re.match(r"^\d+[a-z]+$", t)}


def _extract_series_numbers(text: str) -> Dict[str, str]:
    """
    Captures product line + generation/model numbers like:
    'mini 12' vs 'mini 13', 'buds 7' vs 'buds 8', 'rtx 4060' vs 'rtx 4070', 'iphone 15' vs 'iphone 16'.
    Avoids standalone single letters ('a', 'x', 'm', 'g', 's', 'v') that cause false positives in Portuguese.
    """
    pat = (
        r"\b("
        r"mini|buds|watch|pad|tab|band|pro|air|max|plus|ultra|rtx|gtx|rx|ryzen|core|"
        r"iphone|galaxy\s+s|galaxy\s+a|galaxy\s+m|moto\s+g|note|pixel|redmi|poco|series|gen"
        r")\s+(\d{1,4})\b"
    )
    out: Dict[str, str] = {}
    for m in re.finditer(pat, _norm(text)):
        key = re.sub(r"\s+", " ", m.group(1)).strip()
        num = m.group(2)
        if key not in out:
            out[key] = num
    return out


def _extract_field_voltages(text: str) -> Dict[str, Any]:
    t = _norm(text)
    bivolt = bool(re.search(r"\bbivolt\b|100\s*[-a/]\s*240\s*v|110\s*[-/]\s*220\s*v|127\s*[-/]\s*220\s*v", t))
    volts = set()
    if re.search(r"\b110\s*v\b", t):
        volts.add("110V")
    if re.search(r"\b127\s*v\b", t):
        volts.add("127V")
    if re.search(r"\b220\s*v\b", t):
        volts.add("220V")
    return {"bivolt": bivolt, "volts": volts}


def audit_catalog_rules(product: Dict[str, Any], image_results: List[Dict[str, Any]]) -> Dict[str, Any]:
    catalog_issues: List[Dict[str, str]] = []
    url_issues: List[Dict[str, str]] = []
    actions: List[str] = []
    url_actions: List[str] = []

    title = product.get("base_title") or product.get("title", "")
    handle = product.get("handle", "")
    short_desc = product.get("short_desc", "")
    desc_text = product.get("desc_text", "")
    specs_text = product.get("specs_text", "")
    body_text = product.get("body_text", "")
    full_text = "\n".join([title, short_desc, desc_text, specs_text, body_text])
    full_norm = _norm(full_text)
    title_norm = _norm(title)
    handle_norm = _norm(handle.replace("-", " "))

    # 0. Operational fetch / CSV ambiguity warnings
    if product.get("csv_ambiguous"):
        handles_list = list(dict.fromkeys(r.get("handle", "") for r in (product.get("csv_records") or []) if r.get("handle")))
        catalog_issues.append(
            {
                "severity": "warning",
                "msg": f"SKU duplicado no CSV local ({len(product.get('csv_records') or [])} registros; handles: {', '.join(handles_list[:3])}). Conferir identidade.",
            }
        )
    if product.get("fetch_status") == "partial_page":
        catalog_issues.append(
            {
                "severity": "warning",
                "msg": f"Página HTML da vitrine falhou ao carregar completamente ({product.get('page_fetch_error')}). Dados extraídos apenas do .js.",
            }
        )

    # 1. URL (handle) vs Title checks (separado do escopo principal de Descrição/Especificações/Fotos)
    url_colors = _extract_colors(handle_norm)
    title_colors = _extract_colors(title_norm)
    if url_colors and title_colors and url_colors.isdisjoint(title_colors):
        url_issues.append(
            {
                "severity": "warning",
                "msg": f"URL contradiz a cor do título: URL indica {sorted(url_colors)}, mas título indica {sorted(title_colors)}.",
            }
        )
        url_actions.append("Corrigir URL (handle) para bater com a cor do anúncio (com redirect 301).")

    # Quantity / capacity / measurement mismatch (e.g., 20-fotos vs 10 fotos, 500w vs 650w, 1-5m vs 1.5m)
    # Normaliza decimais que o Shopify transforma em hífen na URL (ex.: "1 5m" -> "1.5m")
    handle_units_norm = re.sub(
        r"\b(\d+)\s+(\d+)\s*(metros|mts|m|l|litros|w|watts|gb|tb|pol|polegadas|hz|mah)\b",
        r"\1.\2 \3",
        handle_norm,
    )
    unit_pat = r"\b(\d+(?:[.,]\d+)?)\s*(fotos|folhas|poses|unidades|un|pecas|gb|tb|litros|l|metros|mts|m|w|watts|mah|pol|polegadas|hz)\b"
    url_units = {m.group(2): m.group(1).replace(",", ".") for m in re.finditer(unit_pat, handle_units_norm)}
    tit_units = {m.group(2): m.group(1).replace(",", ".") for m in re.finditer(unit_pat, title_norm)}
    for unit, u_val in url_units.items():
        if unit in tit_units and tit_units[unit] != u_val:
            url_issues.append(
                {
                    "severity": "warning",
                    "msg": f"URL contradiz medida/quantidade do título: URL diz '{u_val} {unit}', mas título diz '{tit_units[unit]} {unit}'.",
                }
            )
            url_actions.append(f"Corrigir URL de '{u_val} {unit}' para '{tit_units[unit]} {unit}' (com redirect 301).")

    # Alphanumeric model code mismatch (e.g., h40 vs h50)
    url_models = _extract_model_codes(handle_norm)
    title_models = _extract_model_codes(title_norm)
    if url_models and title_models and url_models.isdisjoint(title_models):
        url_issues.append(
            {
                "severity": "warning",
                "msg": f"URL indica modelo diferente do título: URL tem {sorted(url_models)}, mas título tem {sorted(title_models)}.",
            }
        )
        url_actions.append("Corrigir URL (handle) para o modelo correto do produto (com redirect 301).")

    # Series + number mismatch (e.g., mini 12 vs mini 13, buds 7 vs buds 8, rtx 4060 vs 4070)
    url_series = _extract_series_numbers(handle_norm)
    tit_series = _extract_series_numbers(title_norm)
    for k, u_num in url_series.items():
        if k in tit_series and tit_series[k] != u_num:
            url_issues.append(
                {
                    "severity": "warning",
                    "msg": f"URL indica geração/modelo diferente do título: URL tem '{k} {u_num}', mas título tem '{k} {tit_series[k]}'.",
                }
            )
            url_actions.append(f"Corrigir URL de '{k} {u_num}' para '{k} {tit_series[k]}' (com redirect 301).")

    # Brand mismatch between URL and title
    known_brands = [
        "xiaomi", "redragon", "logitech", "fujifilm", "thunderx3", "black decker",
        "intelbras", "samsung", "lg", "corsair", "razer", "hyperx", "jbl", "sony",
        "philips", "mondial", "arno", "electrolux", "brastemp", "epson", "hp", "canon",
        "asus", "msi", "gigabyte", "kingston", "sandisk", "dell", "lenovo", "acer", "apple",
        "maxprint", "rio branco", "multilaser", "c3tech", "havit", "fifine", "amd", "intel",
        "nvidia", "seagate", "wd", "crucial", "tp link", "d link", "mikrotik", "ubiquiti",
    ]
    url_brands = {b for b in known_brands if re.search(rf"\b{re.escape(b)}\b", handle_norm)}
    title_brands = {b for b in known_brands if re.search(rf"\b{re.escape(b)}\b", title_norm)}
    if url_brands and title_brands and url_brands.isdisjoint(title_brands):
        url_issues.append(
            {
                "severity": "warning",
                "msg": f"URL indica marca diferente do título: URL tem {sorted(url_brands)}, mas título tem {sorted(title_brands)}.",
            }
        )
        url_actions.append("Corrigir URL com marca trocada (com redirect 301).")

    # 2. Voltage safety & cross-field contradiction check
    v_title = _extract_field_voltages(title)
    v_short = _extract_field_voltages(short_desc)
    v_desc = _extract_field_voltages(desc_text)
    v_specs = _extract_field_voltages(specs_text)
    v_body = _extract_field_voltages(body_text)

    any_bivolt = any(v["bivolt"] for v in (v_title, v_short, v_desc, v_specs, v_body))
    other_volts = v_short["volts"] | v_desc["volts"] | v_specs["volts"] | v_body["volts"]

    def _volt_family(vset: set) -> set:
        fam = set()
        if "110V" in vset or "127V" in vset:
            fam.add("low")
        if "220V" in vset:
            fam.add("high")
        return fam

    t_fam = _volt_family(v_title["volts"])
    o_fam = _volt_family(other_volts)

    if not any_bivolt and t_fam and o_fam and t_fam != o_fam and len(t_fam) == 1 and len(o_fam) == 1:
        t_lbl = ", ".join(sorted(v_title["volts"]))
        o_lbl = ", ".join(sorted(other_volts))
        catalog_issues.append(
            {
                "severity": "critical",
                "msg": f"Contradição de voltagem entre campos: título indica {t_lbl}, mas descrição/especificações indicam {o_lbl}.",
            }
        )
        actions.append(f"Corrigir contradição de voltagem ({t_lbl} no título vs {o_lbl} na ficha).")
    elif not any_bivolt and len(o_fam) == 1 and not t_fam:
        volt_lbl = "/".join(sorted(other_volts))
        catalog_issues.append(
            {
                "severity": "critical",
                "msg": f"Produto monovolt ({volt_lbl}) sem a voltagem informada no título — alto risco de compra errada/queima.",
            }
        )
        actions.append(f"Incluir '{volt_lbl}' diretamente no título do anúncio.")

    # Cross-field storage/capacity contradiction (e.g. 256GB in title vs 512GB in specs)
    cap_pat = r"\b(\d+)\s*(gb|tb)\b"
    t_caps = {f"{m.group(1)}{m.group(2)}" for m in re.finditer(cap_pat, title_norm)}
    s_caps = {f"{m.group(1)}{m.group(2)}" for m in re.finditer(cap_pat, _norm(specs_text))}
    if len(t_caps) == 1 and len(s_caps) == 1 and t_caps != s_caps:
        t_cap = next(iter(t_caps)).upper()
        s_cap = next(iter(s_caps)).upper()
        catalog_issues.append(
            {
                "severity": "critical",
                "msg": f"Contradição de capacidade entre título ({t_cap}) e especificações ({s_cap}).",
            }
        )
        actions.append(f"Alinhar capacidade ({t_cap} vs {s_cap}) entre título e ficha técnica.")

    # Cross-field explicit color contradiction ("Cor: X" in specs vs title)
    m_spec_color = re.search(r"\bcor\s*[:\-]\s*([a-z]+)", _norm(specs_text))
    if m_spec_color and m_spec_color.group(1) in COLORS:
        spec_color = COLORS[m_spec_color.group(1)]
        if title_colors and spec_color not in title_colors:
            catalog_issues.append(
                {
                    "severity": "critical",
                    "msg": f"Contradição de cor: título indica {sorted(title_colors)}, mas especificações informam '{spec_color}'.",
                }
            )
            actions.append("Confirmar e alinhar a cor correta entre título e especificações.")

    # 3. Short description & Specs tab checks
    if not short_desc.strip():
        catalog_issues.append({"severity": "warning", "msg": "Descrição curta (.product-page__short-desc) está vazia."})
        actions.append("Preencher descrição curta.")

    if not product.get("has_specs_tab"):
        catalog_issues.append(
            {
                "severity": "warning",
                "msg": "Não possui aba 'Especificações' separada (ficha técnica misturada na descrição ou ausente).",
            }
        )
        actions.append("Separar ficha técnica na aba 'Especificações'.")
    elif not specs_text.strip() or re.fullmatch(r"especifica[cç][oõ]es(\s+t[eé]cnicas)?\s*:?", _norm(specs_text).strip()):
        # Aba existe no HTML, mas o coletor só capturou o título/nada — não gerar falso positivo de "vazia"
        catalog_issues.append(
            {
                "severity": "info",
                "msg": "Aba 'Especificações' detectada no site, mas o texto não foi lido na coleta (confira no link).",
            }
        )
    elif len(specs_text.strip()) < 80:
        catalog_issues.append({"severity": "warning", "msg": "Aba 'Especificações' muito curta ou incompleta."})

    desc_clean = desc_text.strip()
    desc_len = len(desc_clean)
    if desc_clean and re.fullmatch(r"descri[cç][aã]o(\s+longa)?\s*:?", _norm(desc_clean).strip()):
        catalog_issues.append(
            {
                "severity": "info",
                "msg": "Descrição longa detectada no site, mas o texto não foi lido na coleta (recoleta ou confira no link).",
            }
        )
    elif desc_len < 80:
        catalog_issues.append({"severity": "warning", "msg": "Descrição longa muito curta ou vazia."})
    elif desc_len > 1800:
        catalog_issues.append(
            {
                "severity": "warning",
                "msg": f"Descrição longa muito extensa ({desc_len} caracteres) — conferir com o fabricante se faz sentido manter tudo.",
            }
        )

    # 4. Internal / AI-generated draft leaks & common typos (aligned with validador-anuncio.cjs)
    draft_phrases = [
        (r"conforme cadastro da syma", "Frase interna exposta ('conforme cadastro da SYMA')"),
        (r"informada? pela syma", "Frase interna exposta ('informada pela SYMA')"),
        (r"\bsyma\b", "Menção indevida ao nome 'Syma' no texto do anúncio"),
        (r"obs do gemini|conferencia do (?:codex|antigravity)|pendencia de revisao", "Marcador interno de revisão vazado no anúncio"),
        (r"aguardando confirmacao", "Marcador 'Aguardando confirmação' não resolvido"),
        (r"lorem ipsum", "Texto placeholder 'lorem ipsum'"),
        (r"conteudo da embalgem", "Erro de digitação ('embalgem')"),
        (r"\[inserir[^\]]*\]|\[preencher[^\]]*\]|\[seu[^\]]*\]", "Placeholder não preenchido de automação"),
        (r"como uma ia|como modelo de linguagem", "Vazamento de resposta de IA no texto do produto"),
        (r"javascript\s*:", "Protocolo 'javascript:' detectado no texto"),
        (r"https?://", "URL externa exposta no texto do anúncio"),
    ]
    for pat, label in draft_phrases:
        if re.search(pat, full_norm):
            catalog_issues.append({"severity": "warning", "msg": f"Texto sujo detectado: {label}."})
            actions.append("Revisar descrição/especificações e limpar textos internos ou links.")

    # 5. Title length (INTERSIG limit: 65 chars) & style checks
    title_clean = title.strip()
    if len(title_clean) > 65:
        catalog_issues.append(
            {
                "severity": "warning",
                "msg": f"Título com {len(title_clean)} caracteres excede o limite de 65 caracteres do INTERSIG.",
            }
        )
        actions.append("Reduzir título para no máximo 65 caracteres (padrão INTERSIG).")

    if title and title == title.lower():
        catalog_issues.append({"severity": "warning", "msg": "Título todo em letras minúsculas."})
    else:
        words = [w for w in title.split() if len(w) >= 4]
        lower_ratio = sum(1 for w in words if w.islower()) / max(1, len(words))
        if lower_ratio >= 0.65:
            catalog_issues.append(
                {
                    "severity": "warning",
                    "msg": "Título fora do padrão de capitalização (maioria das palavras em minúsculas).",
                }
            )
    if re.search(r"fone de ouvido headset", title_norm):
        catalog_issues.append({"severity": "warning", "msg": "Redundância no título ('Fone de ouvido headset')."})

    # 6. EAN / GTIN validation (distinguishes internal 6-digit SKU codes)
    ean_check = validate_ean(product.get("barcode", ""), sku=product.get("sku", ""))
    if not ean_check["valid"]:
        sev = "info" if ean_check.get("kind") == "internal_sku_code" else "warning"
        catalog_issues.append({"severity": sev, "msg": ean_check["reason"]})
    elif url_colors and title_colors and url_colors.isdisjoint(title_colors):
        url_issues.append(
            {
                "severity": "info",
                "msg": f"EAN {ean_check['ean']} associado a anúncio com troca de cor na URL — confirmar no ERP se pertence a esta cor.",
            }
        )

    # 7. Guarantee conflict (Shopify tag garantia:X vs text) — omits "missing guarantee" alert per Syma policy
    tag_garantia = None
    for t in product.get("tags", []):
        m = re.match(r"garantia\s*:\s*(\d+)", t.lower())
        if m:
            tag_garantia = int(m.group(1))
            break
    m_txt_gar = re.search(r"garantia\s*:?\s*(\d+)\s*mes", full_norm)
    if tag_garantia is not None and m_txt_gar:
        txt_gar = int(m_txt_gar.group(1))
        if txt_gar != tag_garantia:
            catalog_issues.append(
                {
                    "severity": "warning",
                    "msg": f"Conflito de garantia: texto informa {txt_gar} meses, mas tag interna Shopify está 'garantia:{tag_garantia}'.",
                }
            )
            actions.append(f"Alinhar prazo de garantia ({txt_gar} meses no texto vs tag garantia:{tag_garantia}).")

    # 8. Price checks
    try:
        price = float(product.get("price") or 0)
    except ValueError:
        price = 0.0
    if price <= 0:
        catalog_issues.append({"severity": "critical", "msg": "Preço zerado ou inválido."})

    comp_raw = product.get("compare_at_price")
    if comp_raw not in (None, "", 0, "0", "0.00"):
        try:
            comp = float(comp_raw)
            if comp > 0 and comp <= price:
                catalog_issues.append(
                    {
                        "severity": "warning",
                        "msg": f"Preço 'De' (R$ {comp:.2f}) igual ou menor que preço 'Por' (R$ {price:.2f}).",
                    }
                )
        except ValueError:
            pass

    # 9. Weight sanity check
    w_g = product.get("weight_grams")
    if w_g is not None and w_g <= 0:
        catalog_issues.append({"severity": "warning", "msg": "Peso de frete cadastrado como 0g."})

    # 10. Multi-variant info (categoria/breadcrumb/logo de marca ignorados — fora do escopo do operador)
    if product.get("variant_title"):
        catalog_issues.append(
            {
                "severity": "info",
                "msg": f"Produto com múltiplas variantes ({product.get('variants_count')}): conferindo variante '{product.get('variant_title')}'.",
            }
        )

    # 11. Aggregate image issues
    img_summary_issues: List[Dict[str, str]] = []
    if len(image_results) == 0:
        img_summary_issues.append({"severity": "critical", "msg": "Produto SEM NENHUMA FOTO cadastrada!"})
        actions.append("Cadastrar fotos no padrão Syma (JPEG 1000×1000 fundo branco).")
    elif len(image_results) == 1:
        img_summary_issues.append({"severity": "warning", "msg": "Apenas 1 foto cadastrada (recomendado 3+ ângulos)."})
        actions.append("Adicionar mais fotos/ângulos do produto.")

    alt_bad_count = sum(1 for im in image_results if im.get("alt_issue"))
    if alt_bad_count > 0:
        img_summary_issues.append(
            {
                "severity": "info",
                "msg": f"{alt_bad_count}/{len(image_results)} foto(s) com atributo 'alt' vazio ou com JSON bruto de migração.",
            }
        )

    return _recompute_statuses(catalog_issues, img_summary_issues, image_results, actions, url_issues=url_issues, url_actions=url_actions)


def _recompute_statuses(
    catalog_issues: List[Dict[str, str]],
    img_summary_issues: List[Dict[str, str]],
    image_results: List[Dict[str, Any]],
    actions: List[str],
    url_issues: List[Dict[str, str]] = None,
    url_actions: List[str] = None,
) -> Dict[str, Any]:
    url_issues = list(url_issues or [])
    url_actions = list(dict.fromkeys(url_actions or []))
    auto_img_actions = {
        "Corrigir fotos reprovadas (enquadramento/qualidade/formato/duplicidade).",
        "Ajustar fotos fora do padrão (margem 0px, centralização, compressão ou quantidade).",
    }
    clean_actions = [a for a in (actions or []) if a not in auto_img_actions]

    img_has_crit = any(i["severity"] == "critical" for im in image_results for i in im.get("issues", [])) or any(
        i["severity"] == "critical" for i in img_summary_issues
    )
    img_has_warn = any(i["severity"] == "warning" for im in image_results for i in im.get("issues", [])) or any(
        i["severity"] == "warning" for i in img_summary_issues
    )

    if img_has_crit:
        image_status = "ERRO CRÍTICO"
        clean_actions = clean_actions + ["Corrigir fotos reprovadas (enquadramento/qualidade/formato/duplicidade)."]
    elif img_has_warn:
        image_status = "ATENÇÃO"
        clean_actions = clean_actions + ["Ajustar fotos fora do padrão (margem 0px, centralização, compressão ou quantidade)."]
    else:
        image_status = "APROVADO"

    cat_has_crit = any(i["severity"] == "critical" for i in catalog_issues)
    cat_has_warn = any(i["severity"] == "warning" for i in catalog_issues)

    if cat_has_crit:
        catalog_status = "ERRO CRÍTICO"
    elif cat_has_warn:
        catalog_status = "ATENÇÃO"
    else:
        catalog_status = "APROVADO"

    if img_has_crit or cat_has_crit:
        overall_status = "ERRO CRÍTICO"
    elif img_has_warn or cat_has_warn:
        overall_status = "ATENÇÃO"
    else:
        overall_status = "OK"

    return {
        "overall_status": overall_status,
        "image_status": image_status,
        "catalog_status": catalog_status,
        "image_summary_issues": img_summary_issues,
        "catalog_issues": catalog_issues,
        "url_issues": url_issues,
        "url_actions": url_actions,
        "actions": list(dict.fromkeys(clean_actions)),
    }


def recompute_combined_status(local_status: str, ai_data: Any) -> str:
    """Returns worst severity between local 0-token audit and AI audit."""
    order = {
        "ok": 0,
        "aprovado": 0,
        "atencao": 1,
        "inconclusivo": 1,
        "erro critico": 2,
        "erro": 2,
        "critico": 2,
    }
    inv = {0: "OK", 1: "ATENÇÃO", 2: "ERRO CRÍTICO"}
    loc_norm = _norm(local_status or "OK")
    if loc_norm == "inconclusivo":
        return "INCONCLUSIVO"
    s1 = order.get(loc_norm, 1)

    s2 = 0
    if isinstance(ai_data, dict):
        ai_st = _norm((ai_data.get("result") or {}).get("status_ia") or "")
        if ai_st:
            # Qualquer status não vazio desconhecido da IA deve alertar (ATENÇÃO), nunca virar OK
            s2 = order.get(ai_st, 1)
    return inv[max(s1, s2)]
