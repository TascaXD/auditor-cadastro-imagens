# Handoff — Auditor Syma

## Estado e Versão Git
- **Diretório oficial:** `C:\Users\Master\Documents\ChatGPT\Auditor Syma`
- **Repositório Git:** ainda **não inicializado** (`.git` ausente).
- **Origem consolidada:** código extraído de `Auditor_Syma_Portatil.zip` com exclusão do `config_local.json` original (que continha chave Gemini exposta no ZIP) e aplicação das correções validadas pelas duas auditorias de QA.
- **Arquivos adicionais de outra sessão (16/12/2026):** `importar_vitrine_json.py`, `checar_fotos.py` e artefatos locais (`relatorio_fotos.csv`, `relatorio_fotos.html`, `relatorio_fotos_cache.json`, `ultimo_lote.json`, `uso_mensal.json`, `sku_handle_cache.json`), mantidos intactos.

## Bugs e Melhorias Corrigidos neste Chat
1. **Segurança e empacotamento:**
   - `config_local.json` excluído do projeto e incluído no `.gitignore`; `config_local.example.json` atualizado para Gemini apenas.
   - Proteção em todo `POST` (`@app.before_request`) validando `Host`, `Origin` e `X-Auditor-Token` (`SESSION_TOKEN`), além de `400` para JSON inválido.
   - Chave Gemini movida da query string (`?key=`) para o header `x-goog-api-key`.
   - Escrita atômica (`_atomic_write_text`), proteção contra CSV injection (`_csv_safe`) e validação `safeUrl()` (`https?://`) na UI.
2. **Scraping e catálogo (`syma_scraper.py`, `catalog_auditor.py`):**
   - `_ElementExtractor` corrigido com `VOID_TAGS` e `handle_startendtag` para não quebrar em `<br>`, `<img>` e `<hr>`.
   - Diferenciação real de `fetch_status` (`ok`, `partial_page`, `not_found`, `network_error`) e remoção de falso alerta para `compare_at_price == "0.00"`.
   - Separação de imagens por variante (`variant` | `shared` | `single`).
   - `validate_ean` reconhece código interno de 6 dígitos (ex.: `058547`) como `info`; detecta contradições de voltagem (`127V` vs `220V`), capacidade (`GB`/`TB`) e `Cor:` entre título e especificações sem converter `110V` em `127V`.
   - Alinhamento com `validador-anuncio.cjs`: título máx. 65 caracteres, remoção de alerta de garantia ausente, remoção de letras soltas em `_extract_series_numbers` e da regra fixa de filme Instax `> 150g`, generalização de divergência de cor/EAN na URL e normalização estrita de status da IA.
3. **Imagens, fila, integração e interface (`image_auditor.py`, `syma_ecosystem.py`, `app.py`, `templates/index.html`):**
   - `numpy` opcional em `image_auditor.py` com fallback em Pillow puro (`gray.tobytes()`, sem `DeprecationWarning`), `force_refresh`, regra `<= 32 KB` condicionada a `blockiness`/`sharpness`, e falha de download tratada como `INCONCLUSIVO`.
   - `_parse_skus` limpa `\` e `/` preservando zeros à esquerda; `_run_batch_job` protegido com `try/except` por SKU e `finally`; `_check_cross_sku_duplicates` recomputa corretamente também quando a duplicidade desaparece.
   - Assinatura SHA-256 em `_audit_one_sku` invalida revisão e arquiva IA anterior ao detectar alteração; orçamento IA reservado sob `STATE_LOCK` e respostas atrasadas descartadas.
   - Novo módulo `syma_ecosystem.py` para leitura do catálogo local (`catalogo-inicial.csv` / `Catalogo-Shopify-completo.csv`) e importação de lotes do Painel com diff gratuito (`Painel × Vitrine`).
   - UI atualizada com `IA: Só Fotos` vs `IA: Completa`, seleção por visíveis (`selectPreset`), aviso de selecionados ocultos, cópia rápida de SKUs pendentes e opção `Rebaixar fotos`.

## Testes Verificados
- Suíte `tests/test_auditor_syma.py` executada com `python -m unittest discover -s tests -v`: **16/16 passando, 0 falhas, 0 erros, 0 warnings** (com mocks para rede e IA; sem chamadas pagas nem execução ao vivo no navegador).

## Pendências e Próximos Passos
1. **Higiene de credencial:** revogar/substituir a chave Gemini antiga caso `Downloads\Auditor_Syma_Portatil.zip` tenha circulado externamente, e remover a cópia antiga na pasta `scratch` da conversa após conferência.
2. **Versionamento Git (opcional):** se o usuário desejar inicializar Git em `C:\Users\Master\Documents\ChatGPT\Auditor Syma`, revisar o `.gitignore` para cobrir também os artefatos locais dos scripts recentes (`relatorio_fotos*.csv/html/json`).
3. **Teste ao vivo:** iniciar via `iniciar_auditor.bat` e validar com lote real da vitrine e do Painel de anúncios.
4. **Evoluções opcionais mapeadas no QA e ainda não implementadas:**
   - Comparar fotos preparadas localmente (`Downloads\<SKU>\` do *Fotos por SKU*) contra as fotos publicadas na vitrine (tolerante a recompressão/escala e independente da ordem da capa).
   - Permitir marcar falso positivo por regra com justificativa e invalidação automática se o atributo/imagem mudar.
   - Comparação visual normalizada entre SKUs (além de MD5) e cobertura de IA além das 8 primeiras imagens.
   - Empacotamento de novo ZIP portátil limpo com verificação automática que impeça incluir `config_local.json`.
5. **QA independente:** executar nova rodada de QA após os testes ao vivo ou novas alterações de risco.
