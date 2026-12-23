# Plano — Auditor Syma

## Objetivo e Escopo
Manter o **Auditor Syma** como etapa final de QA pós-publicação na vitrine Shopify da Syma Solutions, integrado ao fluxo operacional:

`Trello → Catálogo Shopify → Fotos por SKU / Painel de anúncios → Preenchedor Dados SITE/INTERSIG → Shopify → Auditor Syma`

Arquivos principais do escopo em `C:\Users\Master\Documents\ChatGPT\Auditor Syma`:
- `app.py` (servidor Flask local, fila de auditoria, persistência atômica, segurança e exportação CSV)
- `syma_scraper.py` (coleta da vitrine pública, separação de variantes e extração HTML)
- `syma_ecosystem.py` (leitura do catálogo local e integração com lotes/recibos do Painel de anúncios)
- `catalog_auditor.py` (regras determinísticas locais de catálogo, EAN, atributos e combinação de status)
- `image_auditor.py` (auditoria visual de imagens por pixel com fallback em Pillow puro)
- `ai_auditor.py` (auditoria por IA via Gemini com controle de orçamento e schema)
- `templates/index.html` (interface web local)
- `tests/test_auditor_syma.py` (suíte automatizada com mocks)
- `iniciar_auditor.bat`, `Verificar Auditor.bat`, `config_local.example.json`, `requirements.txt`, `.gitignore`
- Scripts utilitários adicionados posteriormente na pasta por outra sessão: `importar_vitrine_json.py` e `checar_fotos.py` (preservados sem alteração)

## Funcionalidades
- **Catálogo local:** prioriza `..\Marketplace cadastro\extensao\catalogo-inicial.csv` (11 colunas) com fallback para `Catalogo-Shopify-completo.csv` (7 colunas), mapeando `SKU → handle` sem depender do `suggest.json` e preservando zeros à esquerda.
- **Integração com Painel de anúncios:** importa lotes de `Lotes de anúncios/<ID>/` (`pedido.json`, `grupo-*.txt`, recibos `intersig-*.json`) e executa diff gratuito (0 tokens) dos 4 campos preparados contra a vitrine (`Painel × Vitrine`).
- **Auditoria em camadas:**
  1. Regras locais determinísticas de catálogo e diff `Painel × Vitrine` (0 tokens).
  2. Auditoria visual de imagens por pixel (`numpy` opcional com fallback em Pillow puro).
  3. Auditoria por IA via Gemini separada em **IA: Só Fotos** e **IA: Completa**.
- **Interface e exportação:** seleção por itens visíveis (`VIS_ALL`, `VIS_NO_AI`, `VIS_CRIT`) separada de lote inteiro (`BATCH_ALL`), aviso de itens selecionados ocultos por filtro, cópia rápida de SKUs pendentes de foto ou texto, opção `Rebaixar fotos` e exportação CSV protegida contra CSV injection.

## Decisões de Arquitetura e Negócio
- **Escopo delimitado:** não duplicar *Fotos por SKU*, *Painel de anúncios* nem *Preenchedor Dados SITE/INTERSIG*; não alterar Shopify ou INTERSIG automaticamente; manter fora de escopo auditoria fiscal/NCM, custos e margens sem fonte adequada.
- **IA exclusiva via Gemini:** suporte a OpenAI removido; chave enviada exclusivamente no header `x-goog-api-key` (nunca na query string).
- **Segurança local:** `config_local.json` nunca deve ser empacotado ou versionado (`.gitignore`); todo `POST` exige validação de `Host`, `Origin` e `X-Auditor-Token` (`SESSION_TOKEN`); JSONs persistidos usam escrita atômica; links na UI validados com `https?://`.
- **Dependências Python:** `numpy` tornado opcional para permitir execução imediata em Python 3.14.4 apenas com `Flask` e `Pillow`.
- **Comparativo de QA registrado:** nas auditorias independentes recebidas pelo usuário, o **Astra 6.3** foi superior em regras de negócio e análise do catálogo real da Syma, enquanto o **Gemini 4 Neon** foi superior em segurança local e detecção de bugs de parsing HTML/entrada.

## Regras de Negócio e Validação
- **Alinhamento com `validador-anuncio.cjs`:** limite máximo de **65 caracteres** no título; remoção do alerta de garantia ausente na descrição; detecção de marcadores vazados (`OBS DO GEMINI`, `Conferência do Codex/Antigravity`, `Pendência de revisão`, `Aguardando confirmação`, `javascript:`, URLs no corpo).
- **EAN / Código de barras (`validate_ean`):** distingue `valid`, `missing`, `internal_sku_code` (ex.: `058547` para SKU `58547`, ~4.013 casos reais tratados como `info`, não erro e nunca enviados como EAN à IA), `invalid_length` e `invalid_checksum`.
- **SKUs duplicados no catálogo real:** `55734`, `55733`, `55673`, `55657`, `55653`, `55645`, `55641`, `55639` são sinalizados como ambíguos — nunca selecionar silenciosamente um registro.
- **Contradições por campo:** extrair atributos separadamente entre título e especificações (tensão `127V` vs `220V`, capacidade `GB`/`TB`, `Cor:`), sem converter `110V` automaticamente em `127V`.
- **Disponibilidade e rede:** `fetch_status` distinto (`ok`, `partial_page`, `not_found`, `network_error`) e falha de download de imagem marcada como `INCONCLUSIVO` (`download_failed`) — indisponibilidade nunca vira produto inexistente ou imagem defeituosa.
- **Variantes e imagens:** distinguir escopo da imagem (`variant` | `shared` | `single`); regra de JPEG `<= 32 KB` só alerta se acompanhada de `blockiness >= 1.26` ou `sharpness < 8.0`.
- **Invalidação e revisão:** assinatura SHA-256 do conteúdo e das imagens em `_audit_one_sku` invalida `reviewed`, arquiva análise anterior (`previous_ai` + histórico) quando há alteração e descarta respostas atrasadas da IA de versões anteriores.
- **Prompt e status da IA:** proibir `syma.com.br` como fonte factual; normalizar acentuação e tratar status desconhecido como `ATENÇÃO` (nunca `OK`); CSV exportado distingue `"OK"` de `"Não verificado"` via `checks_performed`.

## Critérios de Aceite
- `Verificar Auditor.bat` (`python -m unittest discover -s tests -v`) passando integralmente sem falhas, erros ou warnings.
- Nenhuma credencial ou chave real em arquivos versionados, pacotes ZIP ou memória compartilhada.
- Nenhuma alteração de código sem autorização explícita do usuário.
