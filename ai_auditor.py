import base64
import hashlib
import io
import json
import re
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

from PIL import Image

from catalog_auditor import validate_ean


def estimate_cost_usd(
    model: str,
    prompt_tokens: int,
    output_tokens: int,
) -> float:
    """
    Conservative (upper-bound) USD cost estimator per Gemini call so the local monthly
    safety cap trips BEFORE real billing can exceed the user's monthly credit.
    output_tokens must include thinking_tokens (billed at output rate).
    """
    m = (model or "").lower()
    if "lite" in m:
        in_rate, out_rate = 0.30, 1.50
    elif "flash" in m or "hydrogen" in m:
        in_rate, out_rate = 0.75, 3.75
    else:
        in_rate, out_rate = 2.00, 12.00

    cost = (prompt_tokens / 1_000_000.0) * in_rate + (output_tokens / 1_000_000.0) * out_rate
    return round(cost, 6)


def _encode_image_resized_b64(img_path: Path, max_side: int = 640, quality: int = 84) -> str:
    img = Image.open(img_path)
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        bg = Image.new("RGBA", img.size, (255, 255, 255, 255))
        img = Image.alpha_composite(bg, img.convert("RGBA")).convert("RGB")
    else:
        img = img.convert("RGB")
    w, h = img.size
    if max(w, h) > max_side:
        scale = max_side / max(w, h)
        img = img.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _norm_status_label(raw: Any) -> str:
    s = unicodedata.normalize("NFKD", str(raw or "").strip().lower())
    s = "".join(c for c in s if not unicodedata.combining(c))
    if s in ("ok", "aprovado"):
        return "OK"
    if s in ("atencao", "aviso", "alerta"):
        return "ATENÇÃO"
    if s in ("erro critico", "erro", "critico"):
        return "ERRO CRÍTICO"
    if s == "inconclusivo":
        return "INCONCLUSIVO"
    return "INCONCLUSIVO"


def _norm_mode(mode: str) -> str:
    return "completo" if str(mode or "").strip().lower() == "completo" else "economico"


def _compact_text(text: str, max_chars: int) -> str:
    if not text:
        return ""
    lines = str(text).replace("\r\n", "\n").replace("\r", "\n").split("\n")
    seen = set()
    kept: List[str] = []
    for raw_line in lines:
        line = re.sub(r"\s+", " ", raw_line).strip()
        if not line:
            continue
        norm_key = unicodedata.normalize("NFKD", line.lower())
        norm_key = "".join(c for c in norm_key if not unicodedata.combining(c))
        if norm_key in seen:
            continue
        seen.add(norm_key)
        kept.append(line)
    out = "\n".join(kept)
    if len(out) > max_chars:
        out = out[:max_chars].rstrip() + "..."
    return out


def _select_images_for_mode(
    item: Dict[str, Any],
    mode: str = "economico",
    max_images: Optional[int] = None,
) -> List[Dict[str, Any]]:
    mode_n = _norm_mode(mode)
    existing: List[Dict[str, Any]] = []
    for im in item.get("images", []) or []:
        lf = im.get("local_file")
        if lf and Path(lf).exists():
            existing.append(im)

    if not existing:
        return []

    if mode_n == "completo":
        limit = max_images if (isinstance(max_images, int) and max_images > 0) else 8
        return existing[:limit]

    limit = min(3, max_images) if (isinstance(max_images, int) and max_images > 0) else 3
    primary = next((im for im in existing if im.get("index") == 1), existing[0])
    selected: List[Dict[str, Any]] = [primary]
    selected_ids = {id(primary)}

    severity_rank = {"ERRO": 0, "ATENÇÃO": 1, "INCONCLUSIVO": 2}
    flagged = [
        im
        for im in existing
        if id(im) not in selected_ids and str(im.get("status") or "OK").upper() != "OK"
    ]
    flagged.sort(key=lambda im: (severity_rank.get(str(im.get("status") or "").upper(), 9), im.get("index") or 999))

    for im in flagged:
        if len(selected) >= limit:
            break
        selected.append(im)
        selected_ids.add(id(im))

    return selected


