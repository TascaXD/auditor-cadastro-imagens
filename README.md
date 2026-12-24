# Auditor Syma — Painel de Conferência de Cadastro & Imagens (QA)

> **Nota para o Assistente de IA no Trabalho:**  
> Este documento reúne todo o contexto técnico, decisões de arquitetura, descobertas sobre o site da Syma (`syma.com.br`), bugs já encontrados e resolvidos, benchmarks reais de custo/modelos de IA e pontos prontos de extensão para você evoluir este app usando os arquivos internos, o CSV do ERP/Shopify e o fluxo de trabalho do usuário.

---

## 1. Contexto e Objetivo do Projeto

![Auditor Syma — Resultados e alertas](docs/screenshots/auditor-syma.png)

<details>
<summary>Ver também: aba Fotos (revisão visual e melhoria com IA)</summary>

![Auditor Syma — Revisão de fotos](docs/screenshots/auditor-syma-fotos.png)

</details>

O usuário trabalha para a **Syma** (`https://www.syma.com.br/`, catálogo com 10.000+ produtos) e já possui **outros dois aplicativos próprios** no fluxo de cadastro:
1. Um app que baixa/padroniza fotos por SKU;
2. Um app que gera descrições automatizadas.

**O objetivo EXCLUSIVO deste aplicativo (`Auditor Syma`) é ser a etapa final de CONFERÊNCIA (QA / controle de qualidade)** — garantindo que **nenhum erro passou despercebido** pelos outros 2 apps antes ou depois de publicar os produtos na loja.

Por isso, o app foi deliberadamente enxugado para **foco 100% em auditoria**:
- Não gera descrições completas nem tenta substituir os apps de foto/descrição (o que reduziu o custo de tokens de IA em ~34% a 50% e aumentou a precisão na detecção de erros);
- Roda em **2 camadas**:
  1. **Camada 1 — Triagem Local Determinística (Python, 0 tokens):** coleta os SKUs na vitrine da Syma, analisa cada pixel das fotos e aplica regras objetivas de cadastro/SEO;
  2. **Camada 2 — Conferência por IA (Visão + Google Search Grounding):** confere visualmente se cada foto bate com o produto/modelo/cor/acessórios (e se há serrilhado/borrão/distorção/duplicidade) e valida título, URL, descrições e especificações contra o site oficial do fabricante e fontes confiáveis.

---

## 2. Padrão de Qualidade da Syma (Requisitos do Usuário)

### Padrão de Imagens
- **Formato:** JPEG (`.jpg` / `.jpeg`) — PNG/WebP devem ser apontados como erro;
- **Resolução:** `1000×1000` pixels (proporção 1:1);
- **Fundo:** branco puro (`#FFFFFF`);
- **Enquadramento:** produto centralizado, com área de respiro (sem encostar em `0px` nas bordas);
- **Qualidade:** boa nitidez, sem serrilhado, distorção, borrão ou compressão JPEG excessiva;
- **Fidelidade:** cada foto da galeria deve corresponder exatamente ao modelo, cor, geração e quantidade anunciados.

### Padrão de Cadastro / Texto
- URL (`handle`) coerente com marca, modelo, geração, cor e quantidade do título;
- Voltagem (`127V` / `220V`) obrigatória no título para produtos monovolt;
- Descrição curta preenchida + aba `Especificações` separada da `Descrição`;
- Ausência de frases internas/rascunho ou vazamentos de IA (ex.: `"conforme cadastro da SYMA"`, placeholders);
- Garantia coerente entre texto e tag interna (`garantia:X`);
- EAN/GTIN válido (dígito verificador GS1) e correspondente à variação/cor correta;
- Peso de frete coerente com o produto;
- Especificações fiéis ao fabricante/fontes confiáveis, sem omissões críticas (ex.: não acompanha cabo USB-C, suporte lombar CORE.RDY, ISO 800, reservatórios da base).

---

