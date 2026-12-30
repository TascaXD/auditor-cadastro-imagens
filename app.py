import csv
import hashlib
import io
import json
import re
import secrets
import shutil
import threading
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from flask import Flask, Response, jsonify, render_template, request, send_file

from ai_auditor import (
    compute_ai_cache_key,
    estimate_batch_preview,
    estimate_cost_usd,
    run_gemini_audit,
)
from catalog_auditor import _recompute_statuses, audit_catalog_rules, recompute_combined_status
from image_auditor import download_and_audit_images
from image_enhancer import (
    DEFAULT_IMAGE_MODELS,
    ENHANCE_PRESETS,
    enhance_image_with_gemini,
    estimate_image_cost_usd,
    standardize_to_1000x1000,
)
from syma_ecosystem import (
    diff_painel_vs_vitrine,
    find_marketplace_dir,
    list_painel_lotes,
    load_local_catalog,
    load_painel_lote,
    lookup_sku_in_catalog,
)
from syma_scraper import fetch_sku_data

BASE_DIR = Path(__file__).resolve().parent
CACHE_DIR = BASE_DIR / "cache_images"
ENHANCED_OUT_DIR = BASE_DIR / "fotos_melhoradas"
BATCHES_DIR = BASE_DIR / "lotes_salvos"
RESULTS_FILE = BASE_DIR / "ultimo_lote.json"
BROWSER_QUEUE_FILE = BASE_DIR / "fila_navegador.json"
CONFIG_FILE = BASE_DIR / "config_local.json"
USAGE_FILE = BASE_DIR / "uso_mensal.json"

CACHE_DIR.mkdir(parents=True, exist_ok=True)
ENHANCED_OUT_DIR.mkdir(parents=True, exist_ok=True)
BATCHES_DIR.mkdir(parents=True, exist_ok=True)

app = Flask(__name__, template_folder=str(BASE_DIR / "templates"))
SESSION_TOKEN = secrets.token_urlsafe(24)

JOBS: Dict[str, Dict[str, Any]] = {}
JOB_CANCEL_EVENTS: Dict[str, threading.Event] = {}
STATE_LOCK = threading.Lock()
AUDIT_STORE: Dict[str, Dict[str, Any]] = {}
PAINEL_CONTEXT: Dict[str, Any] = {"lote_id": "", "ads_by_sku": {}, "receipts_by_sku": {}}
LOCAL_CATALOG_CACHE: Optional[Dict[str, Any]] = None


def _atomic_write_text(path: Path, text: str):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _get_json_body() -> Tuple[Optional[Dict[str, Any]], Any]:
    raw = request.get_data(cache=False, as_text=True)
    if not raw or not raw.strip():
        return {}, None
    try:
        parsed = json.loads(raw)
    except Exception:
        return None, (jsonify({"error": "JSON inválido no corpo da requisição."}), 400)
    if not isinstance(parsed, dict):
        return None, (jsonify({"error": "O corpo JSON deve ser um objeto."}), 400)
    return parsed, None


