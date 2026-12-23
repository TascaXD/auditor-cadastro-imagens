import csv
import html
import json
import sys
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

from ai_auditor import estimate_cost_usd, run_gemini_audit
from image_auditor import download_and_audit_images

IGNORAR_SKUS = {"38014", "47132"}
CACHE_DIR = BASE_DIR / "cache_images"
CONFIG_FILE = BASE_DIR / "config_local.json"
USAGE_FILE = BASE_DIR / "uso_mensal.json"
PROGRESS_FILE = BASE_DIR / "relatorio_fotos_cache.json"
OUT_CSV = BASE_DIR / "relatorio_fotos.csv"
OUT_HTML = BASE_DIR / "relatorio_fotos.html"

LOCK = threading.Lock()


def achar_json() -> Path:
    if len(sys.argv) > 1:
        p = Path(sys.argv[1]).expanduser()
        if p.exists():
            return p
    for c in (
        BASE_DIR / "auditoria_49_skus_vitrine.json",
        Path.home() / "Downloads" / "auditoria_49_skus_vitrine.json",
    ):
        if c.exists():
            return c
    raise FileNotFoundError(
        "Nao achei 'auditoria_49_skus_vitrine.json' em Downloads nem na pasta do Auditor Syma."
    )


def carregar_config() -> dict:
    cfg = {"model": "gemini-3.8-flash", "gemini_key": "", "monthly_limit_usd": 9.50}
    if CONFIG_FILE.exists():
        try:
            loaded = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg.update({k: v for k, v in loaded.items() if k in cfg and v not in (None, "")})
        except Exception:
            pass
    return cfg


def carregar_uso() -> dict:
    mes = time.strftime("%Y-%m")
    vazio = {"month": mes, "requests": 0, "prompt_tokens": 0, "output_tokens": 0, "total_tokens": 0, "estimated_usd": 0.0}
    if USAGE_FILE.exists():
        try:
            u = json.loads(USAGE_FILE.read_text(encoding="utf-8"))
            if isinstance(u, dict) and u.get("month") == mes:
                return u
        except Exception:
            pass
    return vazio


def registrar_uso(p_tok: int, o_tok: int, custo: float):
    u = carregar_uso()
    u["requests"] += 1
    u["prompt_tokens"] += int(p_tok or 0)
    u["output_tokens"] += int(o_tok or 0)
    u["total_tokens"] += int((p_tok or 0) + (o_tok or 0))
    u["estimated_usd"] = round(float(u.get("estimated_usd", 0.0)) + float(custo or 0.0), 6)
    USAGE_FILE.write_text(json.dumps(u, indent=2, ensure_ascii=False), encoding="utf-8")


def checar_duplicadas_entre_skus(resultados: dict):
    md5_map = {}
    for sku, it in resultados.items():
        for im in it["images"]:
            if im.get("md5"):
                md5_map.setdefault(im["md5"], []).append(f"SKU {sku} (#{im['index']})")
    for sku, it in resultados.items():
        for im in it["images"]:
            m = im.get("md5")
            if m and len(md5_map.get(m, [])) > 1:
                outros = [x for x in md5_map[m] if not x.startswith(f"SKU {sku} ")]
                if outros:
                    im["issues"].append({"severity": "warning", "msg": f"Mesma foto usada em: {', '.join(outros[:3])}"})
                    if im["status"] == "OK":
                        im["status"] = "ATENÇÃO"


def status_final(it: dict) -> str:
    ordem = {"OK": 0, "ATENÇÃO": 1, "ERRO": 2, "ERRO CRÍTICO": 2, "INCONCLUSIVO": 1}
    inv = {0: "OK", 1: "ATENÇÃO", 2: "ERRO CRÍTICO"}
    pior = 0
    if len(it["images"]) == 0:
        pior = 2
    elif len(it["images"]) == 1:
        pior = max(pior, 1)
    for im in it["images"]:
        pior = max(pior, ordem.get(im.get("status", "OK"), 1))
    ai_st = ((it.get("ai") or {}).get("result") or {}).get("status_ia", "")
    if ai_st:
        pior = max(pior, ordem.get(ai_st, 1))
    return inv[pior]