## 3. Como a Loja da Syma Funciona (Descobertas Técnicas Importantes)

Estas descobertas foram obtidas inspecionando `https://www.syma.com.br/` e **evitam perder horas depurando bloqueios**:

- **Plataforma:** **Shopify** (tema customizado com seletores `.product-page__*` e CDN `cdn.shopify.com/s/files/1/0719/1845/2902/files/...`).
- **Sitemaps públicos:** `https://www.syma.com.br/sitemap.xml` lista **9 sitemaps de produtos** (`sitemap_products_1.xml` a `sitemap_products_9.xml`, ~1.000 produtos por arquivo), já contendo `<loc>`, `<lastmod>`, `<image:loc>`, `<image:title>` e `<image:caption>`.
- **Estrutura da página de produto:**
  - Descrição curta em `.product-page__short-desc`;
  - Abas `Descrição` e `Especificações` (nem todos os produtos têm aba `Especificações` separada);
  - JSON-LD `@type: Product` (com `sku`, `gtin`, `brand`, `category`, `offers`) e `BreadcrumbList`;
  - Tags internas no Shopify como `garantia:3`, `garantia:6`, `origem:2`.

### Armadilhas Técnicas Já Descobertas e Resolvidas (NÃO REVERTER!)
1. **Stall de 21 segundos em IPv6 no Windows:**
   - Conexões Python `urllib` para `www.syma.com.br` travavam ~21s tentando IPv6 antes do fallback para IPv4.
   - **Solução em `syma_scraper.py`:** `socket.getaddrinfo` patched para priorizar `socket.AF_INET` (tempo caiu de `21s` para **`0,30s`**).
2. **Rate-limit severo (`HTTP 429 / retry-after: 60`) no `/products/<handle>.json`:**
   - O endpoint `.json` retorna `cf-cache-status: DYNAMIC` e bloqueia já na 2ª/3ª requisição rápida.
   - **Solução em `syma_scraper.py`:** usar **`/products/<handle>.js`** (Storefront Ajax API cacheado na CDN) + HTML da página. Atenção: no `.js`, `price` e `compare_at_price` vêm em **centavos inteiros** (ex.: `47690` = `476.90`) e `weight` vem em **gramas**.
3. **Cookies de sessão (`CookieJar`) disparando `HTTP 429` na Cloudflare:**
   - Usar `HTTPCookieProcessor` + headers extensos de Chrome após `/search/suggest.json` causava `429` no `.js`.
   - **Solução:** requisições stateless com `urllib.request.urlopen` + `User-Agent: Mozilla/5.0` + espaçamento mínimo de `0.30s` e cache local de SKU→handle (`sku_handle_cache.json`).
4. **PNG com fundo transparente (`RGBA`) virando fundo preto no Pillow:**
   - `img.convert("RGB")` transforma pixels transparentes em `(0,0,0)` preto, gerando falsos alertas de fundo não-branco e margem `0px`.
   - **Solução em `image_auditor.py`:** função `_to_rgb_on_white()` compõe `RGBA`/`LA`/`P` sobre `#FFFFFF` e mantém o alerta correto de *"Formato PNG com transparência (padrão Syma exige JPEG)"*.
5. **Cache de imagens antigo após correção na loja:**
   - Salvar como `img_01.raw` fazia re-auditorias lerem fotos antigas.
   - **Solução:** nome do arquivo em `cache_images/<sku>/` inclui hash da URL CDN (`img_01_<md5_url>.jpg`), baixando de novo automaticamente se o `?v=...` mudar.
6. **Tokens de raciocínio (`thoughtsTokenCount`) na Gemini API:**
   - Modelos Gemini 3.8 / 4 emitem `thoughtsTokenCount`, que o Google cobra na **tarifa de saída** (`output`).
   - **Solução em `ai_auditor.py` e `app.py`:** `billable_output_tokens = candidatesTokenCount + thoughtsTokenCount`, garantindo que o estimador de custo e a trava mensal reflitam a fatura real.

