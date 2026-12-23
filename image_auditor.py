import hashlib
import io
import math
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Tuple

try:
    import numpy as np
except ImportError:
    np = None

from PIL import Image

USER_AGENT = "Mozilla/5.0"


def detect_magic(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return "JPEG"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "PNG"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "WEBP"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "GIF"
    return "DESCONHECIDO"


def _to_rgb_on_white(img: Image.Image) -> Tuple[Image.Image, bool]:
    """
    Safely converts any PIL image (including RGBA/LA/palette PNGs with transparency)
    to RGB composited over pure white (#FFFFFF), returning (rgb_img, had_alpha).
    """
    has_alpha = (
        img.mode in ("RGBA", "LA")
        or (img.mode == "P" and "transparency" in img.info)
    )
    if has_alpha:
        rgba = img.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        composited = Image.alpha_composite(bg, rgba).convert("RGB")
        return composited, True
    return img.convert("RGB"), False


def compute_dhash(img: Image.Image, hash_size: int = 8) -> int:
    gray = img.convert("L").resize((hash_size + 1, hash_size), Image.Resampling.LANCZOS)
    if np is not None:
        arr = np.asarray(gray, dtype=np.int16)
        diff = arr[:, 1:] > arr[:, :-1]
        bits = diff.flatten()
        val = 0
        for b in bits:
            val = (val << 1) | int(bool(b))
        return val

    px = gray.tobytes()
    stride = hash_size + 1
    val = 0
    for r in range(hash_size):
        row_off = r * stride
        for c in range(hash_size):
            bit = 1 if px[row_off + c + 1] > px[row_off + c] else 0
            val = (val << 1) | bit
    return val


def hamming_distance(h1: int, h2: int) -> int:
    return (h1 ^ h2).bit_count()


def _compute_sharpness_blockiness_pil(rgb: Image.Image, bbox: Tuple[int, int, int, int]) -> Tuple[float, float]:
    min_x, min_y, max_x, max_y = bbox
    bw = max_x - min_x + 1
    bh = max_y - min_y + 1
    if bw < 24 or bh < 24:
        return 0.0, 1.0

    gray_crop = rgb.crop((min_x, min_y, max_x + 1, max_y + 1)).convert("L")
    # Downsample slightly if huge so pure-Python fallback stays fast
    if max(gray_crop.size) > 500:
        gray_crop.thumbnail((500, 500), Image.Resampling.BILINEAR)
    cw, ch = gray_crop.size
    if cw < 8 or ch < 8:
        return 0.0, 1.0
    g_bytes = gray_crop.tobytes()

    laps = []
    for y in range(1, ch - 1):
        row = y * cw
        up = (y - 1) * cw
        dn = (y + 1) * cw
        for x in range(1, cw - 1):
            v = -4.0 * g_bytes[row + x] + g_bytes[up + x] + g_bytes[dn + x] + g_bytes[row + x - 1] + g_bytes[row + x + 1]
            laps.append(v)
    if not laps:
        return 0.0, 1.0
    mean_l = sum(laps) / len(laps)
    var_l = sum((v - mean_l) ** 2 for v in laps) / len(laps)
    lap_std = math.sqrt(var_l)

    w, h = rgb.size
    ax0 = (min_x // 8) * 8
    ay0 = (min_y // 8) * 8
    ax1 = min(w, ((max_x // 8) + 1) * 8)
    ay1 = min(h, ((max_y // 8) + 1) * 8)
    sw, sh = ax1 - ax0, ay1 - ay0
    if sw < 24 or sh < 24:
        return round(lap_std, 2), 1.0

    sub_gray = rgb.crop((ax0, ay0, ax1, ay1)).convert("L")
    s_bytes = sub_gray.tobytes()
    b_sum = i_sum = 0.0
    b_cnt = i_cnt = 0

    for y in range(sh):
        row = y * sw
        for x in range(sw - 1):
            d = abs(s_bytes[row + x + 1] - s_bytes[row + x])
            if x % 8 == 7:
                b_sum += d
                b_cnt += 1
            else:
                i_sum += d
                i_cnt += 1

    for y in range(sh - 1):
        row = y * sw
        nxt = (y + 1) * sw
        is_b = (y % 8 == 7)
        for x in range(sw):
            d = abs(s_bytes[nxt + x] - s_bytes[row + x])
            if is_b:
                b_sum += d
                b_cnt += 1
            else:
                i_sum += d
                i_cnt += 1

    interior_mean = (i_sum / max(1, i_cnt)) + 1e-5
    boundary_mean = b_sum / max(1, b_cnt)
    blockiness = boundary_mean / interior_mean
    return round(lap_std, 2), round(blockiness, 3)


def compute_sharpness_and_blockiness(rgb_arr: Any, bbox: Tuple[int, int, int, int]) -> Tuple[float, float]:
    """Returns (laplacian_std, jpeg_blockiness_ratio)."""
    if np is None:
        return _compute_sharpness_blockiness_pil(rgb_arr, bbox)

    min_x, min_y, max_x, max_y = bbox
    crop = rgb_arr[min_y : max_y + 1, min_x : max_x + 1]
    if crop.shape[0] < 24 or crop.shape[1] < 24:
        return 0.0, 1.0

    gray = (
        0.299 * crop[:, :, 0].astype(np.float32)
        + 0.587 * crop[:, :, 1].astype(np.float32)
        + 0.114 * crop[:, :, 2].astype(np.float32)
    )

    lap = (
        -4.0 * gray[1:-1, 1:-1]
        + gray[:-2, 1:-1]
        + gray[2:, 1:-1]
        + gray[1:-1, :-2]
        + gray[1:-1, 2:]
    )
    lap_std = float(np.std(lap))

    ax0 = (min_x // 8) * 8
    ay0 = (min_y // 8) * 8
    ax1 = min(rgb_arr.shape[1], ((max_x // 8) + 1) * 8)
    ay1 = min(rgb_arr.shape[0], ((max_y // 8) + 1) * 8)
    sub = rgb_arr[ay0:ay1, ax0:ax1]
    if sub.shape[0] >= 24 and sub.shape[1] >= 24:
        sub_gray = (
            0.299 * sub[:, :, 0].astype(np.float32)
            + 0.587 * sub[:, :, 1].astype(np.float32)
            + 0.114 * sub[:, :, 2].astype(np.float32)
        )
        dx = np.abs(np.diff(sub_gray, axis=1))
        dy = np.abs(np.diff(sub_gray, axis=0))

        bx = dx[:, 7::8]
        ix = np.delete(dx, np.arange(7, dx.shape[1], 8), axis=1)
        by = dy[7::8, :]
        iy = np.delete(dy, np.arange(7, dy.shape[0], 8), axis=0)

        interior_mean = float((np.mean(ix) + np.mean(iy)) / 2.0) + 1e-5
        boundary_mean = float((np.mean(bx) + np.mean(by)) / 2.0)
        blockiness = boundary_mean / interior_mean
    else:
        blockiness = 1.0

    return round(lap_std, 2), round(blockiness, 3)


def _analyze_pixels_pil(rgb: Image.Image) -> Dict[str, Any]:
    w, h = rgb.size
    raw_bytes = rgb.tobytes()
    stride = w * 3

    border_pixels = []
    # Top and bottom rows
    for x in range(w):
        p_top = x * 3
        border_pixels.append((raw_bytes[p_top], raw_bytes[p_top + 1], raw_bytes[p_top + 2]))
        p_bot = (h - 1) * stride + x * 3
        border_pixels.append((raw_bytes[p_bot], raw_bytes[p_bot + 1], raw_bytes[p_bot + 2]))
    # Left and right cols
    for y in range(h):
        p_l = y * stride
        border_pixels.append((raw_bytes[p_l], raw_bytes[p_l + 1], raw_bytes[p_l + 2]))
        p_r = y * stride + (w - 1) * 3
        border_pixels.append((raw_bytes[p_r], raw_bytes[p_r + 1], raw_bytes[p_r + 2]))

    total_b = max(1, len(border_pixels))
    exact_cnt = sum(1 for r, g, b in border_pixels if r == 255 and g == 255 and b == 255)
    near_cnt = sum(1 for r, g, b in border_pixels if r >= 250 and g >= 250 and b >= 250)
    exact_white_pct = round(exact_cnt / total_b * 100.0, 1)
    near_white_pct = round(near_cnt / total_b * 100.0, 1)

    def _px(x: int, y: int) -> List[int]:
        p = y * stride + x * 3
        return [raw_bytes[p], raw_bytes[p + 1], raw_bytes[p + 2]]

    corners = [_px(0, 0), _px(w - 1, 0), _px(0, h - 1), _px(w - 1, h - 1)]

    # Fast bounding box via Pillow point/getbbox (pixel < 245 in any channel -> non-zero)
    mask = rgb.point(lambda v: 255 if v < 245 else 0).convert("L")
    bbox = mask.getbbox()
    return {
        "exact_white_pct": exact_white_pct,
        "near_white_pct": near_white_pct,
        "corners": corners,
        "bbox": (bbox[0], bbox[1], bbox[2] - 1, bbox[3] - 1) if bbox else None,
    }


def analyze_single_image_bytes(
    raw: bytes,
    index: int,
    url: str,
    alt: Any,
    cache_path: Path,
    variant_scope: str = "single",
) -> Dict[str, Any]:
    magic = detect_magic(raw)
    size_kb = round(len(raw) / 1024.0, 1)
    md5 = hashlib.md5(raw).hexdigest()

    issues: List[Dict[str, str]] = []

    try:
        img = Image.open(io.BytesIO(raw))
        img.load()
    except Exception as exc:
        return {
            "index": index,
            "url": url,
            "local_file": "",
            "filename": "",
            "magic": magic,
            "width": 0,
            "height": 0,
            "size_kb": size_kb,
            "variant_scope": variant_scope,
            "status": "ERRO",
            "issues": [{"severity": "critical", "msg": f"Arquivo de imagem inválido ou corrompido: {exc}"}],
        }

    w, h = img.size
    rgb, had_alpha = _to_rgb_on_white(img)

    # Save viewable JPEG copy in cache (avoid duplicate .raw when already JPEG)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    if magic == "JPEG":
        cache_path.write_bytes(raw)
    else:
        rgb.save(cache_path, format="JPEG", quality=92)

    # 1. Format check (JPEG required)
    if magic != "JPEG":
        extra = " com transparência" if had_alpha else ""
        issues.append({"severity": "critical", "msg": f"Formato {magic}{extra} (padrão Syma exige JPEG)."})

    # 2. Resolution check (1000x1000 required)
    if w != 1000 or h != 1000:
        sev = "critical" if (w < 800 or h < 800 or w != h) else "warning"
        issues.append({"severity": sev, "msg": f"Resolução {w}×{h}px (padrão exige 1000×1000px)."})

    # 3. White background & bounding box
    if np is not None:
        arr = np.asarray(rgb, dtype=np.uint8)
        top_row = arr[0, :, :]
        bot_row = arr[-1, :, :]
        left_col = arr[:, 0, :]
        right_col = arr[:, -1, :]
        border = np.concatenate([top_row, bot_row, left_col, right_col], axis=0)
        exact_white_pct = round(float(np.mean(np.all(border == 255, axis=1)) * 100.0), 1)
        near_white_pct = round(float(np.mean(np.all(border >= 250, axis=1)) * 100.0), 1)
        corners = [
            [int(arr[0, 0, 0]), int(arr[0, 0, 1]), int(arr[0, 0, 2])],
            [int(arr[0, -1, 0]), int(arr[0, -1, 1]), int(arr[0, -1, 2])],
            [int(arr[-1, 0, 0]), int(arr[-1, 0, 1]), int(arr[-1, 0, 2])],
            [int(arr[-1, -1, 0]), int(arr[-1, -1, 1]), int(arr[-1, -1, 2])],
        ]
        non_white = np.any(arr < 245, axis=2)
        ys, xs = np.where(non_white)
        bbox = (int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())) if len(xs) > 0 else None
        px_source = arr
    else:
        pil_res = _analyze_pixels_pil(rgb)
        exact_white_pct = pil_res["exact_white_pct"]
        near_white_pct = pil_res["near_white_pct"]
        corners = pil_res["corners"]
        bbox = pil_res["bbox"]
        px_source = rgb

    corners_pure_white = all(c == [255, 255, 255] for c in corners)
    corners_near_white = all(all(ch >= 248 for ch in c) for c in corners)

    if bbox is not None:
        min_x, min_y, max_x, max_y = bbox
        bw = max_x - min_x + 1
        bh = max_y - min_y + 1
        cx = (min_x + max_x) / 2.0
        cy = (min_y + max_y) / 2.0
        offset_x_pct = round((cx - (w - 1) / 2.0) / w * 100.0, 2)
        offset_y_pct = round((cy - (h - 1) / 2.0) / h * 100.0, 2)
        margins = {
            "left": min_x,
            "right": w - 1 - max_x,
            "top": min_y,
            "bottom": h - 1 - max_y,
        }
        fill_w_pct = round(bw / w * 100.0, 1)
        fill_h_pct = round(bh / h * 100.0, 1)
        touches_edges = [k for k, v in margins.items() if v <= 2]
        sharpness, blockiness = compute_sharpness_and_blockiness(px_source, bbox)
    else:
        offset_x_pct = offset_y_pct = 0.0
        margins = {"left": w, "right": w, "top": h, "bottom": h}
        fill_w_pct = fill_h_pct = 0.0
        touches_edges = []
        sharpness, blockiness = 0.0, 1.0
        issues.append({"severity": "critical", "msg": "Imagem totalmente branca ou sem objeto visível."})

    # Background evaluation
    bg_is_white = corners_near_white or near_white_pct >= 90.0
    if not bg_is_white:
        issues.append(
            {
                "severity": "critical",
                "msg": "Fundo não é branco (precisa de fundo branco puro).",
            }
        )
    elif not corners_pure_white and exact_white_pct < 90.0:
        issues.append(
            {
                "severity": "warning",
                "msg": "Fundo quase branco (fora do branco puro #FFFFFF).",
            }
        )

    # Only check subject margins / centering when background is actually white/near-white
    if bg_is_white and bbox is not None:
        if touches_edges:
            pt_names = {"left": "esquerda", "right": "direita", "top": "topo", "bottom": "base"}
            sides = ", ".join(pt_names[s] for s in touches_edges)
            issues.append(
                {
                    "severity": "warning",
                    "msg": f"Produto encostando na borda (lado: {sides}).",
                }
            )

        max_off = max(abs(offset_x_pct), abs(offset_y_pct))
        if max_off >= 5.0:
            issues.append(
                {
                    "severity": "critical",
                    "msg": "Produto muito descentralizado no quadro.",
                }
            )
        elif max_off >= 2.2:
            issues.append(
                {
                    "severity": "warning",
                    "msg": "Produto levemente fora do centro.",
                }
            )

        if max(fill_w_pct, fill_h_pct) < 45.0:
            issues.append(
                {
                    "severity": "warning",
                    "msg": "Produto muito pequeno no quadro.",
                }
            )

    # Quality / over-compression check: mensagens simples para leigo
    if magic == "JPEG" and w >= 1000 and h >= 1000 and size_kb <= 32.0 and (blockiness >= 1.26 or sharpness < 8.0):
        issues.append(
            {
                "severity": "warning",
                "msg": "Qualidade baixa (imagem leve demais ou com perda de nitidez).",
            }
        )
    if magic == "JPEG" and ((blockiness >= 1.26 and size_kb <= 35.0) or blockiness >= 1.55):
        issues.append(
            {
                "severity": "warning",
                "msg": "Qualidade ruim (imagem muito comprimida / quadriculada).",
            }
        )
    if sharpness < 5.5 and bbox is not None:
        issues.append(
            {
                "severity": "warning",
                "msg": "Imagem borrada ou com pouca nitidez.",
            }
        )

    # Alt text check
    alt_str = "" if alt is None else str(alt).strip()
    alt_issue = None
    if not alt_str:
        alt_issue = "Alt vazio (sem descrição SEO)."
    elif alt_str.startswith("{") and ("postgresId" in alt_str or "integrationId" in alt_str):
        alt_issue = "Alt com JSON bruto de migração."

    dhash = compute_dhash(rgb)

    severities = [i["severity"] for i in issues]
    if "critical" in severities:
        status = "ERRO"
    elif "warning" in severities:
        status = "ATENÇÃO"
    else:
        status = "OK"

    return {
        "index": index,
        "url": url,
        "local_file": str(cache_path),
        "filename": cache_path.name,
        "magic": magic,
        "had_alpha": had_alpha,
        "width": w,
        "height": h,
        "size_kb": size_kb,
        "md5": md5,
        "dhash": str(dhash),
        "exact_white_border_pct": exact_white_pct,
        "near_white_border_pct": near_white_pct,
        "corners": corners,
        "offset_x_pct": offset_x_pct,
        "offset_y_pct": offset_y_pct,
        "margins": margins,
        "fill_w_pct": fill_w_pct,
        "fill_h_pct": fill_h_pct,
        "touches_edges": touches_edges if bg_is_white else [],
        "sharpness": sharpness,
        "blockiness": blockiness,
        "alt": alt_str,
        "alt_issue": alt_issue,
        "variant_scope": variant_scope,
        "status": status,
        "issues": issues,
    }


def download_and_audit_images(
    sku: str,
    image_list: List[Dict[str, Any]],
    cache_dir: Path,
    force_refresh: bool = False,
) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    sku_dir = cache_dir / str(sku)
    sku_dir.mkdir(parents=True, exist_ok=True)

    for img in image_list:
        idx = img["index"]
        url = img["src"]
        alt = img.get("alt")
        variant_scope = img.get("variant_scope", "single")
        # Include short hash of the CDN URL (?v=...) so updated images on Shopify are ALWAYS re-downloaded
        url_hash = hashlib.md5(url.encode("utf-8")).hexdigest()[:8]
        out_jpg = sku_dir / f"img_{idx:02d}_{url_hash}.jpg"
        meta_bin = sku_dir / f"img_{idx:02d}_{url_hash}.raw"

        try:
            if not force_refresh and meta_bin.exists() and meta_bin.stat().st_size > 0:
                raw = meta_bin.read_bytes()
            elif not force_refresh and out_jpg.exists() and out_jpg.stat().st_size > 0:
                raw = out_jpg.read_bytes()
            else:
                req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(req, timeout=20) as resp:
                    raw = resp.read()
                if detect_magic(raw) != "JPEG":
                    meta_bin.write_bytes(raw)
        except Exception as exc:
            results.append(
                {
                    "index": idx,
                    "url": url,
                    "local_file": "",
                    "filename": "",
                    "variant_scope": variant_scope,
                    "download_failed": True,
                    "status": "INCONCLUSIVO",
                    "issues": [{"severity": "warning", "msg": f"Falha ao baixar imagem (erro de rede/CDN): {exc}"}],
                }
            )
            continue

        res = analyze_single_image_bytes(raw, idx, url, alt, out_jpg, variant_scope=variant_scope)
        results.append(res)

    # Detect exact duplicates or near-duplicates within the same gallery
    for i in range(len(results)):
        if not results[i].get("dhash"):
            continue
        h1 = int(results[i]["dhash"])
        for j in range(i + 1, len(results)):
            if not results[j].get("dhash"):
                continue
            if results[i].get("md5") == results[j].get("md5"):
                results[j]["issues"].append(
                    {"severity": "critical", "msg": f"Imagem 100% duplicada da foto #{results[i]['index']}."}
                )
                results[j]["status"] = "ERRO"
            else:
                dist = hamming_distance(h1, int(results[j]["dhash"]))
                if dist <= 4:
                    results[j]["issues"].append(
                        {
                            "severity": "warning",
                            "msg": f"Ângulo quase idêntico/redundante com a foto #{results[i]['index']} (similaridade alta).",
                        }
                    )
                    if results[j]["status"] == "OK":
                        results[j]["status"] = "ATENÇÃO"

    return results
