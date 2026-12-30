import base64
import io
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageChops

FIDELITY_CLAUSE = (
    "Preserve fielmente o item exatamente como aparece na foto de referência: "
    "mesmo formato, cores, proporções, conectores, detalhes e aparência geral, "
    "sem adicionar, remover ou alterar elementos físicos."
)

DEFAULT_IMAGE_MODELS: List[Dict[str, str]] = [
    {"id": "gemini-nano-banana-2.1", "display": "Nano Banana 2.1 — Recomendado (qualidade/custo)"},
    {"id": "gemini-3.1-flash-lite-image", "display": "Nano Banana 2 Lite — Mais rápido e econômico"},
    {"id": "gemini-3.1-flash-image", "display": "Nano Banana 2 — Alta fidelidade"},
    {"id": "gemini-3-pro-image", "display": "Nano Banana Pro — Máxima precisão"},
]

ENHANCE_PRESETS: Dict[str, Dict[str, str]] = {
    "white_studio": {
        "label": "Restaurar e limpar em fundo branco (#FFFFFF)",
        "prompt": (
            "Foto de produto limpa e nítida em fundo branco puro sólido (#FFFFFF) para catálogo de loja online. "
            + FIDELITY_CLAUSE
            + " Melhore a nitidez, o foco, a iluminação suave de estúdio e a limpeza do fundo, "
            "removendo ruídos, borrões e imperfeições de compressão. "
            "Mantenha o produto centralizado, com contornos limpos e sem textos ou objetos extras."
        ),
    },
    "sharpen_keep": {
        "label": "Melhorar nitidez e luz mantendo o cenário",
        "prompt": (
            "Restauração fotográfica de alta definição da imagem de referência. "
            + FIDELITY_CLAUSE
            + " Mantenha exatamente a mesma composição, enquadramento e fundo original. "
            "Apenas melhore nitidez, foco, exposição, balanço de branco e remova borrão e compressão JPEG."
        ),
    },
    "custom": {
        "label": "Prompt personalizado",
        "prompt": "",
    },
}


def estimate_image_cost_usd(model: str) -> float:
    """Estimativa conservadora (upper-bound) em USD por imagem gerada."""
    m = str(model or "").strip().lower()
    if "lite" in m:
        return 0.025
    if "nano-banana-2.1" in m or "3.1-flash-image" in m:
        return 0.045
    if "pro" in m:
        return 0.14
    return 0.06


def build_enhance_prompt(preset: str = "white_studio", custom_prompt: str = "") -> str:
    p_key = str(preset or "white_studio").strip().lower()
    if p_key == "custom":
        user_txt = str(custom_prompt or "").strip()
        if not user_txt:
            return ENHANCE_PRESETS["white_studio"]["prompt"]
        if "FIDELIDADE" in user_txt.upper() or "PROIBIDO INVENTAR" in user_txt.upper():
            return user_txt
        return f"{user_txt}\n\n{FIDELITY_CLAUSE}"
    info = ENHANCE_PRESETS.get(p_key) or ENHANCE_PRESETS["white_studio"]
    return info["prompt"]


def _encode_reference_image(img_path: Path, max_side: int = 1600, quality: int = 92) -> Tuple[str, str]:
    img = Image.open(img_path)
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        bg = Image.new("RGBA", img.size, (255, 255, 255, 255))
        img = Image.alpha_composite(bg, img.convert("RGBA")).convert("RGB")
    else:
        img = img.convert("RGB")
    w, h = img.size
    if max(w, h) > max_side:
        scale = max_side / max(w, h)
        img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii"), "image/jpeg"