---

## 4. Erros Reais Já Encontrados na Syma (Amostra Piloto)

Durante o desenvolvimento com os 5 SKUs piloto (`56672`, `58058`, `56992`, `52256`, `57743`) e inspeção inicial da loja, apareceram padrões sistêmicos muito claros:

- **URLs (`handle`) trocadas por clonagem/migração:**
  - `56992`: URL `aspirador-de-po-robo-xiaomi-h40-branco-127v-1` anunciando **Xiaomi H50 Pro**;
  - `52256`: URL `filme-instantaneo-instax-mini-fujifilm-20-fotos-1` anunciando **Instax Mini Rainbow 10 Fotos**;
  - `57743`: URL `...-redmi-buds-8-lite-xiaomi-branco` anunciando cor **Preto** (e a variação Branca está na URL `-azul`);
  - Também vistos na vitrine: Instax Mini 13 Branca/Rosa/Roxa embaralhadas, Black & Decker na URL anunciando Xiaomi, Maxprint na URL anunciando Rio Branco.
- **Risco alto de devolução/queima:** `56992` (Xiaomi H50 Pro) é **127V (não bivolt)** mas não informa `127V` no título.
- **Vazamento de texto interno/automação:** `56992` exibia `"conforme cadastro da SYMA"` e `"Tensão da base informada pela SYMA"`.
- **Problemas de imagem:**
  - `58058` (Cadeira ThunderX3 Harry Potter): todas as 6 fotos encostando em **`0px`** no topo e na base;
  - `56992`: foto #2 severamente descentralizada (`Y: +11,4%`), compressão pesada (`23,8–30,6 KB` para `1000×1000`, blocagem JPEG 8×8) e foto #4 quase idêntica à #3;
  - `57743`: foto #1 com fundo `#FEFEFE` (`RGB 254,254,254`), fotos #2 e #3 levemente descentradas;
  - `52256`: apenas 1 foto cadastrada;
  - Sitemap revelou também produtos **sem nenhuma foto** (ex.: `conversor-planet-p-fibra-optica-10-100-1000-gt802s`).
- **Problemas de cadastro/metadados:**
  - `56672`: descrição curta vazia, sem aba `Especificações`, conflito de garantia (`12 meses` no texto vs. tag `garantia:3`);
  - `52256`: peso de frete superestimado (`303g` para pack de ~60–90g), `compare_at_price == price`;
  - Atributo `alt` das imagens preenchido com JSON bruto de migração (`{"postgresId":...,"integrationId":...}`) na maioria dos SKUs;
  - Breadcrumb JSON-LD apontando para `Best Sellers` em vez da categoria real;
  - Setas da galeria com `Translation missing: pt-BR.products.prev_image` / `next_image`.

---

## 5. Arquitetura dos Arquivos

```text
syma-auditoria/
├── iniciar_auditor.bat        # Launcher Windows: verifica Python/deps, abre navegador e inicia Flask
├── requirements.txt           # flask, pillow, numpy
├── config_local.example.json  # Modelo de configuração (sem chaves privadas)
├── app.py                     # Servidor Flask (127.0.0.1:8765), filas locais/IA, trava mensal, lotes e CSV
├── syma_scraper.py            # Coleta por SKU na Syma (IPv4, suggest.json + .js + HTML, multi-variante)
├── image_auditor.py           # Análise Pillow/NumPy (0 tokens): formato, 1000x1000, #FFFFFF, margens, centro, nitidez, blocagem, duplicatas
├── catalog_auditor.py         # Regras determinísticas de cadastro/SEO/URL/voltagem/EAN/garantia + status consolidado Local+IA
├── ai_auditor.py              # Chamadas REST diretas (stdlib) para Gemini API (Google Search) e OpenAI API + estimador de custo
├── templates/
│   └── index.html             # Painel web QA (modo compacto/detalhado, Sel. Sem IA, guia de centro no zoom, ✓ Revisado, lotes)
└── README.md                  # Este documento
```