def gerar_csv(resultados: dict):
    with OUT_CSV.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["SKU", "Status Fotos", "Qtd Fotos", "Título", "Erros Técnicos (Local)", "Erros Visuais (IA)", "Resumo IA", "URL"])
        for sku, it in sorted(resultados.items()):
            p = it["product"]
            erros_loc = []
            if len(it["images"]) == 1:
                erros_loc.append("Apenas 1 foto cadastrada")
            for im in it["images"]:
                for iss in im.get("issues", []):
                    erros_loc.append(f"Foto #{im['index']}: {iss['msg']}")
            ai_res = (it.get("ai") or {}).get("result") or {}
            erros_ia = [f"Foto #{e.get('foto')}: [{e.get('severidade','')}] {e.get('descricao','')}" for e in (ai_res.get("erros_imagens") or [])]
            w.writerow([
                sku,
                status_final(it),
                len(it["images"]),
                p.get("title", ""),
                " | ".join(erros_loc) or "OK",
                " | ".join(erros_ia) if ai_res else "Nao rodou IA",
                ai_res.get("resumo", ""),
                p.get("url", ""),
            ])


def gerar_html(resultados: dict, custo_sessao: float):
    cards = []
    tot_crit = tot_warn = tot_ok = 0
    for sku, it in sorted(resultados.items(), key=lambda kv: ({"ERRO CRÍTICO": 0, "ATENÇÃO": 1, "OK": 2}[status_final(kv[1])], kv[0])):
        st = status_final(it)
        if st == "ERRO CRÍTICO":
            tot_crit += 1
            cls = "crit"
        elif st == "ATENÇÃO":
            tot_warn += 1
            cls = "warn"
        else:
            tot_ok += 1
            cls = "ok"

        p = it["product"]
        ai_res = (it.get("ai") or {}).get("result") or {}
        erros_ia = ai_res.get("erros_imagens") or []
        erros_loc = [f"Foto #{im['index']}: {iss['msg']}" for im in it["images"] for iss in im.get("issues", [])]
        if len(it["images"]) == 1:
            erros_loc.insert(0, "Apenas 1 foto cadastrada")

        thumbs = []
        for im in it["images"]:
            fn = im.get("filename", "")
            rel = f"cache_images/{sku}/{fn}" if fn else ""
            bad = "bad" if im.get("status") != "OK" else ""
            thumbs.append(
                f'<div class="thumb {bad}">'
                f'<a href="{html.escape(rel)}" target="_blank"><img src="{html.escape(rel)}" loading="lazy"></a>'
                f'<div><b>#{im["index"]}</b> {im.get("width",0)}x{im.get("height",0)} {im.get("magic","")} ({im.get("size_kb",0)}KB)</div>'
                f'</div>'
            )

        bloco_loc = "".join(f"<li>{html.escape(e)}</li>" for e in erros_loc)
        bloco_ia = "".join(
            f'<li class="{html.escape(str(e.get("severidade","")))}"><b>Foto #{html.escape(str(e.get("foto","?")))}:</b> {html.escape(str(e.get("descricao","")))}</li>'
            for e in erros_ia
        )
        resumo_ia = html.escape(ai_res.get("resumo", "")) if ai_res else "Conferencia por IA nao executada."
        err_msg = f'<div class="err-box">Erro IA: {html.escape(it["ai_error"])}</div>' if it.get("ai_error") else ""

        cards.append(f"""
        <div class="card {cls}" data-st="{cls}">
          <div class="head">
            <div>
              <b>SKU {html.escape(sku)}</b> — {html.escape(p.get('title',''))}
              <div class="sub">{len(it['images'])} foto(s) • <a href="{html.escape(p.get('url',''))}" target="_blank">Abrir no site</a></div>
            </div>
            <span class="badge {cls}">{html.escape(st)}</span>
          </div>
          <div class="grid">{''.join(thumbs)}</div>
          {f'<div class="sec"><b>Erros tecnicos (0 tokens):</b><ul>{bloco_loc}</ul></div>' if bloco_loc else ''}
          <div class="sec"><b>Veredito Visual (IA):</b> {resumo_ia}{f'<ul>{bloco_ia}</ul>' if bloco_ia else ''}</div>
          {err_msg}
        </div>""")

    page = f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
    <title>Relatorio de Fotos - Syma</title><style>
    body{{font-family:Segoe UI,Arial,sans-serif;background:#f1f5f9;margin:0;padding:20px;color:#0f172a}}
    .top{{display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin-bottom:16px;background:#0f172a;color:#fff;padding:14px 18px;border-radius:10px}}
    button{{padding:7px 12px;border-radius:7px;border:0;cursor:pointer;font-weight:600}}
    .card{{background:#fff;border-radius:10px;padding:14px;margin-bottom:12px;border-left:6px solid #16a34a;box-shadow:0 1px 3px rgba(0,0,0,.06)}}
    .card.crit{{border-left-color:#dc2626}} .card.warn{{border-left-color:#d97706}}
    .head{{display:flex;justify-content:space-between;align-items:flex-start;gap:10px;margin-bottom:10px}}
    .sub{{font-size:12px;color:#64748b}} .badge{{padding:3px 9px;border-radius:999px;font-size:11px;font-weight:700}}
    .badge.crit{{background:#fee2e2;color:#b91c1c}} .badge.warn{{background:#fef3c7;color:#b45309}} .badge.ok{{background:#dcfce7;color:#15803d}}
    .grid{{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:10px}}
    .thumb{{width:130px;border:1px solid #cbd5e1;border-radius:6px;padding:4px;background:#f8fafc;font-size:10.5px;text-align:center}}
    .thumb.bad{{border-color:#dc2626;background:#fef2f2}}
    .thumb img{{width:120px;height:120px;object-fit:contain;background:#fff;display:block;margin:0 auto 4px}}
    .sec{{font-size:13px;margin-top:6px}} ul{{margin:4px 0 0 18px;padding:0}}
    .err-box{{margin-top:6px;padding:6px 10px;background:#fee2e2;color:#991b1b;border-radius:6px;font-size:12px}}
    </style></head><body>
    <div class="top">
      <div><b>Auditoria de Fotos ({len(resultados)} SKUs)</b> — Criticos: {tot_crit} | Atencao: {tot_warn} | OK: {tot_ok} | Gasto IA: US$ {custo_sessao:.3f}</div>
      <button onclick="f('all')">Todos ({len(resultados)})</button>
      <button onclick="f('prob')">So com Problema ({tot_crit + tot_warn})</button>
      <button onclick="f('crit')">So Criticos ({tot_crit})</button>
    </div>
    {''.join(cards)}
    <script>function f(m){{document.querySelectorAll('.card').forEach(c=>{{const s=c.dataset.st;c.style.display=(m==='all'||(m==='prob'&&s!=='ok')||(m==='crit'&&s==='crit'))?'block':'none'}})}}</script>
    </body></html>"""
    OUT_HTML.write_text(page, encoding="utf-8")


def main():
    json_path = achar_json()
    raw = json.loads(json_path.read_text(encoding="utf-8"))
    skus = [s for s, v in raw.items() if v.get("found") and s not in IGNORAR_SKUS]
    print(f"Lendo {len(skus)} SKUs de: {json_path}")

    cache_ia = {}
    if PROGRESS_FILE.exists():
        try:
            antigo = json.loads(PROGRESS_FILE.read_text(encoding="utf-8"))
            for k, v in antigo.items():
                if v.get("ai"):
                    cache_ia[k] = v["ai"]
        except Exception:
            pass

    print("\n[1/2] Baixando e checando tecnicamente todas as fotos (0 tokens)...")
    resultados = {}
    for i, sku in enumerate(skus, 1):
        rec = raw[sku]
        imgs_meta = [
            {"index": im.get("index", idx), "src": im["src"], "alt": im.get("alt"), "variant_scope": "single"}
            for idx, im in enumerate(rec.get("images") or [], 1)
        ]
        imgs = download_and_audit_images(sku, imgs_meta, CACHE_DIR, force_refresh=False)
        resultados[sku] = {
            "sku": sku,
            "product": {
                "sku": sku,
                "url": rec.get("url", ""),
                "title": rec.get("title", ""),
                "vendor": rec.get("vendor", ""),
                "barcode": rec.get("barcode", ""),
                "price": rec.get("price", ""),
                "short_desc": rec.get("short_desc", ""),
                "desc_text": "",
                "specs_text": (rec.get("specs_text") or "")[:1200],
            },
            "images": imgs,
            "ai": cache_ia.get(sku),
            "ai_error": "",
        }
        erros = sum(1 for im in imgs if im.get("status") != "OK")
        print(f"  [{i:02d}/{len(skus)}] SKU {sku} ({len(imgs)} fotos) -> {'OK' if not erros else f'{erros} alerta(s) tecnico(s)'}")

    checar_duplicadas_entre_skus(resultados)

    cfg = carregar_config()
    api_key = (cfg.get("gemini_key") or "").strip()
    model = cfg.get("model") or "gemini-3.8-flash"
    limite = float(cfg.get("monthly_limit_usd", 9.50))

    if not api_key:
        print("\nNenhuma API Key Gemini salva em config_local.json.")
        api_key = input("Cole sua API Key do Google AI Studio para conferir visualmente com IA (ou aperte Enter para pular): ").strip()

    custo_sessao = 0.0
    if api_key:
        pendentes = [s for s in skus if not resultados[s].get("ai") and resultados[s]["images"]]
        print(f"\n[2/2] Conferindo visualmente {len(pendentes)} SKUs com {model} (So Fotos, 2 em paralelo)...")
        parar = threading.Event()

        def rodar_um(sku):
            nonlocal custo_sessao
            if parar.is_set():
                return
            with LOCK:
                if carregar_uso()["estimated_usd"] >= limite:
                    print(f"  [TRAVA] Limite mensal US$ {limite:.2f} atingido. Parando IA.")
                    parar.set()
                    return
            try:
                res = run_gemini_audit(
                    resultados[sku],
                    api_key=api_key,
                    model=model,
                    check_images=True,
                    check_manufacturer=False,
                    max_images=15,
                )
                u = res.get("usage", {})
                bill_out = u.get("billable_output_tokens") or (u.get("output_tokens", 0) + u.get("thinking_tokens", 0))
                custo = estimate_cost_usd(model, u.get("prompt_tokens", 0), bill_out)
                res["estimated_cost_usd"] = custo
                with LOCK:
                    registrar_uso(u.get("prompt_tokens", 0), bill_out, custo)
                    custo_sessao += custo
                    resultados[sku]["ai"] = res
                    PROGRESS_FILE.write_text(json.dumps(resultados, indent=2, ensure_ascii=False), encoding="utf-8")
                    st_ia = (res.get("result") or {}).get("status_ia", "OK")
                    print(f"  [IA] SKU {sku} -> {st_ia} (US$ {custo:.4f})")
            except Exception as exc:
                with LOCK:
                    resultados[sku]["ai_error"] = str(exc)
                    print(f"  [ERRO IA] SKU {sku}: {str(exc)[:140]}")
                    if any(k in str(exc).lower() for k in ("402", "quota", "resource_exhausted")):
                        parar.set()

        with ThreadPoolExecutor(max_workers=2) as ex:
            futs = [ex.submit(rodar_um, s) for s in pendentes]
            for fut in as_completed(futs):
                fut.result()
    else:
        print("\n[2/2] IA pulada — gerando relatorio tecnico + galeria visual local.")

    PROGRESS_FILE.write_text(json.dumps(resultados, indent=2, ensure_ascii=False), encoding="utf-8")
    gerar_csv(resultados)
    gerar_html(resultados, custo_sessao)

    print("\n" + "=" * 65)
    print("PRONTO! Relatorios gerados na pasta do Auditor Syma:")
    print(f"  1) {OUT_HTML.name}  (visual, com todas as fotos e filtro 'So com Problema')")
    print(f"  2) {OUT_CSV.name}   (planilha para Excel)")
    print(f"  Gasto estimado nesta execucao: US$ {custo_sessao:.4f}")
    print("=" * 65)
    webbrowser.open(OUT_HTML.as_uri())


if __name__ == "__main__":
    main()