def _extract_image_from_response(data: Dict[str, Any]) -> Tuple[Optional[bytes], str, str]:
    """
    Extrai defensivamente bytes da imagem e mime_type de respostas da Gemini API
    (Interactions API v1beta e fallback generateContent).
    Retorna (image_bytes, mime_type, text_note).
    """
    if not isinstance(data, dict):
        return None, "image/png", ""

    text_parts: List[str] = []

    def _decode_block(block: Any) -> Optional[Tuple[bytes, str]]:
        if not isinstance(block, dict):
            return None
        b64 = block.get("data")
        mime = str(block.get("mime_type") or block.get("mimeType") or "image/png")
        btype = str(block.get("type") or "").lower()
        if b64 and (btype == "image" or mime.startswith("image/") or "output_image" in block):
            try:
                return base64.b64decode(b64), mime
            except Exception:
                return None
        for key in ("inline_data", "inlineData"):
            nested = block.get(key)
            if isinstance(nested, dict) and nested.get("data"):
                n_mime = str(nested.get("mime_type") or nested.get("mimeType") or "image/png")
                try:
                    return base64.b64decode(nested["data"]), n_mime
                except Exception:
                    return None
        return None

    # 1. output_image direto
    out_img = data.get("output_image")
    if isinstance(out_img, dict) and out_img.get("data"):
        try:
            mime = str(out_img.get("mime_type") or out_img.get("mimeType") or "image/png")
            return base64.b64decode(out_img["data"]), mime, ""
        except Exception:
            pass

    # 2. outputs[] no topo
    for blk in data.get("outputs") or []:
        found = _decode_block(blk)
        if found:
            return found[0], found[1], "\n".join(text_parts).strip()
        if isinstance(blk, dict) and blk.get("type") == "text" and blk.get("text"):
            text_parts.append(str(blk["text"]))

    # 3. steps[] (Interactions API OpenAPI schema) — ignorar user_input e thought
    for step in data.get("steps") or []:
        if not isinstance(step, dict):
            continue
        stype = str(step.get("type") or "").lower()
        if stype in ("user_input", "thought"):
            continue
        for list_key in ("outputs", "content", "parts"):
            val = step.get(list_key)
            if isinstance(val, list):
                for blk in val:
                    found = _decode_block(blk)
                    if found:
                        return found[0], found[1], "\n".join(text_parts).strip()
                    if isinstance(blk, dict) and blk.get("text"):
                        text_parts.append(str(blk["text"]))
            elif isinstance(val, dict):
                found = _decode_block(val)
                if found:
                    return found[0], found[1], "\n".join(text_parts).strip()
        found = _decode_block(step)
        if found:
            return found[0], found[1], "\n".join(text_parts).strip()

    # 4. candidates[] (generateContent fallback)
    for cand in data.get("candidates") or []:
        if not isinstance(cand, dict):
            continue
        for part in (cand.get("content") or {}).get("parts") or []:
            found = _decode_block(part)
            if found:
                return found[0], found[1], "\n".join(text_parts).strip()
            if isinstance(part, dict) and part.get("text"):
                text_parts.append(str(part["text"]))

    return None, "image/png", "\n".join(text_parts).strip()


def _format_http_error(code: int, body: str, model: str, api_key: str) -> str:
    clean = str(body or "")
    if api_key:
        clean = clean.replace(api_key, "[OCULTA]")
    clean = clean[:350]
    low = clean.lower()
    if "image_recitation" in low or "recitation" in low or "copyright" in low:
        return (
            "A Gemini API bloqueou esta foto por direitos autorais (imagem oficial/catálogo muito conhecida na internet). "
            "Não é um erro do app: isso acontece quando o resultado fica parecido demais com a foto pública do fabricante. "
            "Tente outro ângulo/foto do produto, ou baixe a versão em alta resolução direto do site do fabricante."
        )
    if "image_safety" in low or "safety violations" in low or "safety" in low and "blocked" in low:
        return (
            f"O filtro de segurança do modelo '{model}' bloqueou esta foto "
            "(isso pode acontecer com produtos de marca/logo). "
            "Tente o modelo Nano Banana 2 Lite ou outra foto."
        )
    if code in (401, 403):
        return f"Sem permissão ou chave inválida para o modelo '{model}' (HTTP {code})."
    if code == 402 or "billing" in low or "paid" in low:
        return f"O modelo '{model}' exige conta paga/billing ativo na Gemini API (HTTP {code})."
    if code == 429 or "quota" in low or "resource_exhausted" in low:
        return f"Cota esgotada ou limite atingido para '{model}' (HTTP {code}). Verifique sua conta no AI Studio."
    if code == 404 or "not found" in low:
        return f"Modelo '{model}' não encontrado ou indisponível nesta chave (HTTP {code})."
    return f"Erro na Gemini API para '{model}' (HTTP {code}): {clean}"