@app.before_request
def _security_guard():
    if request.method != "POST":
        return None

    host = (request.host or "").split(":")[0].lower()
    if host not in ("127.0.0.1", "localhost"):
        return jsonify({"error": "Host não autorizado."}), 403

    origin = request.headers.get("Origin")
    if origin:
        is_ext_route = request.path.startswith("/api/extension/")
        allowed_local = re.match(r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$", origin, flags=re.I)
        allowed_ext = is_ext_route and re.match(r"^(chrome|opera)-extension://[a-z0-9]+$", origin, flags=re.I)
        if not (allowed_local or allowed_ext):
            return jsonify({"error": "Origin não autorizada."}), 403

    token = request.headers.get("X-Auditor-Token", "")
    if not secrets.compare_digest(token, SESSION_TOKEN):
        return jsonify({"error": "Token de sessão inválido ou ausente."}), 403

    return None


def _get_local_catalog(force_reload: bool = False) -> Dict[str, Any]:
    global LOCAL_CATALOG_CACHE
    if LOCAL_CATALOG_CACHE is None or force_reload:
        cfg = _load_config()
        mdir = find_marketplace_dir(cfg.get("marketplace_dir", ""))
        LOCAL_CATALOG_CACHE = load_local_catalog(mdir)
    return LOCAL_CATALOG_CACHE


def _refresh_final_status(item: Dict[str, Any]):
    aud = item.get("audit") or {}
    local_st = aud.get("overall_status", "OK")
    aud["final_status"] = recompute_combined_status(local_st, item.get("ai"))
    item["audit"] = aud


def _load_saved_results():
    if RESULTS_FILE.exists():
        try:
            data = json.loads(RESULTS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for sku, it in data.items():
                    if isinstance(it, dict):
                        it.setdefault("reviewed", False)
                        _refresh_final_status(it)
                        AUDIT_STORE[sku] = it
        except Exception:
            pass


def _save_results():
    try:
        _atomic_write_text(RESULTS_FILE, json.dumps(AUDIT_STORE, indent=2, ensure_ascii=False))
    except Exception:
        pass


def _load_config() -> Dict[str, Any]:
    defaults = {
        "model": "gemini-3.5-flash-lite",
        "gemini_key": "",
        "monthly_limit_usd": 9.50,
        "marketplace_dir": "",
        "downloads_dir": str(Path.home() / "Downloads"),
    }
    if CONFIG_FILE.exists():
        try:
            loaded = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                for k in ("model", "gemini_key", "monthly_limit_usd", "marketplace_dir", "downloads_dir"):
                    if k in loaded and loaded[k] is not None:
                        defaults[k] = loaded[k]
        except Exception:
            pass
    return defaults


def _save_config(cfg: Dict[str, Any]):
    _atomic_write_text(CONFIG_FILE, json.dumps(cfg, indent=2, ensure_ascii=False))


def _current_month_key() -> str:
    return time.strftime("%Y-%m")


def _load_usage() -> Dict[str, Any]:
    month = _current_month_key()
    empty = {
        "month": month,
        "requests": 0,
        "prompt_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "estimated_usd": 0.0,
    }
    if USAGE_FILE.exists():
        try:
            data = json.loads(USAGE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("month") == month:
                return data
        except Exception:
            pass
    return empty


def _record_usage(prompt_tokens: int, output_tokens: int, cost_usd: float) -> Dict[str, Any]:
    u = _load_usage()
    u["requests"] += 1
    u["prompt_tokens"] += int(prompt_tokens or 0)
    u["output_tokens"] += int(output_tokens or 0)
    u["total_tokens"] += int((prompt_tokens or 0) + (output_tokens or 0))
    u["estimated_usd"] = round(float(u.get("estimated_usd", 0.0)) + float(cost_usd or 0.0), 6)
    _atomic_write_text(USAGE_FILE, json.dumps(u, indent=2, ensure_ascii=False))
    return u


def _has_running_job(kind: str) -> bool:
    for j in JOBS.values():
        if j.get("kind") == kind and j.get("status") == "running":
            return True
    return False


_load_saved_results()


def _parse_skus(raw_text: str) -> List[str]:
    tokens = re.split(r"[\s,;|\n\r]+", raw_text or "")
    seen = set()
    out = []
    for t in tokens:
        t = t.strip(" \\/")
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out


def _compute_content_signature(prod: Dict[str, Any], images: List[Dict[str, Any]]) -> str:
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


def _audit_one_sku(sku: str, force_refresh: bool = False) -> Dict[str, Any]:
    local_cat = _get_local_catalog()
    prod = fetch_sku_data(sku, local_catalog=local_cat)

    prev_item = None
    with STATE_LOCK:
        if sku in AUDIT_STORE:
            prev_item = AUDIT_STORE[sku]

    if not prod.get("found"):
        fetch_status = prod.get("fetch_status", "not_found")
        is_net_err = fetch_status == "network_error"
        status_label = "INCONCLUSIVO" if is_net_err else "ERRO CRÍTICO"
        action_msg = (
            "Verificar conexão/estabilidade da vitrine e conferir novamente."
            if is_net_err
            else "Verificar se o SKU está ativo/publicado na vitrine da Syma."
        )
        return {
            "sku": sku,
            "found": False,
            "fetch_status": fetch_status,
            "reviewed": False,
            "error": prod.get("error", "SKU não encontrado."),
            "product": {"sku": sku, "title": "(Erro de rede)" if is_net_err else "(Não encontrado)", "url": ""},
            "images": [],
            "audit": {
                "overall_status": status_label,
                "final_status": status_label,
                "image_status": status_label,
                "catalog_status": status_label,
                "image_summary_issues": [],
                "catalog_issues": [{"severity": "warning" if is_net_err else "critical", "msg": prod.get("error", "SKU não encontrado.")}],
                "actions": [action_msg],
            },
            "ai": None,
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }

    images = download_and_audit_images(sku, prod.get("images", []), CACHE_DIR, force_refresh=force_refresh)
    audit = audit_catalog_rules(prod, images)
    sig = _compute_content_signature(prod, images)

    # Check Painel de anúncios diff & INTERSIG receipt if available
    painel_ad = PAINEL_CONTEXT.get("ads_by_sku", {}).get(sku)
    painel_diff = diff_painel_vs_vitrine(painel_ad, prod)
    receipt = PAINEL_CONTEXT.get("receipts_by_sku", {}).get(sku)
    if painel_diff.get("has_painel") and not painel_diff.get("all_match"):
        bad_fields = [d["field"] for d in painel_diff["diffs"] if d["status"] != "ok"]
        audit["catalog_issues"].append(
            {
                "severity": "warning",
                "msg": f"Divergência entre Painel de anúncios e vitrine em: {', '.join(bad_fields)}.",
            }
        )
        audit["actions"] = list(dict.fromkeys((audit.get("actions") or []) + ["Sincronizar campos alterados no INTERSIG/Shopify com o Painel de anúncios."]))
        audit = _recompute_statuses(
            audit["catalog_issues"],
            audit["image_summary_issues"],
            images,
            audit["actions"],
        )

    prev_ai = None
    prev_reviewed = False
    review_invalidated = False
    ai_stale = False
    previous_ai = None
    history = list((prev_item or {}).get("history") or [])

    if prev_item and prev_item.get("found"):
        old_sig = prev_item.get("content_signature")
        if old_sig and old_sig != sig:
            # Conteúdo mudou: invalida revisão e arquiva IA antiga
            prev_reviewed = False
            review_invalidated = bool(prev_item.get("reviewed"))
            if prev_item.get("ai"):
                ai_stale = True
                previous_ai = prev_item.get("ai")
            history.append(
                {
                    "updated_at": prev_item.get("updated_at", ""),
                    "signature": old_sig,
                    "final_status": (prev_item.get("audit") or {}).get("final_status", ""),
                    "reviewed": bool(prev_item.get("reviewed", False)),
                }
            )
            history = history[-5:]
        else:
            prev_reviewed = bool(prev_item.get("reviewed", False))
            prev_ai = prev_item.get("ai")

    item = {
        "sku": sku,
        "found": True,
        "fetch_status": prod.get("fetch_status", "ok"),
        "content_signature": sig,
        "reviewed": prev_reviewed,
        "review_invalidated": review_invalidated,
        "ai_stale": ai_stale,
        "previous_ai": previous_ai,
        "history": history,
        "painel_diff": painel_diff,
        "intersig_receipt": receipt,
        "product": prod,
        "images": images,
        "audit": audit,
        "ai": prev_ai,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    _refresh_final_status(item)
    return item


def _check_cross_sku_duplicates():
    """Checks duplicate images across ALL loaded SKUs in AUDIT_STORE and recomputes statuses."""
    md5_map: Dict[str, List[str]] = {}
    had_dup_by_sku: Dict[str, bool] = {}

    for sku, it in AUDIT_STORE.items():
        if not it or not it.get("found"):
            continue
        had_dup = False
        for im in it.get("images", []):
            old_issues = im.get("issues", [])
            filtered = [
                iss for iss in old_issues if not iss.get("msg", "").startswith("Mesma foto usada em outro produto")
            ]
            if len(filtered) != len(old_issues):
                had_dup = True
            im["issues"] = filtered
            md5 = im.get("md5")
            if md5:
                md5_map.setdefault(md5, []).append(f"SKU {sku} (#{im['index']})")
        had_dup_by_sku[sku] = had_dup

    for sku, it in AUDIT_STORE.items():
        if not it or not it.get("found"):
            continue
        imgs = it.get("images", [])
        added_dup = False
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
                    added_dup = True
            if im.get("download_failed"):
                im["status"] = "INCONCLUSIVO"
            else:
                sevs = [x["severity"] for x in im.get("issues", [])]
                im["status"] = "ERRO" if "critical" in sevs else ("ATENÇÃO" if "warning" in sevs else "OK")

        if added_dup or had_dup_by_sku.get(sku):
            aud = it.get("audit", {})
            it["audit"] = _recompute_statuses(
                aud.get("catalog_issues", []),
                aud.get("image_summary_issues", []),
                imgs,
                aud.get("actions", []),
                url_issues=aud.get("url_issues", []),
                url_actions=aud.get("url_actions", []),
            )
            _refresh_final_status(it)


def _run_batch_job(job_id: str, skus: List[str], force_refresh: bool = False):
    job = JOBS[job_id]
    cancel_ev = JOB_CANCEL_EVENTS[job_id]

    try:
        for sku in skus:
            if cancel_ev.is_set():
                job["stopped_reason"] = f"⏹ Fila interrompida pelo usuário ({job['done']}/{job['total']} concluídos)."
                break
            job["current"] = sku
            try:
                res = _audit_one_sku(sku, force_refresh=force_refresh)
                with STATE_LOCK:
                    AUDIT_STORE[sku] = res
                    job["done"] += 1
                    _save_results()
            except Exception as exc:
                with STATE_LOCK:
                    job["errors"][sku] = str(exc)
                    job["done"] += 1

        with STATE_LOCK:
            _check_cross_sku_duplicates()
            _save_results()
    finally:
        job["status"] = "completed"


def _is_billing_or_quota_error(msg: str) -> bool:
    low = (msg or "").lower()
    return any(
        k in low
        for k in (
            "http 402",
            "payment required",
            "insufficient_quota",
            "billing",
            "credit",
            "exceeded your current quota",
            "resource_exhausted",
        )
    )


def _get_downloads_dir() -> Path:
    cfg = _load_config()
    raw = str(cfg.get("downloads_dir") or "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return (Path.home() / "Downloads").resolve()


def _safe_sku(sku: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_\-]", "", str(sku or "").strip())


def _is_within_dir(target: Path, base: Path) -> bool:
    try:
        target.resolve().relative_to(base.resolve())
        return True
    except Exception:
        return False


def _run_ai_job(
    job_id: str,
    skus: List[str],
    model: str,
    api_key: str,
    check_images: bool,
    check_manufacturer: bool,
    monthly_limit_usd: float,
    mode: str = "economico",
    force_reanalyze: bool = False,
):
    job = JOBS[job_id]
    cancel_ev = JOB_CANCEL_EVENTS[job_id]
    stop_flag = threading.Event()
    reserved_usd = 0.0
    reserve_per_call = 0.02
    mode_n = "completo" if str(mode or "").strip().lower() == "completo" else "economico"

    def process_sku(sku: str):
        nonlocal reserved_usd
        if cancel_ev.is_set() or stop_flag.is_set():
            return

        reserved_here = False
        start_sig = None
        cache_key = ""
        with STATE_LOCK:
            it = AUDIT_STORE.get(sku)
            if not it or not it.get("found"):
                job["done"] += 1
                return

            cache_key = compute_ai_cache_key(it, mode_n, model, check_images, check_manufacturer)
            existing_ai = it.get("ai")
            if (
                not force_reanalyze
                and isinstance(existing_ai, dict)
                and existing_ai.get("cache_key") == cache_key
                and not it.get("ai_stale")
            ):
                job["cached_hits"] = job.get("cached_hits", 0) + 1
                job["done"] += 1
                return

            cur_usage = _load_usage()
            if cur_usage["estimated_usd"] + reserved_usd >= monthly_limit_usd:
                if not job.get("stopped_reason"):
                    job["stopped_reason"] = (
                        f"🔒 Trava de segurança atingida: gasto estimado + reserva "
                        f"(US$ {cur_usage['estimated_usd'] + reserved_usd:.2f}) atingiu o teto de US$ {monthly_limit_usd:.2f}. "
                        f"Fila interrompida automaticamente antes do SKU {sku}."
                    )
                stop_flag.set()
                return
            reserved_usd += reserve_per_call
            reserved_here = True
            start_sig = it.get("content_signature")
            job["current"] = sku

        try:
            ai_res = run_gemini_audit(
                it,
                api_key,
                model,
                check_images,
                check_manufacturer,
                mode=mode_n,
            )
            u = ai_res.get("usage", {})
            billable_out = u.get("billable_output_tokens") or (
                u.get("output_tokens", 0) + u.get("thinking_tokens", 0)
            )
            call_cost = estimate_cost_usd(
                model,
                u.get("prompt_tokens", 0),
                billable_out,
            )
            ai_res["estimated_cost_usd"] = call_cost
            ai_res["cache_key"] = cache_key
            ai_res["mode"] = mode_n

            with STATE_LOCK:
                if reserved_here:
                    reserved_usd = max(0.0, reserved_usd - reserve_per_call)
                    reserved_here = False
                _record_usage(u.get("prompt_tokens", 0), billable_out, call_cost)
                cur_it = AUDIT_STORE.get(sku)
                if cur_it and cur_it.get("content_signature") == start_sig:
                    cur_it["ai"] = ai_res
                    cur_it["ai_stale"] = False
                    _refresh_final_status(cur_it)
                    _save_results()
                else:
                    job["errors"][sku] = "Cadastro alterado durante execução da IA; resultado antigo descartado."
                job["total_tokens"] += u.get("total_tokens", 0)
                job["session_cost_usd"] = round(job.get("session_cost_usd", 0.0) + call_cost, 6)
                job["done"] += 1
        except Exception as exc:
            err_str = str(exc)
            with STATE_LOCK:
                if reserved_here:
                    reserved_usd = max(0.0, reserved_usd - reserve_per_call)
                    reserved_here = False
                job["errors"][sku] = err_str
                job["done"] += 1
                if _is_billing_or_quota_error(err_str):
                    if not job.get("stopped_reason"):
                        job["stopped_reason"] = (
                            f"🛑 Parada imediata por limite/saldo da API no SKU {sku}: {err_str[:220]}"
                        )
                    stop_flag.set()
        finally:
            if reserved_here:
                with STATE_LOCK:
                    reserved_usd = max(0.0, reserved_usd - reserve_per_call)

    try:
        with ThreadPoolExecutor(max_workers=2) as ex:
            futures = []
            for sku in skus:
                if cancel_ev.is_set() or stop_flag.is_set():
                    break
                futures.append(ex.submit(process_sku, sku))
            for fut in as_completed(futures):
                try:
                    fut.result()
                except Exception:
                    pass
    finally:
        if cancel_ev.is_set() and not job.get("stopped_reason"):
            job["stopped_reason"] = f"⏹ Fila de IA interrompida pelo usuário ({job['done']}/{job['total']} concluídos)."
        job["status"] = "completed"


@app.route("/")
def index():
    html = render_template("index.html", session_token=SESSION_TOKEN)
    resp = Response(html, mimetype="text/html")
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


@app.route("/api/state", methods=["GET"])
def api_state():
    with STATE_LOCK:
        items = list(AUDIT_STORE.values())
        usage = _load_usage()
    cfg = _load_config()
    cat = _get_local_catalog()
    safe_cfg = {
        "model": cfg.get("model", "gemini-3.5-flash-lite"),
        "has_gemini_key": bool(cfg.get("gemini_key")),
        "monthly_limit_usd": float(cfg.get("monthly_limit_usd", 9.50)),
        "downloads_dir": str(_get_downloads_dir()),
        "catalog_loaded": bool(cat.get("loaded")),
        "catalog_skus": cat.get("unique_skus", 0),
        "catalog_dups": cat.get("duplicate_skus", 0),
        "image_models": DEFAULT_IMAGE_MODELS,
        "enhance_presets": [{"id": k, "label": v["label"]} for k, v in ENHANCE_PRESETS.items()],
    }
    batches = _list_batches()
    return jsonify(
        {
            "items": items,
            "config": safe_cfg,
            "monthly_usage": usage,
            "batches": batches,
            "painel_lote": PAINEL_CONTEXT.get("lote_id", ""),
        }
    )


@app.route("/api/painel_lotes", methods=["GET"])
def api_painel_lotes():
    cfg = _load_config()
    mdir = find_marketplace_dir(cfg.get("marketplace_dir", ""))
    return jsonify({"lotes": list_painel_lotes(mdir)})


@app.route("/api/painel_lotes/import", methods=["POST"])
def api_import_painel_lote():
    if _has_running_job("local"):
        return jsonify({"error": "Já existe uma auditoria local em andamento."}), 409
    body, err = _get_json_body()
    if err:
        return err
    lote_id = str(body.get("lote_id") or "").strip()
    if not lote_id:
        return jsonify({"error": "Selecione um lote do Painel de anúncios."}), 400

    cfg = _load_config()
    mdir = find_marketplace_dir(cfg.get("marketplace_dir", ""))
    lote = load_painel_lote(mdir, lote_id)
    if not lote.get("found") or not lote.get("skus"):
        return jsonify({"error": "Lote não encontrado ou sem SKUs válidos."}), 404

    PAINEL_CONTEXT["lote_id"] = lote["id"]
    PAINEL_CONTEXT["ads_by_sku"] = lote["ads_by_sku"]
    PAINEL_CONTEXT["receipts_by_sku"] = lote["receipts_by_sku"]

    skus = lote["skus"]
    job_id = "loc_" + str(uuid.uuid4())[:8]
    JOBS[job_id] = {
        "id": job_id,
        "kind": "local",
        "status": "running",
        "total": len(skus),
        "done": 0,
        "current": "",
        "errors": {},
        "stopped_reason": "",
    }
    JOB_CANCEL_EVENTS[job_id] = threading.Event()
    t = threading.Thread(target=_run_batch_job, args=(job_id, skus, False), daemon=True)
    t.start()
    return jsonify({"job_id": job_id, "total": len(skus), "skus": skus, "lote_id": lote["id"]})


@app.route("/api/usage/reset", methods=["POST"])
def api_reset_usage():
    with STATE_LOCK:
        u = {
            "month": _current_month_key(),
            "requests": 0,
            "prompt_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "estimated_usd": 0.0,
        }
        _atomic_write_text(USAGE_FILE, json.dumps(u, indent=2, ensure_ascii=False))
    return jsonify({"ok": True, "monthly_usage": u})


@app.route("/api/review/<sku>", methods=["POST"])
def api_toggle_review(sku: str):
    body, err = _get_json_body()
    if err:
        return err
    with STATE_LOCK:
        if sku not in AUDIT_STORE:
            return jsonify({"error": "SKU não encontrado."}), 404
        AUDIT_STORE[sku]["reviewed"] = bool(body.get("reviewed", False))
        AUDIT_STORE[sku]["review_invalidated"] = False
        _save_results()
        val = AUDIT_STORE[sku]["reviewed"]
    return jsonify({"ok": True, "sku": sku, "reviewed": val})


@app.route("/api/photo/approve/<sku>/<int:image_index>", methods=["POST"])
def api_approve_photo(sku: str, image_index: int):
    body, err = _get_json_body()
    if err:
        return err
    approved = bool(body.get("approved", True))
    with STATE_LOCK:
        item = AUDIT_STORE.get(sku)
        if not item:
            return jsonify({"error": "SKU não encontrado."}), 404
        target = None
        for im in item.get("images") or []:
            if int(im.get("index") or 0) == image_index:
                target = im
                break
        if target is None:
            return jsonify({"error": "Foto não encontrada."}), 404
        target["operator_ok"] = approved
        _save_results()
    return jsonify({"ok": True, "sku": sku, "image_index": image_index, "operator_ok": approved})


def _list_batches() -> List[Dict[str, Any]]:
    out = []
    for f in sorted(BATCHES_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            count = len(d) if isinstance(d, dict) else 0
        except Exception:
            count = 0
        out.append({"id": f.stem, "name": f.stem, "count": count})
    return out


@app.route("/api/batches/save", methods=["POST"])
def api_save_batch():
    body, err = _get_json_body()
    if err:
        return err
    raw_name = (body.get("name") or "").strip() or time.strftime("Lote_%Y-%m-%d_%H%M")
    safe_name = re.sub(r"[^a-zA-Z0-9_\-\s]", "", raw_name).strip().replace(" ", "_")[:60]
    if not safe_name:
        safe_name = time.strftime("Lote_%Y-%m-%d_%H%M")
    with STATE_LOCK:
        if not AUDIT_STORE:
            return jsonify({"error": "Não há SKUs carregados para salvar."}), 400
        out_path = BATCHES_DIR / f"{safe_name}.json"
        _atomic_write_text(out_path, json.dumps(AUDIT_STORE, indent=2, ensure_ascii=False))
    return jsonify({"ok": True, "name": safe_name, "batches": _list_batches()})


@app.route("/api/batches/load", methods=["POST"])
def api_load_batch():
    body, err = _get_json_body()
    if err:
        return err
    safe_name = Path(body.get("name") or "").name
    path = BATCHES_DIR / f"{safe_name}.json"
    if not path.exists():
        return jsonify({"error": "Lote não encontrado."}), 404
    data = json.loads(path.read_text(encoding="utf-8"))
    with STATE_LOCK:
        AUDIT_STORE.clear()
        for sku, it in data.items():
            if isinstance(it, dict):
                it.setdefault("reviewed", False)
                _refresh_final_status(it)
                AUDIT_STORE[sku] = it
        _save_results()
    return jsonify({"ok": True, "count": len(AUDIT_STORE)})


@app.route("/api/batches/delete", methods=["POST"])
def api_delete_batch():
    body, err = _get_json_body()
    if err:
        return err
    safe_name = Path(body.get("name") or "").name
    path = BATCHES_DIR / f"{safe_name}.json"
    if path.exists():
        path.unlink()
    return jsonify({"ok": True, "batches": _list_batches()})


@app.route("/api/gemini_models", methods=["POST"])
def api_list_gemini_models():
    body, err = _get_json_body()
    if err:
        return err
    cfg = _load_config()
    api_key = (body.get("api_key") or "").strip() or cfg.get("gemini_key", "")
    if not api_key:
        return jsonify({"error": "Informe ou salve sua chave Gemini API primeiro."}), 400
    try:
        url = "https://generativelanguage.googleapis.com/v1beta/models"
        req = urllib.request.Request(url, headers={"x-goog-api-key": api_key})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        models = []
        for m in data.get("models", []):
            methods = m.get("supportedGenerationMethods", [])
            if "generateContent" in methods:
                name = m.get("name", "").replace("models/", "")
                if "gemini" in name.lower():
                    models.append({"id": name, "display": m.get("displayName", name)})
        return jsonify({"models": models})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/clear", methods=["POST"])
def api_clear():
    if _has_running_job("local") or _has_running_job("ai"):
        return jsonify({"error": "Pare a fila em andamento antes de limpar a lista."}), 409
    with STATE_LOCK:
        AUDIT_STORE.clear()
        _save_results()
    return jsonify({"ok": True})


@app.route("/api/reset_all", methods=["POST"])
def api_reset_all():
    """
    Limpa resultados atuais, fila da extensão, lotes salvos e cache de imagens
    para começar do zero. Preserva config_local.json (chave API) e uso_mensal.json.
    """
    if _has_running_job("local") or _has_running_job("ai"):
        return jsonify({"error": "Pare a fila em andamento antes de limpar tudo."}), 409
    body, err = _get_json_body()
    if err:
        return err
    clear_batches = bool(body.get("clear_batches", True))
    clear_cache = bool(body.get("clear_cache", True))

    removed_batches = 0
    removed_cache = 0
    with STATE_LOCK:
        AUDIT_STORE.clear()
        _save_results()
        PAINEL_CONTEXT.update({"lote_id": "", "ads_by_sku": {}, "receipts_by_sku": {}})

        if BROWSER_QUEUE_FILE.exists():
            try:
                BROWSER_QUEUE_FILE.unlink()
            except Exception:
                pass

        if clear_batches and BATCHES_DIR.exists():
            for f in list(BATCHES_DIR.glob("*.json")):
                try:
                    f.unlink()
                    removed_batches += 1
                except Exception:
                    pass

        if clear_cache and CACHE_DIR.exists():
            for entry in list(CACHE_DIR.iterdir()):
                try:
                    if entry.is_dir():
                        shutil.rmtree(entry, ignore_errors=True)
                    else:
                        entry.unlink()
                    removed_cache += 1
                except Exception:
                    pass

    return jsonify(
        {
            "ok": True,
            "removed_batches": removed_batches,
            "removed_cache": removed_cache,
        }
    )


@app.route("/api/config", methods=["POST"])
def api_save_config():
    body, err = _get_json_body()
    if err:
        return err
    cfg = _load_config()
    if "model" in body:
        cfg["model"] = str(body["model"]).strip()
    if body.get("gemini_key"):
        cfg["gemini_key"] = str(body["gemini_key"]).strip()
    if "monthly_limit_usd" in body and body["monthly_limit_usd"] is not None:
        try:
            lim = max(0.50, min(100.0, float(body["monthly_limit_usd"])))
            cfg["monthly_limit_usd"] = round(lim, 2)
        except Exception:
            pass
    if "downloads_dir" in body and body["downloads_dir"] is not None:
        cfg["downloads_dir"] = str(body["downloads_dir"]).strip()
    _save_config(cfg)
    return jsonify(
        {
            "ok": True,
            "has_gemini_key": bool(cfg.get("gemini_key")),
            "downloads_dir": str(_get_downloads_dir()),
        }
    )


@app.route("/api/audit", methods=["POST"])
def api_start_audit():
    if _has_running_job("local"):
        return jsonify({"error": "Já existe uma auditoria local em andamento."}), 409
    body, err = _get_json_body()
    if err:
        return err
    skus = _parse_skus(body.get("skus_text", ""))
    force_refresh = bool(body.get("force_refresh", False))
    if not skus:
        return jsonify({"error": "Cole pelo menos 1 SKU válido."}), 400

    job_id = "loc_" + str(uuid.uuid4())[:8]
    JOBS[job_id] = {
        "id": job_id,
        "kind": "local",
        "status": "running",
        "total": len(skus),
        "done": 0,
        "current": "",
        "errors": {},
        "stopped_reason": "",
    }
    JOB_CANCEL_EVENTS[job_id] = threading.Event()
    t = threading.Thread(target=_run_batch_job, args=(job_id, skus, force_refresh), daemon=True)
    t.start()
    return jsonify({"job_id": job_id, "total": len(skus), "skus": skus})


@app.route("/api/ai_preview", methods=["POST"])
def api_ai_preview():
    body, err = _get_json_body()
    if err:
        return err
    skus = body.get("skus", [])
    if not isinstance(skus, list):
        return jsonify({"error": "Campo 'skus' deve ser uma lista."}), 400
    cfg = _load_config()
    model = (body.get("model") or cfg.get("model") or "gemini-3.5-flash-lite").strip()
    mode = "completo" if str(body.get("mode") or "").strip().lower() == "completo" else "economico"
    check_images = bool(body.get("check_images", True))
    check_manufacturer = bool(body.get("check_manufacturer", mode == "completo"))
    force_reanalyze = bool(body.get("force_reanalyze", False))

    with STATE_LOCK:
        items = [AUDIT_STORE[s] for s in skus if s in AUDIT_STORE and AUDIT_STORE[s].get("found")]
        usage = _load_usage()
    if not items:
        return jsonify({"error": "Nenhum SKU válido selecionado."}), 400

    preview = estimate_batch_preview(
        items,
        mode=mode,
        model=model,
        check_images=check_images,
        check_manufacturer=check_manufacturer,
        force_reanalyze=force_reanalyze,
    )
    monthly_limit = float(cfg.get("monthly_limit_usd", 9.50))
    projected = round(float(usage.get("estimated_usd", 0.0)) + float(preview["estimated_cost_usd"]), 6)
    preview["monthly_usage"] = usage
    preview["monthly_limit_usd"] = monthly_limit
    preview["projected_monthly_usd"] = projected
    preview["would_exceed_limit"] = preview["to_send"] > 0 and projected > monthly_limit
    preview["already_at_limit"] = float(usage.get("estimated_usd", 0.0)) >= monthly_limit
    return jsonify({"ok": True, **preview})


@app.route("/api/ai_audit", methods=["POST"])
def api_run_ai():
    if _has_running_job("ai"):
        return jsonify({"error": "Já existe uma fila de IA em andamento. Aguarde ou clique em Parar Fila."}), 409

    body, err = _get_json_body()
    if err:
        return err
    skus = body.get("skus", [])
    if not isinstance(skus, list):
        return jsonify({"error": "Campo 'skus' deve ser uma lista."}), 400
    cfg = _load_config()
    model = (body.get("model") or cfg.get("model") or "gemini-3.5-flash-lite").strip()
    mode = "completo" if str(body.get("mode") or "").strip().lower() == "completo" else "economico"
    check_images = bool(body.get("check_images", True))
    check_manufacturer = bool(body.get("check_manufacturer", mode == "completo"))
    force_reanalyze = bool(body.get("force_reanalyze", False))

    with STATE_LOCK:
        valid_skus = [s for s in skus if s in AUDIT_STORE and AUDIT_STORE[s].get("found")]
        items_sel = [AUDIT_STORE[s] for s in valid_skus]
        cur_usage = _load_usage()
    if not valid_skus:
        return jsonify({"error": "Nenhum SKU válido selecionado."}), 400

    preview = estimate_batch_preview(
        items_sel,
        mode=mode,
        model=model,
        check_images=check_images,
        check_manufacturer=check_manufacturer,
        force_reanalyze=force_reanalyze,
    )
    monthly_limit_usd = float(cfg.get("monthly_limit_usd", 9.50))
    if preview["to_send"] > 0 and cur_usage["estimated_usd"] >= monthly_limit_usd:
        return (
            jsonify(
                {
                    "error": (
                        f"🔒 Trava mensal ativa! Gasto estimado neste mês "
                        f"(US$ {cur_usage['estimated_usd']:.2f}) já atingiu o teto configurado "
                        f"de US$ {monthly_limit_usd:.2f}. Nenhuma chamada foi enviada."
                    )
                }
            ),
            402,
        )

    api_key = (body.get("api_key") or "").strip() or cfg.get("gemini_key", "")
    if preview["to_send"] > 0 and not api_key:
        return jsonify({"error": "Informe a chave da Gemini API nas configurações."}), 400

    job_id = "ai_" + str(uuid.uuid4())[:8]
    JOBS[job_id] = {
        "id": job_id,
        "kind": "ai",
        "status": "running",
        "total": len(valid_skus),
        "done": 0,
        "cached_hits": 0,
        "current": "",
        "errors": {},
        "total_tokens": 0,
        "session_cost_usd": 0.0,
        "stopped_reason": "",
    }
    JOB_CANCEL_EVENTS[job_id] = threading.Event()
    t = threading.Thread(
        target=_run_ai_job,
        args=(
            job_id,
            valid_skus,
            model,
            api_key,
            check_images,
            check_manufacturer,
            monthly_limit_usd,
            mode,
            force_reanalyze,
        ),
        daemon=True,
    )
    t.start()
    return jsonify({"job_id": job_id, "total": len(valid_skus), "preview": preview})


@app.route("/api/job/<job_id>/cancel", methods=["POST"])
def api_cancel_job(job_id: str):
    ev = JOB_CANCEL_EVENTS.get(job_id)
    if not ev:
        return jsonify({"error": "Job não encontrado."}), 404
    ev.set()
    return jsonify({"ok": True})


@app.route("/api/job/<job_id>", methods=["GET"])
def api_job_status(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        return jsonify({"error": "Job não encontrado."}), 404
    return jsonify(
        {
            "id": job["id"],
            "kind": job.get("kind", ""),
            "status": job["status"],
            "total": job["total"],
            "done": job["done"],
            "cached_hits": job.get("cached_hits", 0),
            "current": job["current"],
            "errors": job.get("errors", {}),
            "total_tokens": job.get("total_tokens", 0),
            "session_cost_usd": job.get("session_cost_usd", 0.0),
            "stopped_reason": job.get("stopped_reason", ""),
        }
    )


@app.route("/images/<sku>/<filename>")
def serve_cached_image(sku: str, filename: str):
    safe_sku = _safe_sku(sku)
    safe_fn = Path(filename).name
    path = CACHE_DIR / safe_sku / safe_fn
    if not path.exists():
        return "Not found", 404
    return send_file(path, mimetype="image/jpeg")


@app.route("/enhanced/<sku>/<filename>")
def serve_enhanced_preview(sku: str, filename: str):
    safe_sku = _safe_sku(sku)
    safe_fn = Path(filename).name
    path = CACHE_DIR / safe_sku / "enhanced" / safe_fn
    if not path.exists():
        return "Not found", 404
    mime = "image/png" if safe_fn.lower().endswith(".png") else "image/jpeg"
    return send_file(path, mimetype=mime)


@app.route("/saved_enhanced/<sku>/<filename>")
def serve_saved_enhanced(sku: str, filename: str):
    safe_sku = _safe_sku(sku)
    safe_fn = Path(filename).name
    path = ENHANCED_OUT_DIR / safe_sku / safe_fn
    if not path.exists():
        return "Not found", 404
    mime = "image/png" if safe_fn.lower().endswith(".png") else "image/jpeg"
    return send_file(path, mimetype=mime, as_attachment=bool(request.args.get("dl")))


@app.route("/api/local_photo_folders", methods=["GET"])
def api_local_photo_folders():
    dl_dir = _get_downloads_dir()
    if not dl_dir.exists() or not dl_dir.is_dir():
        return jsonify({"ok": True, "downloads_dir": str(dl_dir), "exists": False, "folders": []})
    img_exts = {".jpg", ".jpeg", ".png", ".webp"}
    folders = []
    try:
        entries = sorted(
            (p for p in dl_dir.iterdir() if p.is_dir()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except Exception:
        entries = []

    for p in entries:
        m = re.match(r"^(\d{3,8})(?:\b|[\s_\-])", p.name)
        if not m:
            continue
        sku = m.group(1)
        try:
            imgs = [f for f in p.iterdir() if f.is_file() and f.suffix.lower() in img_exts]
        except Exception:
            imgs = []
        folders.append(
            {
                "sku": sku,
                "folder_name": p.name,
                "images_count": len(imgs),
            }
        )
        if len(folders) >= 100:
            break
    return jsonify({"ok": True, "downloads_dir": str(dl_dir), "exists": True, "folders": folders})


@app.route("/api/extension/prepare_queue", methods=["POST"])
def api_extension_prepare_queue():
    body, err = _get_json_body()
    if err:
        return err
    lote_id = str(body.get("lote_id") or "").strip()
    skus_text = str(body.get("skus_text") or "")
    label = str(body.get("label") or "").strip()

    skus: List[str] = []
    if lote_id:
        cfg = _load_config()
        mdir = find_marketplace_dir(cfg.get("marketplace_dir", ""))
        lote = load_painel_lote(mdir, lote_id)
        if not lote.get("found") or not lote.get("skus"):
            return jsonify({"error": "Lote do Painel não encontrado ou sem SKUs válidos."}), 404
        with STATE_LOCK:
            PAINEL_CONTEXT["lote_id"] = lote["id"]
            PAINEL_CONTEXT["ads_by_sku"] = lote.get("ads_by_sku") or {}
            PAINEL_CONTEXT["receipts_by_sku"] = lote.get("receipts_by_sku") or {}
        skus = list(lote["skus"])
        if not label:
            label = f"Painel: {lote['id']}"
    else:
        skus = _parse_skus(skus_text)
        if not label:
            label = f"Fila manual ({len(skus)} SKUs)"

    if not skus:
        return jsonify({"error": "Informe ao menos 1 SKU ou selecione um lote do Painel."}), 400

    local_cat = _get_local_catalog()
    items = []
    for sku in skus:
        lk = lookup_sku_in_catalog(local_cat, sku)
        handle = lk.get("handle", "") if (lk.get("found") and not lk.get("ambiguous")) else ""
        items.append({"sku": sku, "handle": handle})

    payload = {
        "lote_id": lote_id,
        "label": label,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "items": items,
    }
    _atomic_write_text(BROWSER_QUEUE_FILE, json.dumps(payload, indent=2, ensure_ascii=False))
    return jsonify({"ok": True, "total": len(items), "lote_id": lote_id, "label": label, "items": items})


@app.route("/api/image_enhance", methods=["POST"])
def api_image_enhance():
    body, err = _get_json_body()
    if err:
        return err
    sku = str(body.get("sku") or "").strip()
    if not sku:
        return jsonify({"error": "SKU inválido."}), 400
    try:
        image_index = int(body.get("image_index") or 1)
    except Exception:
        return jsonify({"error": "image_index inválido."}), 400

    raw_models = body.get("models")
    if isinstance(raw_models, list):
        models = [str(m).strip() for m in raw_models if str(m).strip()]
    else:
        models = []
    if not models:
        models = ["gemini-nano-banana-2.1"]
    # Limita a no máximo 2 modelos por solicitação para controle de custo
    models = list(dict.fromkeys(models))[:2]

    preset = str(body.get("preset") or "white_studio").strip()
    custom_prompt = str(body.get("custom_prompt") or "").strip()

    with STATE_LOCK:
        it = AUDIT_STORE.get(sku)
        if not it or not it.get("found"):
            return jsonify({"error": f"SKU '{sku}' não encontrado no Auditor."}), 404
        img_rec = next((im for im in (it.get("images") or []) if int(im.get("index") or 0) == image_index), None)
        if not img_rec:
            return jsonify({"error": f"Foto #{image_index} não encontrada para o SKU '{sku}'."}), 404
        local_file = img_rec.get("local_file")
        orig_filename = img_rec.get("filename")

    if not local_file or not Path(local_file).exists():
        return jsonify({"error": "Arquivo local da foto original não está no cache."}), 404

    cfg = _load_config()
    api_key = (body.get("api_key") or "").strip() or cfg.get("gemini_key", "")
    monthly_limit = float(cfg.get("monthly_limit_usd", 9.50))

    with STATE_LOCK:
        cur_usage = _load_usage()
    if float(cur_usage.get("estimated_usd", 0.0)) >= monthly_limit:
        return (
            jsonify(
                {
                    "error": (
                        f"🔒 Trava mensal ativa! Gasto estimado neste mês "
                        f"(US$ {cur_usage['estimated_usd']:.2f}) já atingiu o teto de US$ {monthly_limit:.2f}."
                    )
                }
            ),
            402,
        )
    if not api_key:
        return jsonify({"error": "Informe ou salve sua chave Gemini API nas configurações."}), 400

    safe_sku = _safe_sku(sku)
    enh_dir = CACHE_DIR / safe_sku / "enhanced"
    enh_dir.mkdir(parents=True, exist_ok=True)
    ts = int(time.time())

    results = []
    for m in models:
        with STATE_LOCK:
            cur_usage = _load_usage()
        est_cost = estimate_image_cost_usd(m)
        if float(cur_usage.get("estimated_usd", 0.0)) + est_cost > monthly_limit and float(cur_usage.get("estimated_usd", 0.0)) >= monthly_limit:
            results.append(
                {
                    "model": m,
                    "ok": False,
                    "error": f"Trava mensal atingida (teto US$ {monthly_limit:.2f}). Modelo não chamado.",
                    "estimated_cost_usd": 0.0,
                }
            )
            continue

        try:
            gen = enhance_image_with_gemini(
                Path(local_file),
                api_key=api_key,
                model=m,
                preset=preset,
                custom_prompt=custom_prompt,
            )
            safe_model = re.sub(r"[^a-zA-Z0-9_\-]", "_", m)[:40]
            ext = ".png" if "png" in str(gen.get("mime_type") or "").lower() else ".jpg"
            preview_file = f"img{image_index}_{safe_model}_{ts}{ext}"
            out_file = enh_dir / preview_file
            tmp_out = out_file.with_suffix(out_file.suffix + ".tmp")
            tmp_out.write_bytes(gen["image_bytes"])
            tmp_out.replace(out_file)

            cost_used = float(gen.get("estimated_cost_usd") or est_cost)
            with STATE_LOCK:
                _record_usage(0, 0, cost_used)

            results.append(
                {
                    "model": m,
                    "ok": True,
                    "preview_file": preview_file,
                    "preview_url": f"/enhanced/{safe_sku}/{preview_file}",
                    "estimated_cost_usd": round(cost_used, 4),
                    "text_note": gen.get("text_note", ""),
                }
            )
        except Exception as exc:
            results.append(
                {
                    "model": m,
                    "ok": False,
                    "error": str(exc),
                    "estimated_cost_usd": 0.0,
                }
            )

    with STATE_LOCK:
        updated_usage = _load_usage()
    orig_url = f"/images/{safe_sku}/{orig_filename}" if orig_filename else ""
    return jsonify(
        {
            "ok": any(r.get("ok") for r in results),
            "sku": sku,
            "image_index": image_index,
            "original_url": orig_url,
            "results": results,
            "monthly_usage": updated_usage,
        }
    )


@app.route("/api/image_enhance/download_targets/<sku>", methods=["GET"])
def api_image_enhance_download_targets(sku: str):
    safe_sku = _safe_sku(sku)
    dl_dir = _get_downloads_dir()
    if not safe_sku or not dl_dir.exists() or not dl_dir.is_dir():
        return jsonify({"ok": True, "downloads_dir": str(dl_dir), "targets": [], "default_folder": safe_sku})

    img_exts = {".jpg", ".jpeg", ".png", ".webp"}
    targets = []
    default_folder = safe_sku
    try:
        for p in sorted(dl_dir.iterdir(), key=lambda x: x.name.lower()):
            if not p.is_dir():
                continue
            if re.match(rf"^{re.escape(safe_sku)}(?:\b|[\s_\-])", p.name, flags=re.I) or p.name.lower() == safe_sku.lower():
                default_folder = p.name
                for f in sorted(p.iterdir(), key=lambda x: x.name.lower()):
                    if f.is_file() and f.suffix.lower() in img_exts:
                        rel = f.relative_to(dl_dir).as_posix()
                        targets.append({"rel_path": rel, "folder": p.name, "name": f.name})
    except Exception:
        pass
    return jsonify(
        {
            "ok": True,
            "downloads_dir": str(dl_dir),
            "default_folder": default_folder,
            "targets": targets,
        }
    )


@app.route("/api/image_enhance/save", methods=["POST"])
def api_image_enhance_save():
    body, err = _get_json_body()
    if err:
        return err
    sku = str(body.get("sku") or "").strip()
    safe_sku = _safe_sku(sku)
    try:
        image_index = int(body.get("image_index") or 1)
    except Exception:
        image_index = 1
    preview_file = Path(str(body.get("preview_file") or "")).name
    fmt = "PNG" if str(body.get("format") or "JPEG").strip().upper() == "PNG" else "JPEG"
    ext = "png" if fmt == "PNG" else "jpg"
    save_to_downloads = bool(body.get("save_to_downloads", False))
    target_rel_path = str(body.get("target_rel_path") or "").strip()

    if not safe_sku or not preview_file:
        return jsonify({"error": "Parâmetros inválidos para salvar imagem."}), 400

    src_path = (CACHE_DIR / safe_sku / "enhanced" / preview_file).resolve()
    enh_base = (CACHE_DIR / safe_sku / "enhanced").resolve()
    if not _is_within_dir(src_path, enh_base) or not src_path.exists():
        return jsonify({"error": "Prévia gerada não encontrada."}), 404

    img_bytes = src_path.read_bytes()
    out_filename = f"SKU_{safe_sku}_foto_{image_index}_1000x1000.{ext}"
    out_path = ENHANCED_OUT_DIR / safe_sku / out_filename
    info = standardize_to_1000x1000(img_bytes, out_path, fmt=fmt)

    downloads_saved_path = ""
    backup_path = ""
    if save_to_downloads:
        dl_dir = _get_downloads_dir()
        dl_dir.mkdir(parents=True, exist_ok=True)
        if target_rel_path:
            # Bloqueia path traversal
            if ".." in Path(target_rel_path).parts or Path(target_rel_path).is_absolute():
                return jsonify({"error": "Caminho de destino em Downloads inválido."}), 400
            dest_path = (dl_dir / target_rel_path).resolve()
            if not _is_within_dir(dest_path, dl_dir):
                return jsonify({"error": "Destino fora da pasta Downloads não permitido."}), 400
            if dest_path.exists() and dest_path.is_file():
                bkp_dir = ENHANCED_OUT_DIR / safe_sku / "backups"
                bkp_dir.mkdir(parents=True, exist_ok=True)
                bkp_name = f"{dest_path.stem}_{int(time.time())}{dest_path.suffix}"
                bkp_file = bkp_dir / bkp_name
                shutil.copy2(dest_path, bkp_file)
                backup_path = str(bkp_file)
            standardize_to_1000x1000(img_bytes, dest_path, fmt=fmt)
            downloads_saved_path = str(dest_path)
        else:
            dest_dir = (dl_dir / safe_sku).resolve()
            if not _is_within_dir(dest_dir, dl_dir):
                return jsonify({"error": "Pasta de destino em Downloads inválida."}), 400
            dest_path = dest_dir / f"{safe_sku}_foto_{image_index}_1000x1000.{ext}"
            if dest_path.exists() and dest_path.is_file():
                bkp_dir = ENHANCED_OUT_DIR / safe_sku / "backups"
                bkp_dir.mkdir(parents=True, exist_ok=True)
                bkp_name = f"{dest_path.stem}_{int(time.time())}{dest_path.suffix}"
                bkp_file = bkp_dir / bkp_name
                shutil.copy2(dest_path, bkp_file)
                backup_path = str(bkp_file)
            standardize_to_1000x1000(img_bytes, dest_path, fmt=fmt)
            downloads_saved_path = str(dest_path)

    # Atualiza o registro da foto no app: substitui no cache local e remove da lista de problemas
    replaced_cache = False
    with STATE_LOCK:
        item = AUDIT_STORE.get(sku)
        if item:
            for im in item.get("images") or []:
                if int(im.get("index") or 0) == image_index:
                    cached_name = Path(str(im.get("filename") or "")).name
                    if cached_name:
                        cache_file = (CACHE_DIR / safe_sku / cached_name).resolve()
                        sku_cache_dir = (CACHE_DIR / safe_sku).resolve()
                        if _is_within_dir(cache_file, sku_cache_dir) and cache_file.exists():
                            bkp_dir = ENHANCED_OUT_DIR / safe_sku / "backups"
                            bkp_dir.mkdir(parents=True, exist_ok=True)
                            orig_bkp = bkp_dir / f"cache_{cache_file.stem}_orig{cache_file.suffix}"
                            if not orig_bkp.exists():
                                shutil.copy2(cache_file, orig_bkp)
                            shutil.copy2(out_path, cache_file)
                            replaced_cache = True
                    im["operator_ok"] = True
                    im["enhanced"] = True
                    im["enhanced_at"] = int(time.time())
                    im["width"] = 1000
                    im["height"] = 1000
                    im["size_kb"] = info.get("size_kb", im.get("size_kb"))
                    break
            _save_results()

    return jsonify(
        {
            "ok": True,
            "sku": sku,
            "image_index": image_index,
            "saved_path": info["path"],
            "filename": out_filename,
            "replaced_cache": replaced_cache,
            "download_url": f"/saved_enhanced/{safe_sku}/{out_filename}?dl=1",
            "preview_url": f"/saved_enhanced/{safe_sku}/{out_filename}",
            "downloads_saved_path": downloads_saved_path,
            "backup_path": backup_path,
            "width": info["width"],
            "height": info["height"],
            "size_kb": info["size_kb"],
            "format": info["format"],
        }
    )


def _csv_safe(val: Any) -> str:
    s = "" if val is None else str(val)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


@app.route("/api/export_csv", methods=["GET"])
def api_export_csv():
    with STATE_LOCK:
        items = list(AUDIT_STORE.values())

    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";")
    writer.writerow(
        [
            "SKU",
            "Revisado",
            "Status Final (Local + IA)",
            "Status Local (0 tokens)",
            "Status IA",
            "Título Atual",
            "URL Atual",
            "Marca",
            "EAN / GTIN",
            "Preço",
            "Peso (g)",
            "Qtd Fotos",
            "Erros Fotos (Local)",
            "Erros Fotos (IA)",
            "Erros Cadastro (Local)",
            "Divergências Fabricante (IA)",
            "Diff Painel x Vitrine",
            "Informações Faltantes (IA)",
            "Ações Recomendadas",
            "Fontes Consultadas",
            "Modelo IA",
            "Tokens IA",
            "Custo Est. (US$)",
        ]
    )

    for it in items:
        p = it.get("product", {})
        a = it.get("audit", {})
        imgs = it.get("images", [])

        img_local = [x["msg"] for x in a.get("image_summary_issues", [])]
        for im in imgs:
            for iss in im.get("issues", []):
                img_local.append(f"Foto #{im['index']}: {iss['msg']}")
        cat_local = [f"[{x['severity'].upper()}] {x['msg']}" for x in a.get("catalog_issues", [])]

        ai = it.get("ai") or {}
        ai_res = ai.get("result") or {}
        ai_u = ai.get("usage") or {}
        checks = ai.get("checks_performed") or {"images": bool(ai_res), "manufacturer": bool(ai_res)}

        img_ai = [
            f"Foto #{e.get('foto')}: [{e.get('severidade','')}] {e.get('descricao','')}"
            for e in (ai_res.get("erros_imagens") or [])
        ]
        fab_ai = [
            f"{d.get('campo','')}: anúncio='{d.get('anuncio','')}' vs oficial='{d.get('oficial','')}' ({d.get('fonte','')})"
            for d in (ai_res.get("divergencias_fabricante") or [])
        ]

        if not ai_res:
            img_ai_col = "Não verificado"
            fab_ai_col = "Não verificado"
        else:
            img_ai_col = (" | ".join(img_ai) or "OK") if checks.get("images", True) else "Não verificado"
            fab_ai_col = (" | ".join(fab_ai) or "OK") if checks.get("manufacturer", True) else "Não verificado"

        pdiff = it.get("painel_diff") or {}
        if not pdiff.get("has_painel"):
            pdiff_col = "Sem lote do Painel"
        elif pdiff.get("all_match"):
            pdiff_col = "OK"
        else:
            pdiff_col = " | ".join(f"{d['field']}: {d['status']}" for d in pdiff.get("diffs", []) if d["status"] != "ok")

        missing_ai = ai_res.get("informacoes_faltantes") or []
        all_actions = list(dict.fromkeys((a.get("actions") or []) + (ai_res.get("acoes_recomendadas") or [])))
        sources = [s.get("url") or s.get("title") for s in (ai.get("sources") or []) if s.get("url") or s.get("title")]
        if not sources:
            sources = list(dict.fromkeys([d.get("fonte") for d in (ai_res.get("divergencias_fabricante") or []) if d.get("fonte")]))

        row = [
            it.get("sku", ""),
            "Sim" if it.get("reviewed") else "Não",
            a.get("final_status") or a.get("overall_status", ""),
            a.get("overall_status", ""),
            ai_res.get("status_ia", "") or ("Desatualizada" if it.get("ai_stale") else ""),
            p.get("title", ""),
            p.get("url", ""),
            p.get("vendor", ""),
            p.get("barcode", ""),
            p.get("price", ""),
            p.get("weight_grams", ""),
            len(imgs),
            " | ".join(img_local) or ("Inconclusivo" if a.get("image_status") == "INCONCLUSIVO" else "OK"),
            img_ai_col,
            " | ".join(cat_local) or ("Inconclusivo" if a.get("catalog_status") == "INCONCLUSIVO" else "OK"),
            fab_ai_col,
            pdiff_col,
            " | ".join(missing_ai),
            " | ".join(all_actions),
            " | ".join(sources[:6]),
            ai.get("model", ""),
            ai_u.get("total_tokens", ""),
            f"{ai.get('estimated_cost_usd', 0):.4f}" if ai else "",
        ]
        writer.writerow([_csv_safe(c) for c in row])

    csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
    return Response(
        csv_bytes,
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="auditoria_syma_conferencia.csv"'},
    )


def _build_browser_queue() -> Dict[str, Any]:
    if BROWSER_QUEUE_FILE.exists():
        try:
            data = json.loads(BROWSER_QUEUE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("items"), list) and data["items"]:
                return {
                    "lote_id": str(data.get("lote_id") or ""),
                    "label": str(data.get("label") or ""),
                    "items": data["items"],
                }
        except Exception:
            pass
    local_cat = _get_local_catalog()
    with STATE_LOCK:
        skus = list(AUDIT_STORE.keys())
    items = []
    for sku in skus:
        lk = local_cat.get("by_sku", {}).get(sku) if isinstance(local_cat, dict) else None
        handle = (lk[0].get("handle") if isinstance(lk, list) and lk else "") or ""
        items.append({"sku": sku, "handle": handle})
    return {"lote_id": PAINEL_CONTEXT.get("lote_id", ""), "label": "Lote atual", "items": items}


def _ensure_painel_context(lote_id: str):
    if not lote_id:
        return
    with STATE_LOCK:
        if PAINEL_CONTEXT.get("lote_id") == lote_id and PAINEL_CONTEXT.get("ads_by_sku"):
            return
    cfg = _load_config()
    mdir = find_marketplace_dir(cfg.get("marketplace_dir", ""))
    lote = load_painel_lote(mdir, lote_id)
    if lote.get("found"):
        with STATE_LOCK:
            PAINEL_CONTEXT["lote_id"] = lote_id
            PAINEL_CONTEXT["ads_by_sku"] = lote.get("ads_by_sku") or {}
            PAINEL_CONTEXT["receipts_by_sku"] = lote.get("receipts_by_sku") or {}


def _import_single_vitrine_record(sku: str, raw: Dict[str, Any], force_refresh: bool = False) -> Dict[str, Any]:
    from importar_vitrine_json import build_product_record

    sku = str(sku or "").strip()
    if not raw.get("found"):
        return {
            "sku": sku,
            "found": False,
            "fetch_status": raw.get("fetch_status", "not_found"),
            "reviewed": False,
            "error": raw.get("error", f"SKU '{sku}' não encontrado na vitrine."),
            "product": {"sku": sku, "title": "(Não encontrado)", "url": raw.get("url", "")},
            "images": [],
            "audit": {
                "overall_status": "ERRO CRÍTICO",
                "final_status": "ERRO CRÍTICO",
                "image_status": "ERRO CRÍTICO",
                "catalog_status": "ERRO CRÍTICO",
                "image_summary_issues": [],
                "catalog_issues": [{"severity": "critical", "msg": raw.get("error", f"SKU '{sku}' não encontrado na vitrine.")}],
                "actions": ["Verificar se o SKU está ativo/publicado na vitrine da Syma."],
            },
            "ai": None,
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }

    prod = build_product_record(sku, raw)
    images = download_and_audit_images(sku, prod.get("images", []), CACHE_DIR, force_refresh=force_refresh)
    audit = audit_catalog_rules(prod, images)
    sig = _compute_content_signature(prod, images)

    painel_ad = PAINEL_CONTEXT.get("ads_by_sku", {}).get(sku)
    painel_diff = diff_painel_vs_vitrine(painel_ad, prod)
    receipt = PAINEL_CONTEXT.get("receipts_by_sku", {}).get(sku)
    if painel_diff.get("has_painel") and not painel_diff.get("all_match"):
        bad_fields = [d["field"] for d in painel_diff["diffs"] if d["status"] not in ("ok", "unreadable_on_site")]
        if bad_fields:
            audit["catalog_issues"].append(
                {
                    "severity": "warning",
                    "msg": f"Divergência entre Painel de anúncios e vitrine em: {', '.join(bad_fields)}.",
                }
            )
            audit["actions"] = list(
                dict.fromkeys((audit.get("actions") or []) + ["Sincronizar campos alterados no INTERSIG/Shopify com o Painel de anúncios."])
            )
            audit = _recompute_statuses(
                audit["catalog_issues"],
                audit["image_summary_issues"],
                images,
                audit["actions"],
                url_issues=audit.get("url_issues", []),
                url_actions=audit.get("url_actions", []),
            )

    audit["final_status"] = recompute_combined_status(audit["overall_status"], None)
    return {
        "sku": sku,
        "found": True,
        "fetch_status": prod["fetch_status"],
        "content_signature": sig,
        "reviewed": False,
        "review_invalidated": False,
        "ai_stale": False,
        "previous_ai": None,
        "history": [],
        "painel_diff": painel_diff,
        "intersig_receipt": receipt,
        "product": prod,
        "images": images,
        "audit": audit,
        "ai": None,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


@app.route("/api/extension/queue", methods=["GET"])
def api_extension_queue():
    q = _build_browser_queue()
    return jsonify(
        {
            "ok": True,
            "session_token": SESSION_TOKEN,
            "lote_id": q["lote_id"],
            "label": q["label"],
            "total": len(q["items"]),
            "items": q["items"],
        }
    )


@app.route("/api/extension/import_item", methods=["POST"])
def api_extension_import_item():
    body, err = _get_json_body()
    if err:
        return err
    sku = str(body.get("sku") or "").strip()
    raw = body.get("data") or {}
    lote_id = str(body.get("lote_id") or "").strip()
    force_refresh = bool(body.get("force_refresh", False))
    if not sku or not isinstance(raw, dict):
        return jsonify({"error": "Envie 'sku' e 'data'."}), 400
    if lote_id:
        _ensure_painel_context(lote_id)
    item = _import_single_vitrine_record(sku, raw, force_refresh=force_refresh)
    with STATE_LOCK:
        AUDIT_STORE[sku] = item
        _save_results()
    aud = item.get("audit") or {}
    return jsonify(
        {
            "ok": True,
            "sku": sku,
            "found": item.get("found", False),
            "images_count": len(item.get("images") or []),
            "image_status": aud.get("image_status", ""),
            "catalog_status": aud.get("catalog_status", ""),
            "final_status": aud.get("final_status", ""),
        }
    )


@app.route("/api/extension/finalize", methods=["POST"])
def api_extension_finalize():
    from importar_vitrine_json import _check_cross_sku_duplicates

    body, err = _get_json_body()
    if err:
        return err
    label = str(body.get("label") or "").strip()
    skus_filter = set(str(s).strip() for s in (body.get("skus") or []) if str(s).strip())
    with STATE_LOCK:
        target = {k: v for k, v in AUDIT_STORE.items() if (not skus_filter or k in skus_filter)}
        _check_cross_sku_duplicates(target)
        for k, v in target.items():
            AUDIT_STORE[k] = v
        _save_results()
        safe_label = re.sub(r"[^A-Za-z0-9_-]+", "_", label or f"Lote_{len(target)}_SKUs_Vitrine").strip("_")
        batch_path = BATCHES_DIR / f"{safe_label}.json"
        _atomic_write_text(batch_path, json.dumps(target, indent=2, ensure_ascii=False))
        summary = {
            "total": len(target),
            "status_ok": sum(1 for v in target.values() if (v.get("audit") or {}).get("final_status") == "OK"),
            "status_atencao": sum(1 for v in target.values() if (v.get("audit") or {}).get("final_status") == "ATENÇÃO"),
            "status_critico": sum(1 for v in target.values() if (v.get("audit") or {}).get("final_status") == "ERRO CRÍTICO"),
            "batch_file": str(batch_path),
        }

    # Dispara conferência IA automática (com fabricante) para descrições muito curtas ou muito longas
    auto_ai_skus: List[str] = []
    auto_ai_job_id = ""
    cfg = _load_config()
    api_key = str(cfg.get("gemini_key") or "").strip()
    if api_key and not _has_running_job("ai"):
        for sku, it in target.items():
            if not it.get("found"):
                continue
            desc_raw = str((it.get("product") or {}).get("desc_text") or "").strip()
            desc_norm = desc_raw.lower().strip(" :")
            is_just_desc_hdr = desc_norm in ("descrição", "descricao", "descrição longa", "descricao longa")
            desc_len = len(desc_raw)
            has_len_issue = (not is_just_desc_hdr) and (desc_len < 80 or desc_len > 1800 or any(
                any(w in str(iss.get("msg") or "").lower() for w in ("muito curta", "muito longa", "muito extensa"))
                for iss in ((it.get("audit") or {}).get("catalog_issues") or [])
                if "descrição" in str(iss.get("msg") or "").lower()
            ))
            if has_len_issue:
                auto_ai_skus.append(sku)

        if auto_ai_skus:
            model = str(cfg.get("model") or "gemini-3.5-flash-lite").strip()
            monthly_limit_usd = float(cfg.get("monthly_limit_usd", 9.50) or 9.50)
            usage = _load_monthly_usage()
            if float(usage.get("estimated_usd", 0.0) or 0.0) < monthly_limit_usd:
                auto_ai_job_id = uuid.uuid4().hex[:10]
                JOBS[auto_ai_job_id] = {
                    "id": auto_ai_job_id,
                    "kind": "ai",
                    "status": "running",
                    "total": len(auto_ai_skus),
                    "done": 0,
                    "current": "",
                    "errors": {},
                    "session_cost_usd": 0.0,
                    "cached_hits": 0,
                    "stopped_reason": "",
                }
                JOB_CANCEL_EVENTS[auto_ai_job_id] = threading.Event()
                t = threading.Thread(
                    target=_run_ai_job,
                    kwargs={
                        "job_id": auto_ai_job_id,
                        "skus": auto_ai_skus,
                        "model": model,
                        "api_key": api_key,
                        "check_images": False,
                        "check_manufacturer": True,
                        "monthly_limit_usd": monthly_limit_usd,
                        "mode": "economico",
                        "force_reanalyze": False,
                    },
                    daemon=True,
                )
                t.start()

    return jsonify({"ok": True, **summary, "auto_ai_job_id": auto_ai_job_id, "auto_ai_skus": auto_ai_skus})


@app.route("/api/reaudit_local", methods=["POST"])
def api_reaudit_local():
    """Reavalia todos os SKUs já carregados com as regras locais atuais (0 tokens)."""
    updated = 0
    with STATE_LOCK:
        for sku, it in AUDIT_STORE.items():
            if not it.get("found"):
                continue
            prod = it.get("product") or {}
            imgs = it.get("images") or []
            new_aud = audit_catalog_rules(prod, imgs)
            new_aud["final_status"] = recompute_combined_status(new_aud.get("overall_status", "OK"), it.get("ai"))
            it["audit"] = new_aud
            updated += 1
        _save_results()
    return jsonify({"ok": True, "updated": updated})


if __name__ == "__main__":
    app.config["TEMPLATES_AUTO_RELOAD"] = True
    print("=" * 60)
    print(" Auditor Syma — Conferência de Cadastro & Imagens")
    print(" Abra no navegador: http://127.0.0.1:8765")
    print("=" * 60)
    app.run(host="127.0.0.1", port=8765, debug=False, threaded=True)