### Arquivos gerados automaticamente em execução (não vão no ZIP)
- `config_local.json` — guarda provedor, modelo, chaves de API e `monthly_limit_usd` (somente local);
- `uso_mensal.json` — acumulador mensal (`YYYY-MM`) de chamadas, tokens e gasto estimado (US\$);
- `ultimo_lote.json` — persistência automática do lote atual (atualizado a cada SKU concluído);
- `sku_handle_cache.json` — cache local `SKU → handle` para agilizar re-auditorias;
- `cache_images/<sku>/` — cache local das imagens baixadas (com hash da URL);
- `lotes_salvos/*.json` — lotes salvos pelo usuário pelo botão `💾 Salvar Lote Atual`.

### Endpoints REST (`app.py`)
- `GET /` — interface web;
- `GET /api/state` — retorna `items`, `config` (sem expor chaves), `monthly_usage` e `batches`;
- `POST /api/config` — salva provedor, modelo, chaves e `monthly_limit_usd`;
- `POST /api/gemini_models` — lista ao vivo modelos `generateContent` liberados na chave Gemini;
- `POST /api/audit` — inicia fila de conferência local (0 tokens); protege contra fila dupla (`409`);
- `POST /api/ai_audit` — inicia fila de IA (2 workers paralelos, trava mensal `402` antes de cada SKU e parada imediata em `HTTP 402` / `RESOURCE_EXHAUSTED`);
- `GET /api/job/<id>` e `POST /api/job/<id>/cancel` — acompanhamento em tempo real e botão `⏹ Parar Fila`;
- `POST /api/review/<sku>` — alterna status `✓ Revisado`;
- `POST /api/batches/save`, `/load`, `/delete` — gerenciamento de histórico de lotes;
- `GET /api/export_csv` — exporta CSV UTF-8 com BOM (`;` para Excel BR) com 22 colunas completas de QA.

---

## 6. Benchmark Real de Modelos IA e Controle de Custos

O usuário tem assinatura **Google AI Pro** (que concede **US\$ 10/mês ≈ R\$ 65,24** em créditos mensais no Google AI Studio via conta **Prepay** com *Auto-reload* desligado + **5.000 buscas Google Search Grounding grátis/mês**). As chaves atuais do Google AI Studio começam com `AQ.` e funcionam normalmente em `https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent`.

