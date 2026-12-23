const API_BASE = "http://127.0.0.1:8765";

let stopRequested = false;
let state = {
  running: false,
  total: 0,
  done: 0,
  message: "Pronto.",
  lastError: "",
  logs: []
};

function pushLog(line) {
  state.logs.push(line);
  if (state.logs.length > 80) state.logs = state.logs.slice(-80);
  broadcastState();
}

function broadcastState() {
  chrome.runtime.sendMessage({ type: "STATE_UPDATE", state }).catch(() => {});
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function findSymaTab() {
  const tabs = await chrome.tabs.query({ url: ["https://www.syma.com.br/*"] });
  if (tabs && tabs.length > 0) {
    const active = tabs.find((t) => t.active);
    return active || tabs[0];
  }
  return null;
}

// Função injetada na aba de www.syma.com.br para ler 1 SKU via fetch same-origin
async function fetchOneProductInTab(sku, knownHandle) {
  const cleanText = (el) => {
    if (!el) return "";
    return (el.innerText || el.textContent || "").replace(/\s+\n/g, "\n").replace(/\n{3,}/g, "\n\n").replace(/[ \t]+/g, " ").trim();
  };

  const looksLikeChallenge = (status, htmlText) => {
    if (status === 403 || status === 503) return true;
    const sample = (htmlText || "").slice(0, 6000).toLowerCase();
    return (
      sample.includes("cf-challenge") ||
      sample.includes("just a moment") ||
      sample.includes("verify you are human") ||
      sample.includes("hcaptcha") ||
      sample.includes("recaptcha")
    );
  };

  const parseHtml = (url, htmlText, handleHint) => {
    const doc = new DOMParser().parseFromString(htmlText, "text/html");
    const h1 = doc.querySelector("h1");
    const title = cleanText(h1) || (doc.querySelector("title")?.textContent || "").split("–")[0].trim();

    let productMeta = {};
    let variants = [];
    for (const sc of doc.querySelectorAll("script")) {
      const id = sc.getAttribute("id") || "";
      const txt = sc.textContent || "";
      if (id === "product-variants-json") {
        try { variants = JSON.parse(txt); } catch {}
      }
      if (!productMeta.id && txt.includes("var meta =")) {
        const m = txt.match(/var\s+meta\s*=\s*(\{.*?\});/s);
        if (m) {
          try { productMeta = (JSON.parse(m[1]).product) || {}; } catch {}
        }
      }
    }

    let matchedVar = variants.find((v) => String(v.sku || "").trim() === String(sku).trim()) || variants[0] || {};
    const shortEl = doc.querySelector(".product-page__short-desc");
    const shortDesc = cleanText(shortEl);

    let descText = "";
    let specsText = "";
    let hasSpecsTab = false;
    const isSpecsLabel = (s) => {
      const l = String(s || "").toLowerCase();
      return l.includes("especificaç") || l.includes("especificac") || l.includes("spec");
    };
    const isDescLabel = (s) => {
      const l = String(s || "").toLowerCase();
      return l.includes("descri");
    };

    const isJustSpecsHeader = (txt) => {
      const t = String(txt || "").trim().toLowerCase().replace(/\s+/g, " ");
      return !t || t.length < 25 || /^especifica[çc][õo]es(\s+t[eé]cnicas)?\s*:?$/i.test(t);
    };
    const isTabControl = (el) => {
      if (!el || !el.tagName) return true;
      const tag = el.tagName.toUpperCase();
      return tag === "BUTTON" || tag === "A" || (el.getAttribute && el.getAttribute("role") === "tab");
    };

    const tabBtns = Array.from(doc.querySelectorAll(".product-tabs__btn, .tab-btn, .product-page__tabs button, .product-page__tabs a, [role='tab'], [data-tab], [data-tab-target]"));
    const tabPanels = Array.from(doc.querySelectorAll(".product-tabs__panel, .product-page__tab-panel, .tab-panel, [role='tabpanel'], [data-tab-panel], [data-tab-content], .product-tabs__content > *, .product-page__tab-content > *, .tab-content > *"));
    for (const el of doc.querySelectorAll(".product-tabs__btn, .tab-btn, .product-page__tabs button, .product-page__tabs a, [role='tab'], [data-tab], [data-tab-target], h2, h3, summary")) {
      const label = (el.textContent || "").trim().toLowerCase();
      if (isSpecsLabel(label)) {
        hasSpecsTab = true;
      }
    }

    // 1) Tenta resolver painel diretamente pelo atributo do botão "Especificações" (nunca o próprio botão!)
    for (const btn of tabBtns) {
      const label = (btn.textContent || "").trim().toLowerCase();
      if (!isSpecsLabel(label) && !isDescLabel(label)) continue;
      const href = btn.getAttribute("href") || "";
      const refRaw = (
        btn.getAttribute("aria-controls") ||
        btn.getAttribute("data-target") ||
        btn.getAttribute("data-tab-target") ||
        btn.getAttribute("data-panel") ||
        btn.getAttribute("data-tab") ||
        (href.startsWith("#") ? href.slice(1) : "")
      ).replace(/^#/, "").trim();
      if (!refRaw) continue;
      let target = doc.getElementById(refRaw);
      if (!target || target === btn || isTabControl(target)) {
        target = doc.querySelector(`[data-panel='${refRaw}']:not(button):not(a):not([role='tab']), [data-tab-panel='${refRaw}']:not(button):not(a):not([role='tab']), [data-tab-content='${refRaw}']:not(button):not(a):not([role='tab'])`);
      }
      if (!target || target === btn || isTabControl(target)) {
        const candidates = doc.querySelectorAll(`[data-tab='${refRaw}']:not(button):not(a):not([role='tab'])`);
        target = candidates.length ? candidates[0] : null;
      }
      const txt = cleanText(target);
      if (!txt) continue;
      if (isSpecsLabel(label) && !specsText && !isJustSpecsHeader(txt)) {
        specsText = txt;
        hasSpecsTab = true;
      } else if (isDescLabel(label) && !descText && txt.length >= 25) {
        descText = txt;
      }
    }

    // 2) Percorre painéis de aba encontrados (ignorando botões/links)
    for (let i = 0; i < tabPanels.length; i++) {
      const panel = tabPanels[i];
      if (isTabControl(panel)) continue;
      const ariaId = panel.getAttribute("aria-labelledby") || "";
      const ariaBtn = ariaId ? doc.getElementById(ariaId) : null;
      const btnText = ariaBtn ? (ariaBtn.textContent || "") : (tabBtns[i] ? (tabBtns[i].textContent || "") : "");
      const label = (
        btnText + " " +
        (panel.id || "") + " " +
        (panel.getAttribute("data-panel") || "") + " " +
        (panel.getAttribute("data-tab-panel") || "") + " " +
        (panel.getAttribute("data-tab-content") || "") + " " +
        (panel.className || "")
      ).toLowerCase();
      const txt = cleanText(panel);
      if (!txt) continue;
      if (isSpecsLabel(label) || /^especifica[çc][õo]es\s+t[eé]cnicas\s*:?/i.test(txt)) {
        if (!specsText && !isJustSpecsHeader(txt)) specsText = txt;
        hasSpecsTab = true;
      } else if (isDescLabel(label) || !descText) {
        if (!descText && txt.length >= 25) descText = txt;
      }
    }

    // 3) Seletores diretos / accordion / details
    if (!descText) {
      const descPanel = doc.querySelector("#tab-description, .product-page__description, [data-panel='description'], .product-description");
      if (descPanel && !isTabControl(descPanel)) descText = cleanText(descPanel);
    }
    if (!specsText) {
      const specsPanel = doc.querySelector("#tab-specs, #tab-especificacoes, .product-page__specs, [data-panel='specs'], [data-panel='especificacoes'], [data-tab-panel='specs'], [data-tab-panel='especificacoes'], .product-specs, .specifications");
      if (specsPanel && !isTabControl(specsPanel)) {
        const sTxt = cleanText(specsPanel);
        if (!isJustSpecsHeader(sTxt)) {
          specsText = sTxt;
          hasSpecsTab = true;
        }
      }
    }
    if (!specsText) {
      for (const det of doc.querySelectorAll("details, .accordion-item, section, div")) {
        const heading = det.querySelector(":scope > summary, :scope > button, :scope > h2, :scope > h3, :scope > strong, :scope > p > strong");
        if (!heading) continue;
        const hTxt = (heading.textContent || "").trim().toLowerCase();
        if (hTxt.startsWith("especificações técnicas") || hTxt.startsWith("especificacoes tecnicas") || hTxt === "especificações" || hTxt === "especificacoes") {
          const full = cleanText(det);
          if (!isJustSpecsHeader(full) && full.length >= 60 && full.length <= 12000) {
            specsText = full;
            hasSpecsTab = true;
            break;
          }
        }
      }
    }
    if (!descText) {
      const fallback = doc.querySelector(".rte, .product-page__tab, .accordion-item, .tab-content");
      if (fallback) descText = cleanText(fallback);
    }
    const bodyText = [shortDesc, descText, specsText].filter(Boolean).join("\n");

    const cleanCdnUrl = (u) => {
      try {
        const parsed = new URL(u);
        parsed.searchParams.delete("width");
        parsed.searchParams.delete("height");
        parsed.searchParams.delete("crop");
        return parsed.toString();
      } catch {
        return u.replace(/([?&])(width|height|crop)=[^&]*(&|$)/gi, (m, p1, p2, p3) => (p3 === "&" ? p1 : "")).replace(/[?&]$/, "");
      }
    };

    const imgSet = new Set();
    const images = [];
    const galleryImgs = doc.querySelectorAll(".product-page__gallery img, .product-gallery img, [data-media-id] img");
    const imgNodes = galleryImgs.length ? galleryImgs : doc.querySelectorAll("img[src*='/cdn/shop/files/'], img[src*='cdn.shopify.com']");
    let idx = 0;
    for (const img of imgNodes) {
      let src = img.getAttribute("data-zoom") || img.getAttribute("data-src") || img.getAttribute("src") || "";
      if (!src) continue;
      if (src.startsWith("//")) src = "https:" + src;
      if (!src.startsWith("http")) continue;
      if (src.includes("logo") || src.includes("icon") || src.includes("avatar") || src.includes("badge")) continue;
      const baseSrc = src.split("?")[0];
      if (imgSet.has(baseSrc)) continue;
      imgSet.add(baseSrc);
      idx += 1;
      images.push({
        index: idx,
        src: cleanCdnUrl(src),
        width: null,
        height: null,
        alt: img.getAttribute("alt") || "",
        variant_scope: variants.length > 1 ? "shared" : "single"
      });
    }

    const centsToStr = (v) => {
      if (v === null || v === undefined || v === "") return "";
      const n = Number(v);
      if (Number.isNaN(n)) return String(v);
      return (n / 100).toFixed(2);
    };

    return {
      found: true,
      page_status: 200,
      product_id: productMeta.id || null,
      handle: handleHint || productMeta.handle || "",
      url: url,
      title: title,
      shopify_title: title,
      variant_title: matchedVar.title && matchedVar.title !== "Default Title" ? matchedVar.title : "",
      variants_count: variants.length || 1,
      vendor: productMeta.vendor || "",
      product_type: productMeta.type || "",
      tags: [],
      barcode: String(matchedVar.barcode || "").trim(),
      price: matchedVar.price != null ? centsToStr(matchedVar.price) : "",
      compare_at_price: matchedVar.compare_at_price ? centsToStr(matchedVar.compare_at_price) : "",
      weight_grams: matchedVar.weight || null,
      in_stock: matchedVar.available !== false,
      short_desc: shortDesc,
      desc_text: descText,
      specs_text: specsText,
      body_text: bodyText,
      has_specs_tab: hasSpecsTab,
      has_brand_link: Boolean(doc.querySelector("a[href*='/collections/']")),
      json_ld_breadcrumbs: [],
      images: images
    };
  };

  let handle = String(knownHandle || "").trim();
  if (!handle) {
    const sr = await fetch(`/search?q=${encodeURIComponent(sku)}`, { credentials: "same-origin" });
    if (sr.status === 429) {
      return { errorType: "RATE_LIMIT", retryAfter: Number(sr.headers.get("retry-after") || 60), sku };
    }
    const stxt = await sr.text();
    if (looksLikeChallenge(sr.status, stxt)) {
      return { errorType: "CHALLENGE", sku };
    }
    const sdoc = new DOMParser().parseFromString(stxt, "text/html");
    const link = sdoc.querySelector("a[href*='/products/']");
    if (!link) {
      return { found: false, fetch_status: "not_found", error: `SKU ${sku} não encontrado na busca da vitrine.` };
    }
    const href = link.getAttribute("href") || "";
    const mh = href.match(/\/products\/([^/?#]+)/);
    if (!mh) {
      return { found: false, fetch_status: "not_found", error: `Handle não identificado na busca para SKU ${sku}.` };
    }
    handle = mh[1];
  }

  const pageUrl = `https://www.syma.com.br/products/${handle}`;
  const pr = await fetch(`/products/${handle}`, { credentials: "same-origin" });
  if (pr.status === 429) {
    return { errorType: "RATE_LIMIT", retryAfter: Number(pr.headers.get("retry-after") || 60), sku };
  }
  if (pr.status === 404) {
    return { found: false, fetch_status: "not_found", url: pageUrl, error: `Página /products/${handle} retornou 404.` };
  }
  const ptxt = await pr.text();
  if (looksLikeChallenge(pr.status, ptxt)) {
    return { errorType: "CHALLENGE", sku };
  }
  return parseHtml(pageUrl, ptxt, handle);
}

async function runCollection(delaySec, forceRefresh) {
  stopRequested = false;
  state = { running: true, total: 0, done: 0, message: "Buscando fila no Auditor Syma...", lastError: "", logs: [] };
  broadcastState();

  try {
    const tab = await findSymaTab();
    if (!tab || !tab.id) {
      throw new Error("Abra https://www.syma.com.br em uma aba do Opera antes de iniciar.");
    }

    const qResp = await fetch(`${API_BASE}/api/extension/queue`, { cache: "no-store" });
    if (!qResp.ok) throw new Error(`Auditor Syma indisponível (HTTP ${qResp.status}).`);
    const qData = await qResp.json();
    const token = qData.session_token;
    const loteId = qData.lote_id || "";
    const label = qData.label || "";
    const items = qData.items || [];

    if (!items.length) {
      throw new Error("Fila vazia no Auditor Syma.");
    }

    state.total = items.length;
    state.message = `Coletando ${items.length} SKUs (pausa ${delaySec}s)...`;
    pushLog(`Fila carregada: ${items.length} SKUs.`);

    const collectedSkus = [];
    for (let i = 0; i < items.length; i++) {
      if (stopRequested) {
        state.message = "Coleta interrompida pelo usuário.";
        pushLog("Interrompido pelo usuário.");
        break;
      }

      const { sku, handle } = items[i];
      state.message = `Lendo SKU ${sku} (${i + 1}/${items.length})...`;
      broadcastState();

      const execRes = await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        func: fetchOneProductInTab,
        args: [sku, handle || ""]
      });
      const result = execRes && execRes[0] ? execRes[0].result : null;

      if (!result) {
        pushLog(`[${i + 1}/${items.length}] ${sku} -> ERRO (sem retorno da aba)`);
        state.done = i + 1;
        continue;
      }

      if (result.errorType === "CHALLENGE") {
        throw new Error(`Verificação anti-bot detectada no SKU ${sku}. Coleta parada — conclua manualmente no navegador.`);
      }

      if (result.errorType === "RATE_LIMIT") {
        const waitSec = Math.max(5, Math.min(120, Number(result.retryAfter || 60)));
        pushLog(`[${i + 1}/${items.length}] ${sku} -> HTTP 429; respeitando retry-after (${waitSec}s)...`);
        state.message = `Aguardando retry-after (${waitSec}s)...`;
        broadcastState();
        await sleep(waitSec * 1000);
        i -= 1;
        continue;
      }

      const impResp = await fetch(`${API_BASE}/api/extension/import_item`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Auditor-Token": token
        },
        body: JSON.stringify({
          sku,
          lote_id: loteId,
          force_refresh: forceRefresh,
          data: result
        })
      });

      if (!impResp.ok) {
        pushLog(`[${i + 1}/${items.length}] ${sku} -> FALHA ao enviar (${impResp.status})`);
      } else {
        const imp = await impResp.json();
        collectedSkus.push(sku);
        pushLog(`[${i + 1}/${items.length}] ${sku} -> ${imp.final_status} (${imp.images_count} foto(s))`);
      }

      state.done = i + 1;
      broadcastState();

      if (i < items.length - 1 && !stopRequested) {
        await sleep(Math.round(delaySec * 1000));
      }
    }

    if (collectedSkus.length > 0) {
      state.message = "Finalizando checagem de duplicatas...";
      broadcastState();
      const finResp = await fetch(`${API_BASE}/api/extension/finalize`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Auditor-Token": token
        },
        body: JSON.stringify({ label, skus: collectedSkus })
      });
      if (finResp.ok) {
        const fin = await finResp.json();
        pushLog(`Concluído! OK=${fin.status_ok} | Atenção=${fin.status_atencao} | Crítico=${fin.status_critico}`);
        state.message = `Concluído (${fin.total} SKUs). Atualize o painel do Auditor Syma.`;
      }
    }
  } catch (err) {
    state.lastError = String(err.message || err);
    state.message = state.lastError;
    pushLog(`ERRO: ${state.lastError}`);
  } finally {
    state.running = false;
    broadcastState();
  }
}

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg) return;
  if (msg.type === "GET_STATE") {
    sendResponse({ state });
    return true;
  }
  if (msg.type === "START_COLLECTION") {
    if (!state.running) {
      runCollection(msg.delaySec || 2.5, Boolean(msg.forceRefresh));
    }
    sendResponse({ ok: true });
    return true;
  }
  if (msg.type === "STOP_COLLECTION") {
    stopRequested = true;
    sendResponse({ ok: true });
    return true;
  }
});
