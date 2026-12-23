import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image, ImageDraw

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

import ai_auditor
import app as app_mod
import catalog_auditor
import image_auditor
import image_enhancer
import syma_ecosystem
import syma_scraper


def _make_studio_jpeg(width=1000, height=1000, quality=85) -> bytes:
    img = Image.new("RGB", (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    # Centered crisp object with comfortable margin (> 60px on all sides)
    draw.rectangle([200, 200, 800, 800], fill=(30, 80, 160), outline=(10, 20, 40), width=4)
    draw.ellipse([320, 320, 680, 680], fill=(220, 60, 40))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def _base_product(**overrides):
    prod = {
        "sku": "58547",
        "found": True,
        "fetch_status": "ok",
        "handle": "fone-philips-tat1139bk-preto",
        "url": "https://www.syma.com.br/products/fone-philips-tat1139bk-preto",
        "title": "Fone Philips TAT1139BK Preto",
        "base_title": "Fone Philips TAT1139BK Preto",
        "variant_title": "",
        "variants_count": 1,
        "vendor": "Philips",
        "product_type": "Fones",
        "tags": [],
        "barcode": "058547",
        "price": "199.90",
        "compare_at_price": "",
        "weight_grams": 150,
        "short_desc": "Fone de ouvido sem fio com bluetooth e microfone integrado.",
        "desc_text": "Fone de ouvido bluetooth com drivers de 13mm e estojo de carregamento para uso diário.",
        "specs_text": "Modelo: TAT1139BK. Cor: Preto. Conexão: Bluetooth 5.3. Autonomia total: 26 horas.",
        "body_text": "Fone de ouvido bluetooth com drivers de 13mm.",
        "has_specs_tab": True,
        "has_brand_link": True,
        "json_ld_breadcrumbs": ["Áudio", "Fones"],
        "translation_missing": [],
        "images": [],
    }
    prod.update(overrides)
    return prod


class AuditorSymaTests(unittest.TestCase):
    def setUp(self):
        app_mod.AUDIT_STORE.clear()
        app_mod.JOBS.clear()
        app_mod.JOB_CANCEL_EVENTS.clear()
        app_mod.PAINEL_CONTEXT.update({"lote_id": "", "ads_by_sku": {}, "receipts_by_sku": {}})

    def test_01_element_extractor_void_tags(self):
        html_doc = (
            '<div class="product-page__short-desc">'
            '<p>Linha 1<br>Linha 2<img src="x.jpg"><hr>Linha 3</p>'
            '</div>'
            '<div class="outro">Texto fora</div>'
        )
        ex = syma_scraper._ElementExtractor()
        ex.feed(html_doc)
        self.assertIn("Linha 1", ex.short_desc)
        self.assertIn("Linha 2", ex.short_desc)
        self.assertIn("Linha 3", ex.short_desc)
        self.assertNotIn("Texto fora", ex.short_desc)

    def test_02_parse_skus_trello_backslashes_and_leading_zeros(self):
        parsed = app_mod._parse_skus("00123\\\n56672\\\n\n58058/\n00123")
        self.assertEqual(parsed, ["00123", "56672", "58058"])

    def test_03_voltage_contradiction_and_110v_preserved(self):
        prod_conflict = _base_product(
            title="Secador Azul 127V",
            base_title="Secador Azul 127V",
            specs_text="Modelo: SEC100. Tensão: 220V. Potência: 2000W.",
        )
        res = catalog_auditor.audit_catalog_rules(prod_conflict, [{"index": 1, "issues": []}])
        self.assertEqual(res["catalog_status"], "ERRO CRÍTICO")
        self.assertTrue(any("Contradição de voltagem" in i["msg"] for i in res["catalog_issues"]))

        prod_110 = _base_product(
            title="Ventilador de Mesa",
            base_title="Ventilador de Mesa",
            specs_text="Tensão: 110V. Potência: 60W.",
        )
        res_110 = catalog_auditor.audit_catalog_rules(prod_110, [{"index": 1, "issues": []}])
        self.assertEqual(res_110["catalog_status"], "ERRO CRÍTICO")
        self.assertTrue(any("110V" in a for a in res_110["actions"]))
        self.assertFalse(any("127V" in a for a in res_110["actions"]))

    def test_04_compare_at_price_zero_no_false_positive(self):
        prod = _base_product(compare_at_price="0.00")
        res = catalog_auditor.audit_catalog_rules(prod, [{"index": 1, "issues": []}])
        self.assertFalse(any("Preço 'De'" in i["msg"] for i in res["catalog_issues"]))

    def test_05_series_numbers_no_single_letter_false_positive(self):
        s1 = catalog_auditor._extract_series_numbers("cabo extensor 2 m a 3 metros")
        s2 = catalog_auditor._extract_series_numbers("fonte 12v x 2 e cabo a 100")
        self.assertNotIn("a", s1)
        self.assertNotIn("x", s2)
        self.assertNotIn("a", s2)

    def test_06_syma_rules_65_chars_no_guarantee_alert_draft_leaks(self):
        long_title = "Fone de Ouvido Philips TWS Bluetooth Preto Com Cancelamento De Ruido Extra Longo"
        prod = _base_product(
            title=long_title,
            base_title=long_title,
            desc_text="Texto com OBS DO GEMINI e aguardando confirmação para envio.",
            weight_grams=250,
        )
        res = catalog_auditor.audit_catalog_rules(prod, [{"index": 1, "issues": []}])
        msgs = [i["msg"] for i in res["catalog_issues"]]
        self.assertTrue(any("65 caracteres" in m for m in msgs))
        self.assertTrue(any("Marcador interno" in m for m in msgs))
        self.assertTrue(any("Aguardando confirmação" in m for m in msgs))
        self.assertFalse(any("garantia não mencionado" in m.lower() for m in msgs))

        instax = _base_product(
            title="Filme Instantaneo Instax Mini 10 Fotos",
            base_title="Filme Instantaneo Instax Mini 10 Fotos",
            weight_grams=250,
        )
        res_instax = catalog_auditor.audit_catalog_rules(instax, [{"index": 1, "issues": []}])
        self.assertFalse(any("filme instantâneo" in i["msg"].lower() for i in res_instax["catalog_issues"]))

    def test_07_validate_ean_internal_sku_code(self):
        res = catalog_auditor.validate_ean("058547", sku="58547")
        self.assertFalse(res["valid"])
        self.assertEqual(res["kind"], "internal_sku_code")

        valid_ean = catalog_auditor.validate_ean("7891234567895", sku="58547")
        self.assertTrue(valid_ean["valid"])
        self.assertEqual(valid_ean["kind"], "valid")

    def test_08_recompute_combined_status(self):
        self.assertEqual(
            catalog_auditor.recompute_combined_status("OK", {"result": {"status_ia": "CRITICO"}}),
            "ERRO CRÍTICO",
        )
        self.assertEqual(
            catalog_auditor.recompute_combined_status("OK", {"result": {"status_ia": "DESCONHECIDO"}}),
            "ATENÇÃO",
        )
        self.assertEqual(
            catalog_auditor.recompute_combined_status("INCONCLUSIVO", None),
            "INCONCLUSIVO",
        )

    def test_09_image_auditor_clean_light_jpeg_and_download_fail(self):
        raw = _make_studio_jpeg(1000, 1000, quality=85)
        self.assertLess(len(raw) / 1024.0, 32.0)  # Clean synthetic studio image < 32KB
        with tempfile.TemporaryDirectory() as td:
            cache_dir = Path(td)
            with mock.patch("urllib.request.urlopen") as m_open:
                resp_mock = mock.MagicMock()
                resp_mock.read.return_value = raw
                resp_mock.__enter__.return_value = resp_mock
                m_open.return_value = resp_mock

                res = image_auditor.download_and_audit_images(
                    "58547",
                    [{"index": 1, "src": "https://cdn.example.com/foto1.jpg?v=1", "alt": "Produto"}],
                    cache_dir,
                )
            self.assertEqual(res[0]["status"], "OK")
            # Does not duplicate .raw for JPEG
            raw_files = list((cache_dir / "58547").glob("*.raw"))
            self.assertEqual(len(raw_files), 0)

            # Download failure -> INCONCLUSIVO
            with mock.patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
                res_fail = image_auditor.download_and_audit_images(
                    "58547",
                    [{"index": 1, "src": "https://cdn.example.com/fail.jpg?v=1", "alt": "Produto"}],
                    cache_dir,
                )
            self.assertEqual(res_fail[0]["status"], "INCONCLUSIVO")
            self.assertTrue(res_fail[0].get("download_failed"))

    def test_10_audit_one_sku_invalidates_review_on_change(self):
        p1 = _base_product(title="Produto Original", base_title="Produto Original")
        p2 = _base_product(title="Produto Alterado", base_title="Produto Alterado")
        with mock.patch("app.fetch_sku_data", side_effect=[p1, p1, p2]), \
             mock.patch("app.download_and_audit_images", return_value=[]):
            it1 = app_mod._audit_one_sku("58547")
            it1["reviewed"] = True
            it1["ai"] = {"result": {"status_ia": "OK"}}
            app_mod.AUDIT_STORE["58547"] = it1

            # Same content -> preserves reviewed and AI
            it_same = app_mod._audit_one_sku("58547")
            self.assertTrue(it_same["reviewed"])
            self.assertIsNotNone(it_same["ai"])
            app_mod.AUDIT_STORE["58547"] = it_same

            # Changed content -> invalidates reviewed and archives AI
            it_changed = app_mod._audit_one_sku("58547")
            self.assertFalse(it_changed["reviewed"])
            self.assertTrue(it_changed["review_invalidated"])
            self.assertTrue(it_changed["ai_stale"])
            self.assertIsNone(it_changed["ai"])
            self.assertIsNotNone(it_changed["previous_ai"])

    def test_11_run_batch_job_completes_on_exception(self):
        app_mod.JOBS["j1"] = {
            "id": "j1", "kind": "local", "status": "running",
            "total": 2, "done": 0, "current": "", "errors": {}, "stopped_reason": ""
        }
        app_mod.JOB_CANCEL_EVENTS["j1"] = mock.MagicMock(is_set=mock.Mock(return_value=False))
        p_ok = _base_product(sku="2")
        with mock.patch("app._audit_one_sku", side_effect=[RuntimeError("boom"), p_ok]), \
             mock.patch("app._save_results"):
            app_mod._run_batch_job("j1", ["1", "2"])
        self.assertEqual(app_mod.JOBS["j1"]["status"], "completed")
        self.assertEqual(app_mod.JOBS["j1"]["done"], 2)
        self.assertIn("1", app_mod.JOBS["j1"]["errors"])

    def test_12_cross_sku_duplicates_clears_when_removed(self):
        img1 = {"index": 1, "md5": "abc", "status": "OK", "issues": []}
        img2 = {"index": 1, "md5": "abc", "status": "OK", "issues": []}
        app_mod.AUDIT_STORE["1"] = {
            "sku": "1", "found": True, "images": [img1],
            "audit": catalog_auditor._recompute_statuses([], [], [img1], []),
        }
        app_mod.AUDIT_STORE["2"] = {
            "sku": "2", "found": True, "images": [img2],
            "audit": catalog_auditor._recompute_statuses([], [], [img2], []),
        }
        app_mod._check_cross_sku_duplicates()
        self.assertEqual(app_mod.AUDIT_STORE["1"]["audit"]["image_status"], "ATENÇÃO")

        # Remove SKU 2 and re-run
        del app_mod.AUDIT_STORE["2"]
        app_mod._check_cross_sku_duplicates()
        self.assertEqual(app_mod.AUDIT_STORE["1"]["images"][0]["status"], "OK")
        self.assertEqual(app_mod.AUDIT_STORE["1"]["audit"]["image_status"], "APROVADO")
        self.assertEqual(app_mod.AUDIT_STORE["1"]["audit"]["overall_status"], "OK")

    def test_13_fetch_sku_data_network_error_and_variant_scope(self):
        with mock.patch("syma_scraper._http_get", side_effect=TimeoutError("network down")):
            res_net = syma_scraper.fetch_sku_data("99999")
        self.assertFalse(res_net["found"])
        self.assertEqual(res_net["fetch_status"], "network_error")

        fake_js = json.dumps({
            "id": 1,
            "title": "Produto Multi",
            "vendor": "Marca",
            "variants": [
                {"sku": "111", "title": "Preto", "price": 1000, "compare_at_price": 0, "featured_media": {"id": 10}},
                {"sku": "222", "title": "Branco", "price": 1000, "compare_at_price": 0, "featured_media": {"id": 20}},
            ],
            "media": [
                {"id": 10, "media_type": "image", "src": "//cdn.example.com/preto.jpg"},
                {"id": 20, "media_type": "image", "src": "//cdn.example.com/branco.jpg"},
            ],
        })
        with mock.patch("syma_scraper._load_handle_cache", return_value={"111": "prod-multi"}), \
             mock.patch("syma_scraper._save_handle_cache"), \
             mock.patch("syma_scraper._http_get", side_effect=[fake_js, "<html><h1>Produto Multi</h1></html>"]):
            res_var = syma_scraper.fetch_sku_data("111")
        self.assertTrue(res_var["found"])
        self.assertEqual(res_var["compare_at_price"], "")
        self.assertEqual(res_var["images"][0]["variant_scope"], "variant")
        self.assertEqual(res_var["images"][1]["variant_scope"], "shared")

    def test_14_flask_security_and_malformed_json(self):
        client = app_mod.app.test_client()
        # Missing token -> 403
        r1 = client.post("/api/clear", headers={"Host": "127.0.0.1:8765"})
        self.assertEqual(r1.status_code, 403)

        # External origin -> 403
        r2 = client.post(
            "/api/clear",
            headers={
                "Host": "127.0.0.1:8765",
                "Origin": "https://evil.example.com",
                "X-Auditor-Token": app_mod.SESSION_TOKEN,
            },
        )
        self.assertEqual(r2.status_code, 403)

        # Malformed JSON -> 400
        r3 = client.post(
            "/api/config",
            data="{invalid",
            headers={
                "Host": "127.0.0.1:8765",
                "X-Auditor-Token": app_mod.SESSION_TOKEN,
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(r3.status_code, 400)

    def test_15_csv_export_injection_and_not_verified(self):
        app_mod.AUDIT_STORE["58547"] = {
            "sku": "58547",
            "found": True,
            "reviewed": False,
            "product": _base_product(title="=CMD('calc')"),
            "images": [],
            "audit": {
                "overall_status": "OK",
                "final_status": "OK",
                "image_status": "APROVADO",
                "catalog_status": "APROVADO",
                "image_summary_issues": [],
                "catalog_issues": [],
                "actions": [],
            },
            "ai": {
                "model": "gemini-3.8-flash",
                "checks_performed": {"images": True, "manufacturer": False},
                "result": {"status_ia": "OK", "erros_imagens": [], "divergencias_fabricante": []},
                "usage": {"total_tokens": 100},
                "estimated_cost_usd": 0.001,
            },
        }
        client = app_mod.app.test_client()
        resp = client.get("/api/export_csv")
        self.assertEqual(resp.status_code, 200)
        txt = resp.data.decode("utf-8-sig")
        self.assertIn("'=CMD('calc')", txt)
        self.assertIn("Não verificado", txt)

    def test_16_syma_ecosystem_catalog_and_painel_diff(self):
        mdir = syma_ecosystem.find_marketplace_dir()
        if mdir:
            cat = syma_ecosystem.load_local_catalog(mdir)
            self.assertTrue(cat["loaded"])
            self.assertGreater(cat["unique_skus"], 10000)
            dup = syma_ecosystem.lookup_sku_in_catalog(cat, "55734")
            self.assertTrue(dup["ambiguous"])

        sample_txt = (
            "SKU 58547\n\nTÍTULO\n\nFone Philips\n\nDESCRIÇÃO RESUMIDA\n\n"
            "<p>Resumo curto</p>\n\nDESCRIÇÃO LONGA\n\n<p>Texto longo</p>\n\n"
            "ESPECIFICAÇÕES TÉCNICAS\n\n<ul><li>Bluetooth 5.3</li></ul>\n\n"
            "OBS DO GEMINI\n\n- Conferência do Codex: https://www.philips.com.br\n"
        )
        ads = syma_ecosystem.parse_grupo_texto(sample_txt)
        self.assertEqual(len(ads), 1)
        diff = syma_ecosystem.diff_painel_vs_vitrine(
            ads[0],
            _base_product(
                base_title="Fone Philips",
                short_desc="Resumo curto",
                desc_text="Texto longo",
                specs_text="Bluetooth 5.3",
            ),
        )
        self.assertTrue(diff["all_match"])

    def test_17_ai_economico_vs_completo_and_cache_key(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            raw = _make_studio_jpeg(800, 800, quality=85)
            imgs = []
            for i in range(1, 6):
                fp = td_path / f"img_{i}.jpg"
                fp.write_bytes(raw)
                st = "ERRO" if i == 4 else ("ATENÇÃO" if i == 5 else "OK")
                imgs.append({"index": i, "local_file": str(fp), "status": st, "url": f"https://cdn/i{i}.jpg", "md5": f"m{i}"})

            it = {
                "sku": "58547",
                "found": True,
                "content_signature": "sig1",
                "product": _base_product(
                    desc_text="Linha A\nLinha A\n" + ("Texto longo " * 200),
                    specs_text="Spec 1\nSpec 1\n" + ("Detalhe " * 200),
                ),
                "images": imgs,
                "audit": {"catalog_issues": [], "image_summary_issues": []},
            }

            sel_eco = ai_auditor._select_images_for_mode(it, "economico")
            self.assertEqual([x["index"] for x in sel_eco], [1, 4, 5])  # principal + alertas, máx 3

            sel_full = ai_auditor._select_images_for_mode(it, "completo")
            self.assertEqual(len(sel_full), 5)

            prompt_eco = ai_auditor._build_qa_instruction(it, True, False, sel_eco, mode="economico")
            prompt_full = ai_auditor._build_qa_instruction(it, True, True, sel_full, mode="completo")
            self.assertLess(len(prompt_eco), len(prompt_full))

            k_eco = ai_auditor.compute_ai_cache_key(it, "economico", "gemini-3.5-flash-lite", True, False)
            k_full = ai_auditor.compute_ai_cache_key(it, "completo", "gemini-3.5-flash-lite", True, False)
            k_model = ai_auditor.compute_ai_cache_key(it, "economico", "gemini-4-hydrogen", True, False)
            self.assertNotEqual(k_eco, k_full)
            self.assertNotEqual(k_eco, k_model)

    def test_18_ai_preview_and_cache_reuse_in_job(self):
        it = {
            "sku": "58547",
            "found": True,
            "content_signature": "sig_cache",
            "product": _base_product(),
            "images": [],
            "audit": {"overall_status": "OK", "final_status": "OK", "catalog_issues": [], "image_summary_issues": []},
            "ai": None,
            "ai_stale": False,
        }
        ck = ai_auditor.compute_ai_cache_key(it, "economico", "gemini-3.5-flash-lite", True, False)
        it["ai"] = {
            "model": "gemini-3.5-flash-lite",
            "mode": "economico",
            "cache_key": ck,
            "result": {"status_ia": "OK", "resumo": "Tudo certo"},
            "usage": {"prompt_tokens": 100, "output_tokens": 50, "total_tokens": 150},
            "estimated_cost_usd": 0.0001,
        }
        app_mod.AUDIT_STORE["58547"] = it

        client = app_mod.app.test_client()
        hdrs = {"Host": "127.0.0.1:8765", "X-Auditor-Token": app_mod.SESSION_TOKEN, "Content-Type": "application/json"}

        with mock.patch("app._load_config", return_value={"model": "gemini-3.5-flash-lite", "gemini_key": "fake", "monthly_limit_usd": 9.5}), \
             mock.patch("app._load_usage", return_value={"month": app_mod._current_month_key(), "requests": 0, "prompt_tokens": 0, "output_tokens": 0, "total_tokens": 0, "estimated_usd": 0.0}):
            resp = client.post(
                "/api/ai_preview",
                headers=hdrs,
                data=json.dumps({"skus": ["58547"], "model": "gemini-3.5-flash-lite", "mode": "economico", "check_images": True, "check_manufacturer": False}),
            )
            self.assertEqual(resp.status_code, 200)
            pdata = resp.get_json()
            self.assertEqual(pdata["cached_hits"], 1)
            self.assertEqual(pdata["to_send"], 0)

        app_mod.JOBS["ai_t1"] = {
            "id": "ai_t1", "kind": "ai", "status": "running", "total": 1, "done": 0,
            "cached_hits": 0, "current": "", "errors": {}, "total_tokens": 0, "session_cost_usd": 0.0, "stopped_reason": "",
        }
        app_mod.JOB_CANCEL_EVENTS["ai_t1"] = mock.MagicMock(is_set=mock.Mock(return_value=False))
        with mock.patch("app.run_gemini_audit") as m_run, \
             mock.patch("app._load_usage", return_value={"month": app_mod._current_month_key(), "requests": 0, "prompt_tokens": 0, "output_tokens": 0, "total_tokens": 0, "estimated_usd": 0.0}):
            app_mod._run_ai_job("ai_t1", ["58547"], "gemini-3.5-flash-lite", "fake", True, False, 9.5, mode="economico", force_reanalyze=False)
            self.assertEqual(m_run.call_count, 0)
            self.assertEqual(app_mod.JOBS["ai_t1"]["cached_hits"], 1)

        app_mod.JOBS["ai_t2"] = {
            "id": "ai_t2", "kind": "ai", "status": "running", "total": 1, "done": 0,
            "cached_hits": 0, "current": "", "errors": {}, "total_tokens": 0, "session_cost_usd": 0.0, "stopped_reason": "",
        }
        app_mod.JOB_CANCEL_EVENTS["ai_t2"] = mock.MagicMock(is_set=mock.Mock(return_value=False))
        fake_res = {
            "provider": "gemini", "model": "gemini-3.5-flash-lite", "mode": "economico",
            "result": {"status_ia": "OK"}, "sources": [], "sent_images": 0, "omitted_images": 0,
            "usage": {"prompt_tokens": 100, "output_tokens": 50, "thinking_tokens": 0, "billable_output_tokens": 50, "total_tokens": 150},
        }
        with mock.patch("app.run_gemini_audit", return_value=fake_res) as m_run2, \
             mock.patch("app._record_usage"), \
             mock.patch("app._save_results"), \
             mock.patch("app._load_usage", return_value={"month": app_mod._current_month_key(), "requests": 0, "prompt_tokens": 0, "output_tokens": 0, "total_tokens": 0, "estimated_usd": 0.0}):
            app_mod._run_ai_job("ai_t2", ["58547"], "gemini-3.5-flash-lite", "fake", True, False, 9.5, mode="economico", force_reanalyze=True)
            self.assertEqual(m_run2.call_count, 1)

    def test_19_monthly_limit_blocks_ai_and_image_enhance(self):
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "orig.jpg"
            fp.write_bytes(_make_studio_jpeg(500, 500))
            app_mod.AUDIT_STORE["58547"] = {
                "sku": "58547",
                "found": True,
                "content_signature": "sig_lim",
                "product": _base_product(),
                "images": [{"index": 1, "local_file": str(fp), "filename": "orig.jpg", "status": "ERRO"}],
                "audit": {"overall_status": "ATENÇÃO", "final_status": "ATENÇÃO"},
                "ai": None,
            }
            client = app_mod.app.test_client()
            hdrs = {"Host": "127.0.0.1:8765", "X-Auditor-Token": app_mod.SESSION_TOKEN, "Content-Type": "application/json"}
            full_usage = {"month": app_mod._current_month_key(), "requests": 50, "prompt_tokens": 1, "output_tokens": 1, "total_tokens": 2, "estimated_usd": 10.0}
            with mock.patch("app._load_config", return_value={"model": "gemini-3.5-flash-lite", "gemini_key": "fake", "monthly_limit_usd": 9.5}), \
                 mock.patch("app._load_usage", return_value=full_usage):
                r_ai = client.post("/api/ai_audit", headers=hdrs, data=json.dumps({"skus": ["58547"], "model": "gemini-3.5-flash-lite"}))
                self.assertEqual(r_ai.status_code, 402)

                r_img = client.post("/api/image_enhance", headers=hdrs, data=json.dumps({"sku": "58547", "image_index": 1, "models": ["gemini-nano-banana-2.1"]}))
                self.assertEqual(r_img.status_code, 402)

    def test_20_extension_prepare_queue(self):
        with tempfile.TemporaryDirectory() as td:
            qfile = Path(td) / "fila_navegador.json"
            client = app_mod.app.test_client()
            hdrs = {"Host": "127.0.0.1:8765", "X-Auditor-Token": app_mod.SESSION_TOKEN, "Content-Type": "application/json"}
            fake_cat = {"loaded": True, "by_sku": {"58547": [{"handle": "fone-philips"}]}}
            with mock.patch.object(app_mod, "BROWSER_QUEUE_FILE", qfile), \
                 mock.patch("app._get_local_catalog", return_value=fake_cat):
                resp = client.post("/api/extension/prepare_queue", headers=hdrs, data=json.dumps({"skus_text": "58547\n99999"}))
                self.assertEqual(resp.status_code, 200)
                data = resp.get_json()
                self.assertEqual(data["total"], 2)
                saved = json.loads(qfile.read_text(encoding="utf-8"))
                self.assertEqual(saved["items"][0]["handle"], "fone-philips")
                self.assertEqual(saved["items"][1]["sku"], "99999")

    def test_21_image_enhancer_parsing_and_1000x1000_postprocess(self):
        import base64
        raw = _make_studio_jpeg(400, 300, quality=90)
        b64 = base64.b64encode(raw).decode("ascii")

        for sample in (
            {"output_image": {"data": b64, "mime_type": "image/jpeg"}},
            {"outputs": [{"type": "image", "data": b64, "mime_type": "image/jpeg"}]},
            {"steps": [{"outputs": [{"type": "image", "data": b64, "mime_type": "image/jpeg"}]}]},
        ):
            out_b, out_m, _ = image_enhancer._extract_image_from_response(sample)
            self.assertEqual(out_b, raw)
            self.assertEqual(out_m, "image/jpeg")

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cache_dir = td_path / "cache"
            enh_out = td_path / "fotos_melhoradas"
            dl_dir = td_path / "Downloads"
            (cache_dir / "58547" / "enhanced").mkdir(parents=True)
            (dl_dir / "58547 - Produto").mkdir(parents=True)
            orig_dl_file = dl_dir / "58547 - Produto" / "foto_1.jpg"
            orig_dl_file.write_bytes(raw)
            prev_file = cache_dir / "58547" / "enhanced" / "img1_test.jpg"
            prev_file.write_bytes(raw)

            jpg_out = td_path / "out.jpg"
            png_out = td_path / "out.png"
            info_jpg = image_enhancer.standardize_to_1000x1000(raw, jpg_out, fmt="JPEG")
            info_png = image_enhancer.standardize_to_1000x1000(raw, png_out, fmt="PNG")
            self.assertEqual((info_jpg["width"], info_jpg["height"]), (1000, 1000))
            self.assertEqual((info_png["width"], info_png["height"]), (1000, 1000))
            with Image.open(jpg_out) as im_j:
                self.assertEqual(im_j.size, (1000, 1000))
                self.assertEqual(im_j.getpixel((0, 0)), (255, 255, 255))

            client = app_mod.app.test_client()
            hdrs = {"Host": "127.0.0.1:8765", "X-Auditor-Token": app_mod.SESSION_TOKEN, "Content-Type": "application/json"}
            with mock.patch.object(app_mod, "CACHE_DIR", cache_dir), \
                 mock.patch.object(app_mod, "ENHANCED_OUT_DIR", enh_out), \
                 mock.patch("app._get_downloads_dir", return_value=dl_dir):
                r_bad = client.post("/api/image_enhance/save", headers=hdrs, data=json.dumps({
                    "sku": "58547", "image_index": 1, "preview_file": "img1_test.jpg",
                    "save_to_downloads": True, "target_rel_path": "../fora.jpg",
                }))
                self.assertEqual(r_bad.status_code, 400)

                r_ok = client.post("/api/image_enhance/save", headers=hdrs, data=json.dumps({
                    "sku": "58547", "image_index": 1, "preview_file": "img1_test.jpg",
                    "format": "JPEG", "save_to_downloads": True,
                    "target_rel_path": "58547 - Produto/foto_1.jpg",
                }))
                self.assertEqual(r_ok.status_code, 200)
                sdata = r_ok.get_json()
                self.assertTrue(Path(sdata["saved_path"]).exists())
                self.assertTrue(Path(sdata["backup_path"]).exists())
                with Image.open(orig_dl_file) as im_dl:
                    self.assertEqual(im_dl.size, (1000, 1000))


if __name__ == "__main__":
    unittest.main()