### Benchmark real medido nos 5 SKUs da Syma (visão + Google Search)
| Modelo | Custo 5 SKUs (prompt antigo) | Média/SKU | Tempo médio/SKU | SKUs nos US\$ 10/mês | Observação |
| --- | --- | --- | --- | --- | --- |
| **`gemini-3.8-flash`** *(padrão)* | US\$ 0,085 | US\$ 0,017 | 28,5 s | ~589 *(~750–900 com prompt enxuto)* | **Melhor escolha:** pegou 100% dos erros reais (inclusive foto #4 duplicada no `56992`), 4,2× mais barato e 2,6× mais rápido |
| `gemini-4-hydrogen` | US\$ 0,241 | US\$ 0,048 | 58,7 s | ~207 | Excesso de `thinking_tokens` (até 21k em 1 SKU) |
| `gemini-4-carbon` | US\$ 0,355 | US\$ 0,071 | 75,5 s | ~140 | Mais lento; antes de aumentar o timeout para 240s, deu timeout em 2 SKUs |

Após remover a reescrita de descrições do prompt (foco 100% QA), o SKU mais pesado (`56992`) no `gemini-3.8-flash` caiu de **US\$ 0,0224 (34s)** para **US\$ 0,0148 (26,3s)** — economia real de **-34%**, fazendo 50 SKUs custarem ~**US\$ 0,55 (~R\$ 3,60)** e rodarem em ~10 minutos (2 workers paralelos).

### Trava Dupla de Segurança Financeira
1. **No Google AI Studio:** conta em modo **Pré-pago (*Prepay*)** com **Auto-reload DESLIGADO** (trava nativamente com `HTTP 402`).
2. **No App (`app.py`):** `monthly_limit_usd = 9.50` checado antes de **cada** SKU usando `uso_mensal.json` (incluindo `thinking_tokens`) + parada imediata da fila em `HTTP 402` / `RESOURCE_EXHAUSTED`.

---

## 7. Como Instalar e Usar no PC do Trabalho

1. Extraia o arquivo `Auditor_Syma_Portatil.zip` em uma pasta fixa (ex.: `C:\Ferramentas\Auditor_Syma`).
2. Certifique-se de ter **Python 3.10+** instalado (com "Add Python to PATH").
3. Dê um duplo clique em **`iniciar_auditor.bat`**:
   - Na 1ª execução, se faltarem `flask`, `pillow` ou `numpy`, ele instala automaticamente via `pip install -r requirements.txt`;
   - Abre o navegador em `http://127.0.0.1:8765`.
4. No canto superior direito (**⚙️ Conferência por IA**):
   - Cole sua **API Key do Google AI Studio**;
   - Deixe o modelo em **`gemini-3.8-flash`** e a trava em **`9.50`**;
   - Clique em **Salvar**.
5. Cole a lista de SKUs → **`▶ Conferir Agora (0 tokens)`** → **`Sel. Sem IA`** → **`✨ Rodar IA`** → use o modo **`☰ Compacto`**, dê baixa com **`✓ Revisado`** e exporte com **`⬇ Exportar CSV (Excel)`**.

---

## 8. Ideias Prontas para o Chat do Trabalho Evoluir (com Acesso ao CSV e aos Outros 2 Apps)

Como no trabalho o assistente terá acesso ao **CSV completo do ERP/Shopify** e aos **outros 2 apps do usuário**, seguem as evoluções mais valiosas já pensadas para encaixar nesta arquitetura:

1. **Importador de CSV da Syma (`POST /api/import_csv`):**
   - Ler o CSV do ERP/Shopify diretamente para cruzar campos que **não são públicos na vitrine**:
     - Produtos **inativos / rascunho / sem estoque**;
     - **Peso bruto e dimensões da embalagem** (cubagem de frete) vs. produto real;
     - **EAN / Part Number / Cor / Voltagem do ERP** vs. vitrine (ex.: detectar EAN trocado entre variações de cor como nos Redmi Buds 8 Lite);
     - **Preço de custo × preço de venda (margem negativa/zerada)** e **NCM / fiscal**;
     - **Categoria/coleção exata** do ERP vs. categoria na Shopify.
2. **Integração direta com os outros 2 apps do usuário:**
   - Botão em cada SKU reprovado para **enviar direto para a fila do app de fotos** (quando `image_status != APROVADO`) ou **para a fila do app de descrições** (quando houver erro de texto/ficha).
3. **Auditoria de catálogo inteiro (10.000+ SKUs):**
   - Camada 1 (Python, 0 tokens) pode varrer o CSV inteiro ou os 9 sitemaps em poucos minutos para gerar o mapa global de erros;
   - Para rodar IA em milhares de SKUs no futuro, adicionar suporte à **Gemini Batch API** (50% de desconto oficial nas tarifas de token).
4. **Regras específicas internas da Syma (`catalog_auditor.py`):**
   - Plug-and-play para adicionar padrão oficial de nomenclatura de títulos da Syma, regras de garantia por marca/fornecedor e lista oficial de categorias válidas.
5. **Exportação `.xlsx` formatada:**
   - Instalando `openpyxl`, gerar Excel com abas separadas (*Resumo*, *Erros Críticos*, *Fotos Reprovadas*, *Divergências Fabricante*) e formatação condicional pronta para o time.