def _post_json(url: str, payload: Dict[str, Any], headers: Dict[str, str], timeout: int = 120) -> Dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def enhance_image_with_gemini(
    img_path: Path,
    api_key: str,
    model: str = "gemini-nano-banana-2.1",
    preset: str = "white_studio",
    custom_prompt: str = "",
) -> Dict[str, Any]:
    if not api_key:
        raise RuntimeError("Informe ou salve sua chave Gemini API nas configurações.")
    if not img_path.exists():
        raise RuntimeError("Arquivo de foto original não encontrado em cache.")

    model = str(model or "gemini-nano-banana-2.1").strip()
    prompt = build_enhance_prompt(preset, custom_prompt)
    b64_in, mime_in = _encode_reference_image(img_path)

    interactions_url = "https://generativelanguage.googleapis.com/v1beta/interactions"
    interactions_payload = {
        "model": model,
        "response_format": {
            "type": "image",
            "aspect_ratio": "1:1",
        },
        "input": [
            {"type": "text", "text": prompt},
            {"type": "image", "mime_type": mime_in, "data": b64_in},
        ],
    }
    interactions_headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
        "Api-Revision": "2026-05-20",
    }

    data = None
    fallback_needed = False
    try:
        data = _post_json(interactions_url, interactions_payload, interactions_headers, timeout=120)
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        low = err_body.lower()
        if e.code in (400, 404) and any(k in low for k in ("not supported", "invalid argument", "unknown field", "response_format", "interactions", "not found")):
            fallback_needed = True
            first_err = _format_http_error(e.code, err_body, model, api_key)
        else:
            raise RuntimeError(_format_http_error(e.code, err_body, model, api_key))
    except Exception as e:
        raise RuntimeError(f"Falha de rede ao chamar '{model}': {str(e).replace(api_key, '[OCULTA]')}")

    if fallback_needed:
        gc_url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        gc_payload = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": prompt},
                        {"inline_data": {"mime_type": mime_in, "data": b64_in}},
                    ],
                }
            ],
            "generationConfig": {"responseModalities": ["IMAGE"]},
        }
        gc_headers = {"Content-Type": "application/json", "x-goog-api-key": api_key}
        try:
            data = _post_json(gc_url, gc_payload, gc_headers, timeout=120)
        except urllib.error.HTTPError as e2:
            err_body2 = e2.read().decode("utf-8", errors="replace")
            raise RuntimeError(_format_http_error(e2.code, err_body2, model, api_key))
        except Exception as e2:
            raise RuntimeError(f"{first_err} | Fallback falhou: {str(e2).replace(api_key, '[OCULTA]')}")

    img_bytes, out_mime, text_note = _extract_image_from_response(data or {})
    if not img_bytes:
        note_hint = f" Resposta textual: {text_note[:200]}" if text_note else ""
        # Diagnóstico curto e seguro da estrutura retornada (sem expor dados binários ou chaves)
        diag = ""
        if isinstance(data, dict):
            top_keys = ",".join(sorted(data.keys()))
            st = data.get("status")
            step_types = ",".join(
                str(s.get("type") or "?") for s in (data.get("steps") or []) if isinstance(s, dict)
            )
            diag_parts = []
            if st:
                diag_parts.append(f"status={st}")
            if step_types:
                diag_parts.append(f"steps=[{step_types}]")
            if top_keys:
                diag_parts.append(f"keys=[{top_keys}]")
            if diag_parts:
                diag = " (" + "; ".join(diag_parts) + ")"
        raise RuntimeError(f"O modelo '{model}' não retornou imagem na resposta.{note_hint}{diag}")

    return {
        "image_bytes": img_bytes,
        "mime_type": out_mime,
        "model": model,
        "estimated_cost_usd": estimate_image_cost_usd(model),
        "text_note": text_note,
    }


def _trim_near_white_borders(img: Image.Image, threshold: int = 248) -> Image.Image:
    """Remove bordas quase brancas mantendo segurança para imagens que não têm fundo branco."""
    w, h = img.size
    if w < 10 or h < 10:
        return img
    bg = Image.new("RGB", (w, h), (255, 255, 255))
    diff = ImageChops.difference(img, bg).convert("L")
    lut = [0 if i <= (255 - threshold) else 255 for i in range(256)]
    mask = diff.point(lut)
    bbox = mask.getbbox()
    if not bbox:
        return img
    x0, y0, x1, y1 = bbox
    crop_w, crop_h = x1 - x0, y1 - y0
    # Só recorta se sobrar uma área útil razoável (>= 15% do lado)
    if crop_w < w * 0.15 or crop_h < h * 0.15:
        return img
    # Só recorta se realmente havia bordas brancas para remover
    if x0 == 0 and y0 == 0 and x1 == w and y1 == h:
        return img
    return img.crop(bbox)


def standardize_to_1000x1000(
    image_bytes: bytes,
    out_path: Path,
    fmt: str = "JPEG",
    padding_pct: float = 0.06,
) -> Dict[str, Any]:
    """
    Padroniza imagem para exatamente 1000x1000px em fundo branco puro #FFFFFF,
    centralizada com margem de respiro, gravando atomicamente em JPG ou PNG.
    """
    fmt_u = "PNG" if str(fmt or "JPEG").strip().upper() == "PNG" else "JPEG"
    img = Image.open(io.BytesIO(image_bytes))
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        bg = Image.new("RGBA", img.size, (255, 255, 255, 255))
        img = Image.alpha_composite(bg, img.convert("RGBA")).convert("RGB")
    else:
        img = img.convert("RGB")

    img = _trim_near_white_borders(img, threshold=248)

    canvas_size = 1000
    margin = max(10, min(150, int(round(canvas_size * max(0.0, float(padding_pct))))))
    inner = canvas_size - 2 * margin

    w, h = img.size
    scale = min(inner / max(1, w), inner / max(1, h))
    new_w = max(1, int(round(w * scale)))
    new_h = max(1, int(round(h * scale)))
    resized = img.resize((new_w, new_h), Image.Resampling.LANCZOS)

    canvas = Image.new("RGB", (canvas_size, canvas_size), (255, 255, 255))
    paste_x = (canvas_size - new_w) // 2
    paste_y = (canvas_size - new_h) // 2
    canvas.paste(resized, (paste_x, paste_y))

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")

    if fmt_u == "PNG":
        canvas.save(tmp_path, format="PNG", optimize=True)
    else:
        canvas.save(tmp_path, format="JPEG", quality=92, optimize=True, subsampling=0)
    tmp_path.replace(out_path)

    size_kb = round(out_path.stat().st_size / 1024.0, 1)
    return {
        "path": str(out_path),
        "width": canvas_size,
        "height": canvas_size,
        "size_kb": size_kb,
        "format": fmt_u,
    }