def compute_ai_cache_key(
    item: Dict[str, Any],
    mode: str = "economico",
    model: str = "gemini-3.5-flash-lite",
    check_images: bool = True,
    check_manufacturer: bool = False,
) -> str:
    sig = str(item.get("content_signature") or "").strip()
    if not sig:
        p = item.get("product") or {}
        fallback_payload = {
            "sku": item.get("sku") or p.get("sku", ""),
            "title": p.get("base_title") or p.get("title", ""),
            "handle": p.get("handle", ""),
            "vendor": p.get("vendor", ""),
            "barcode": p.get("barcode", ""),
            "short_desc": p.get("short_desc", ""),
            "desc_text": p.get("desc_text", ""),
            "specs_text": p.get("specs_text", ""),
            "images": [(im.get("url", ""), im.get("md5", "")) for im in (item.get("images") or [])],
        }
        sig = hashlib.sha256(
            json.dumps(fallback_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()[:16]

    key_payload = {
        "sig": sig,
        "mode": _norm_mode(mode),
        "model": str(model or "").strip().lower(),
        "check_images": bool(check_images),
        "check_manufacturer": bool(check_manufacturer),
    }
    raw = json.dumps(key_payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _build_local_alerts_hint(item: Dict[str, Any]) -> str:
    aud = item.get("audit") or {}
    hints: List[str] = []
    for iss in (aud.get("catalog_issues") or [])[:6]:
        msg = str(iss.get("msg") or "").strip()
        if msg:
            hints.append(f"- Cadastro: {msg[:120]}")
    for iss in (aud.get("image_summary_issues") or [])[:4]:
        msg = str(iss.get("msg") or "").strip()
        if msg:
            hints.append(f"- Fotos: {msg[:120]}")
    for im in (item.get("images") or []):
        st = str(im.get("status") or "OK").upper()
        if st != "OK":
            msgs = "; ".join(str(x.get("msg") or "")[:60] for x in (im.get("issues") or [])[:2])
            hints.append(f"- Foto #{im.get('index')} [{st}]: {msgs or 'alerta local'}")
    if not hints:
        return ""
    return "\nALERTAS LOCAIS JÁ DETECTADOS (foque em confirmar/complementar):\n" + "\n".join(hints[:8]) + "\n"


def _build_qa_instruction(
    item: Dict[str, Any],
    check_images: bool,
    check_manufacturer: bool,
    imgs_to_send: List[Dict[str, Any]],
    mode: str = "economico",
) -> str:
    mode_n = _norm_mode(mode)
    p = item["product"]
    total_imgs = len(item.get("images", []))
    sent_imgs = len(imgs_to_send)
    tasks = []

    if check_images and sent_imgs > 0:
        scope_notes = []
        for im in imgs_to_send:
            sc = im.get("variant_scope", "single")
            if sc == "variant":
                scope_notes.append(f"#{im['index']}=variante exata")
            elif sc == "shared":
                scope_notes.append(f"#{im['index']}=galeria compartilhada")
        scope_hint = f"\n   - Escopo das fotos: {', '.join(scope_notes)}." if scope_notes else ""
        tasks.append(
            f"1. CONFERÊNCIA VISUAL RIGOROSA DAS FOTOS (recebendo {sent_imgs} de {total_imgs} foto(s)):\n"
            "   - Confira se CADA foto corresponde 100% ao produto anunciado (marca, modelo exato, cor, geração, quantidade na embalagem, acessórios).\n"
            "   - Caçe defeitos visuais: foto de outro modelo/cor misturada, serrilhado, recorte mal feito, distorção, borrão, compressão pesada, marca d'água, duplicação ou texto na caixa contradizendo o anúncio."
            + scope_hint
        )

    if check_manufacturer:
        tasks.append(
            "2. CONFERÊNCIA FACTUAL COM FABRICANTE E SITES CONFIÁVEIS (use busca na web):\n"
            "   - Pesquise pelo modelo, Part Number e EAN/GTIN válido no site oficial do fabricante e em varejistas confiáveis.\n"
            "   - PROIBIDO usar syma.com.br ou anúncios da própria Syma como fonte factual independente.\n"
            "   - Confira se título, URL (handle), descrição curta, descrição longa e especificações têm algum erro factual, contradição interna, erro de automação/alucinação ou omissão crítica.\n"
            "   - Se a descrição estiver muito curta ou muito longa, diga claramente no resumo se PODE MANTER do jeito que está ou o que faltou/sobrou em relação ao fabricante.\n"
            "   - NÃO reescreva a descrição longa nem a ficha inteira — foque APENAS em apontar os erros concretos e o que corrigir!"
        )
    else:
        tasks.append(
            "2. CONFERÊNCIA INTERNA (sem busca na web):\n"
            "   - Confira coerência entre título, URL (handle), marca, EAN, descrição curta, descrição longa e especificações.\n"
            "   - PROIBIDO usar syma.com.br como fonte factual independente.\n"
            "   - Aponte apenas contradições claras, erros de automação/alucinação ou omissões críticas."
        )

    ean_check = validate_ean(p.get("barcode", ""), sku=p.get("sku", ""))
    if ean_check.get("valid"):
        barcode_line = ean_check["ean"]
    elif ean_check.get("kind") == "internal_sku_code":
        barcode_line = f"Código interno Syma ({ean_check.get('ean')}) — NÃO é EAN, não pesquise como GTIN"
    else:
        barcode_line = p.get("barcode") or "Não informado"

    if mode_n == "economico":
        short_desc = _compact_text(p.get("short_desc") or "", 350) or "(vazia)"
        desc_text = _compact_text(p.get("desc_text") or "", 900) or "(vazia)"
        specs_raw = str(p.get("specs_text") or "").strip()
        if not specs_raw and p.get("has_specs_tab"):
            specs_text = "(aba Especificações existe no site, mas o texto não foi capturado na coleta — NÃO acuse ausência da aba)"
        else:
            specs_text = _compact_text(specs_raw, 1200) or "(sem aba separada)"
        local_hint = _build_local_alerts_hint(item)
    else:
        short_desc = p.get("short_desc") or "(vazia)"
        desc_text = (p.get("desc_text") or "(vazia)")[:5000]
        specs_raw = str(p.get("specs_text") or "").strip()
        if not specs_raw and p.get("has_specs_tab"):
            specs_text = "(aba Especificações existe no site, mas o texto não foi capturado na coleta — NÃO acuse ausência da aba)"
        else:
            specs_text = (specs_raw or "(sem aba separada)")[:5000]
        local_hint = ""

    variant_line = f"\n- Variante deste SKU: {p.get('variant_title')}" if p.get("variant_title") else ""
    return (
        "Você é o auditor final de qualidade (QA) do e-commerce Syma (syma.com.br).\n"
        "Seu ÚNICO papel é garantir que NENHUM erro passou pelos apps de foto e de descrição.\n"
        "Regra de ouro: seja objetivo, conciso e NÃO invente erros — só reporte problemas com evidência clara.\n"
        "Escopo do operador: FOTOS, DESCRIÇÃO e ESPECIFICAÇÕES TÉCNICAS. NÃO cobre categoria Shopify, breadcrumb, logo/link de marca ou tags internas.\n\n"
        + "\n".join(tasks)
        + local_hint
        + "\n\nDADOS DO ANÚNCIO:\n"
        f"- SKU: {p.get('sku')}{variant_line}\n"
        f"- URL: {p.get('url')}\n"
        f"- Título: {p.get('title')}\n"
        f"- Marca: {p.get('vendor')}\n"
        f"- EAN/GTIN: {barcode_line}\n"
        f"- Preço: R$ {p.get('price')}\n"
        f"- Descrição curta: {short_desc}\n"
        f"- Descrição longa:\n{desc_text}\n"
        f"- Especificações:\n{specs_text}\n\n"
        "Responda OBRIGATORIAMENTE em JSON válido (dentro de ```json ... ```), conciso e direto, neste formato exato:\n"
        "{\n"
        '  "status_ia": "OK" | "ATENÇÃO" | "ERRO CRÍTICO" | "INCONCLUSIVO",\n'
        '  "resumo": "Veredito direto em 1-2 frases sobre se está pronto ou o que precisa corrigir",\n'
        '  "imagens_ok": true | false,\n'
        '  "erros_imagens": [{"foto": 1, "severidade": "critico|atencao", "descricao": "..."}],\n'
        '  "ficha_bate_fabricante": true | false,\n'
        '  "divergencias_fabricante": [{"campo": "...", "severidade": "critico|atencao", "anuncio": "...", "oficial": "...", "fonte": "Nome ou URL da fonte"}],\n'
        '  "informacoes_faltantes": ["Apenas itens realmente importantes que faltam"],\n'
        '  "acoes_recomendadas": ["Lista curta e objetiva do que corrigir"]\n'
        "}\n"
    )


def estimate_batch_preview(
    items: List[Dict[str, Any]],
    mode: str = "economico",
    model: str = "gemini-3.5-flash-lite",
    check_images: bool = True,
    check_manufacturer: bool = False,
    force_reanalyze: bool = False,
) -> Dict[str, Any]:
    mode_n = _norm_mode(mode)
    cached_hits = 0
    to_send = 0
    est_prompt_tokens = 0
    est_output_tokens = 0
    est_images = 0

    out_per_item = 450 if mode_n == "economico" else 900
    for it in items:
        if not it or not it.get("found"):
            continue
        cache_key = compute_ai_cache_key(it, mode_n, model, check_images, check_manufacturer)
        existing_ai = it.get("ai")
        if (
            not force_reanalyze
            and isinstance(existing_ai, dict)
            and existing_ai.get("cache_key") == cache_key
            and not it.get("ai_stale")
        ):
            cached_hits += 1
            continue

        imgs = _select_images_for_mode(it, mode_n) if check_images else []
        prompt = _build_qa_instruction(it, check_images, check_manufacturer, imgs, mode=mode_n)
        prompt_tok = max(120, len(prompt) // 4) + (258 * len(imgs))
        est_prompt_tokens += prompt_tok
        est_output_tokens += out_per_item
        est_images += len(imgs)
        to_send += 1

    est_total_tokens = est_prompt_tokens + est_output_tokens
    est_cost = estimate_cost_usd(model, est_prompt_tokens, est_output_tokens) if to_send > 0 else 0.0
    return {
        "total_selected": cached_hits + to_send,
        "cached_hits": cached_hits,
        "to_send": to_send,
        "estimated_images": est_images,
        "estimated_prompt_tokens": est_prompt_tokens,
        "estimated_output_tokens": est_output_tokens,
        "estimated_total_tokens": est_total_tokens,
        "estimated_cost_usd": round(est_cost, 6),
        "mode": mode_n,
        "model": model,
    }


def _extract_json_block(text: str) -> Dict[str, Any]:
    if not text:
        return {
            "status_ia": "INCONCLUSIVO",
            "resumo": "Resposta vazia da IA.",
            "raw_text": "",
            "erros_imagens": [],
            "divergencias_fabricante": [],
            "informacoes_faltantes": [],
            "acoes_recomendadas": [],
        }
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.S)
    candidate = m.group(1) if m else text
    if not m:
        s = text.find("{")
        e = text.rfind("}")
        if s != -1 and e > s:
            candidate = text[s : e + 1]
    try:
        parsed = json.loads(candidate)
        if not isinstance(parsed, dict):
            raise ValueError("JSON raiz não é objeto")
    except Exception:
        return {
            "status_ia": "INCONCLUSIVO",
            "resumo": "A IA respondeu fora do formato JSON esperado (veja detalhes abaixo).",
            "raw_text": text,
            "erros_imagens": [],
            "divergencias_fabricante": [],
            "informacoes_faltantes": [],
            "acoes_recomendadas": [],
        }

    parsed["status_ia"] = _norm_status_label(parsed.get("status_ia"))
    if not isinstance(parsed.get("erros_imagens"), list):
        parsed["erros_imagens"] = []
    if not isinstance(parsed.get("divergencias_fabricante"), list):
        parsed["divergencias_fabricante"] = []
    if not isinstance(parsed.get("informacoes_faltantes"), list):
        parsed["informacoes_faltantes"] = []
    if not isinstance(parsed.get("acoes_recomendadas"), list):
        parsed["acoes_recomendadas"] = []
    return parsed


def run_gemini_audit(
    item: Dict[str, Any],
    api_key: str,
    model: str = "gemini-3.5-flash-lite",
    check_images: bool = True,
    check_manufacturer: bool = False,
    max_images: int = 8,
    mode: str = "economico",
) -> Dict[str, Any]:
    mode_n = _norm_mode(mode)
    imgs_to_send = _select_images_for_mode(item, mode_n, max_images=max_images) if check_images else []

    prompt = _build_qa_instruction(item, check_images, check_manufacturer, imgs_to_send, mode=mode_n)
    parts: List[Dict[str, Any]] = [{"text": prompt}]

    max_side = 512 if mode_n == "economico" else 640
    quality = 80 if mode_n == "economico" else 84
    for im in imgs_to_send:
        b64 = _encode_image_resized_b64(Path(im["local_file"]), max_side=max_side, quality=quality)
        scope_tag = " [variante]" if im.get("variant_scope") == "variant" else (" [compartilhada]" if im.get("variant_scope") == "shared" else "")
        parts.append({"text": f"[Foto #{im['index']}{scope_tag}]"})
        parts.append({"inline_data": {"mime_type": "image/jpeg", "data": b64}})

    payload: Dict[str, Any] = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {"temperature": 0.1},
    }
    if check_manufacturer:
        payload["tools"] = [{"google_search": {}}]

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    body_bytes = json.dumps(payload).encode("utf-8")

    data = None
    last_err = None
    for attempt in range(2):
        req = urllib.request.Request(
            url,
            data=body_bytes,
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": api_key,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=240) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                break
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Gemini API HTTP {e.code}: {err_body[:400]}")
        except Exception as e:
            last_err = e
            if attempt == 0 and ("timed out" in str(e).lower() or isinstance(e, TimeoutError)):
                continue
            raise
    if data is None:
        raise last_err if last_err else RuntimeError("Falha desconhecida na Gemini API")

    candidates = data.get("candidates", [])
    text_out = ""
    sources: List[Dict[str, str]] = []

    if candidates:
        c0 = candidates[0]
        for p in c0.get("content", {}).get("parts", []):
            if "text" in p:
                text_out += p["text"]
        gm = c0.get("groundingMetadata", {}) or {}
        for ch in gm.get("groundingChunks", []) or []:
            web = ch.get("web") or {}
            if web.get("uri"):
                sources.append({"title": web.get("title") or web["uri"], "url": web["uri"]})

    parsed = _extract_json_block(text_out)
    usage = data.get("usageMetadata", {}) or {}
    p_tok = int(usage.get("promptTokenCount", 0) or 0)
    c_tok = int(usage.get("candidatesTokenCount", 0) or 0)
    t_tok = int(usage.get("totalTokenCount", 0) or (p_tok + c_tok))
    think_tok = int(usage.get("thoughtsTokenCount", 0) or max(0, t_tok - p_tok - c_tok))

    total_imgs = len(item.get("images", []))
    omitted_imgs = max(0, total_imgs - len(imgs_to_send)) if check_images else 0

    return {
        "provider": "gemini",
        "model": model,
        "mode": mode_n,
        "checks_performed": {"images": bool(check_images), "manufacturer": bool(check_manufacturer)},
        "result": parsed,
        "sources": sources,
        "sent_images": len(imgs_to_send),
        "omitted_images": omitted_imgs,
        "usage": {
            "prompt_tokens": p_tok,
            "output_tokens": c_tok,
            "thinking_tokens": think_tok,
            "billable_output_tokens": c_tok + think_tok,
            "total_tokens": t_tok,
        },
    }
