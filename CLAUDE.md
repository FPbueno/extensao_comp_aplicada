# CLAUDE.md

Orientações para o Claude Code (e para quem mais trabalhar neste repositório).

## Contexto do projeto

**Hub de Divulgação Científica do Programa Queimadas: Simplificação da Linguagem Técnica com Uso de LLMs.**
Projeto da disciplina *Extensão em Computação Aplicada e Tecnologias Digitais*, de Caique Frederico Pereira de Moura e Fillipe Bueno de Almeida.

- **O que é:** uma página web que funciona como hub (vitrine) das produções científicas e tecnológicas do Programa Queimadas do INPE. O diferencial é usar LLMs para reescrever resumos acadêmicos, relatórios técnicos e descrições de pesquisa em linguagem acessível, clara e didática.
- **Para quem:** o público geral, incluindo estudantes, professores da educação básica, jornalistas, gestores públicos e cidadãos interessados no meio ambiente. Hoje a produção científica do programa fica restrita a artigos e relatórios com forte rigor técnico; o hub quer democratizar esse conhecimento.
- **Como é usado:** o visitante navega por um catálogo visual das pesquisas, lê um *overview* simplificado gerado com LLM (objetivo, método e aplicações práticas) e pode **alternar entre a explicação simplificada e as informações ou publicações técnicas originais**.
- **Destino:** ser integrado à plataforma do BDQueimadas (<https://data.inpe.br/queimadas/>) como um módulo/seção. Por isso o front segue a identidade visual desse portal.

Entregas previstas até o fim da disciplina:

1. **Protótipo funcional do hub**, com interface pronta para futura integração ao BDQueimadas.
2. **Pipeline de simplificação textual com LLM**, via engenharia de prompts e PLN.
3. **Conjunto inicial de projetos catalogados**: uma amostra real de pesquisas do programa já processadas, para demonstração e validação.

A proposta é preliminar e pode mudar ao longo da disciplina. Prefira entregas concretas e realistas a soluções grandes.

## Arquitetura

Três serviços no `docker-compose.yml`:

```
navegador ──> front (nginx :80) ──/api/*──> back (Flask :5555) ──> llm (llama.cpp :8080)
                                                  ├──> BibDigital/INPE (scraping)
                                                  └──> data/catalogo_publicacoes.json
                                                          ↑ gerado por `python -m services.publications`
                                                            (acervo de PDFs do programa + llm)
```

| Serviço | Pasta | Tecnologia | Porta interna | Porta no host |
|---|---|---|---|---|
| `front` | `web/` | React 19 + Vite 8; build servido por nginx | 80 | `8080` (`FRONT_PORT`) |
| `back` | `source/` | Flask (Python 3.12) | 5555 | `127.0.0.1:5000` (`BACK_PORT`) |
| `llm` | (imagem oficial) | llama.cpp server `ghcr.io/ggml-org/llama.cpp:server-b11277` | 8080 | `127.0.0.1:8081` (`LLM_PORT`) |

- O navegador só fala com o `front`. O nginx serve o build do React e repassa `/api/*` para `http://back:5555/*`, então não há CORS nem URL de API fixa no código do front.
- O `back` concentra a lógica: o scraping do BibDigital e o pipeline de simplificação (prompts).
- O hub tem **duas fontes** de publicações: o BibDigital (scraping a cada consulta, com cache) e o **acervo de documentos do programa**, processado antes, em lote, pelo pipeline `services/publications.py` (veja abaixo). O front mostra as duas juntas, deduplicadas por DOI ou título.
- O `llm` é só o runtime de inferência, com API compatível com a da OpenAI (`POST /v1/chat/completions`). Para trocar de servidor (Ollama, vLLM, API externa), basta mudar `LLM_SERVICE_URL`.
- O modelo (por padrão `Qwen/Qwen2.5-1.5B-Instruct-GGUF`, arquivo `qwen2.5-1.5b-instruct-q4_k_m.gguf`) é baixado do Hugging Face na primeira subida e fica no volume `llm-cache`. Para trocar de modelo, use `LLM_MODEL_REPO`/`LLM_MODEL_FILE` no `.env`, e não o `config.yaml`.
- A porta 5555 **não** é publicada no host, porque nesta máquina ela já é usada por um processo do VS Code. Por isso o back aparece em `localhost:5000`.

## Estrutura

```
docker-compose.yml        # orquestra front, back e llm
atualizar_acervo.sh       # baixa e processa o acervo de documentos do programa
.env.example              # portas e modelo (copie para .env para sobrescrever)
source/                   # serviço back (Flask)
  app.py                  # rotas; lê config/config.yaml via get_params()
  config/config.yaml      # configuração do back (rotas, autores, system_prompt...)
  services/data_scraping.py  # scraping do BibDigital (DataScraping)
  services/llm.py         # cliente do serviço llm (LLMService)
  services/file_reader.py # PDF/HTML/Word -> .txt, com OCR de páginas escaneadas (FileReader)
  services/publications.py   # pipeline do acervo: baixa, extrai, resume e simplifica (CLI)
  services/catalog.py     # leitura/gravação do catálogo do acervo (PublicationsCatalog)
  data/catalogo_publicacoes.json  # catálogo do acervo, gerado pelo pipeline (versionado)
  data/publicacoes/       # documentos baixados do acervo e textos extraídos (fora do git)
  data/                   # PDFs avulsos de teste e os .txt gerados
  Dockerfile, requirements.txt
web/                      # serviço front (React + Vite)
  nginx.conf, Dockerfile  # build multi-stage: node:22-slim -> nginx:1.30-alpine
  vite.config.js          # proxy de /api no `npm run dev`
  src/api.js              # todas as chamadas HTTP ao back
  src/hooks/              # useArticles, useCatalogFilters, useSimplifications
  src/components/         # um componente por arquivo + *.module.css
  src/styles/tokens.css   # tokens da identidade visual do INPE
  src/assets/brand/       # logotipos oficiais (INPE e Programa Queimadas)
```

## Como rodar

```bash
docker compose up --build        # sobe tudo; abra http://localhost:8080
docker compose logs -f back      # acompanhar o scraping
docker compose up -d --build --no-deps front   # rebuild só do front, sem reiniciar o back
docker compose down              # parar (o modelo continua no volume llm-cache)
```

Sem `--no-deps`, rebuildar o front também recria o back, e o cache em memória do scraping se perde.

Na primeira vez, o `llm` baixa o modelo (cerca de 1 GB) antes de ficar `healthy`, e a primeira consulta de publicações leva cerca de 2 minutos (veja "Scraping" abaixo).

Desenvolvimento fora do Docker:

- **Back:** `cd source && pip install -r requirements.txt && python app.py`. Rode a partir de `source/`, porque o `app.py` abre `./config/config.yaml`. O LLM é acessado em `llm_service_url` (`http://localhost:8081`, a porta publicada pelo compose); para ter só o LLM no ar, use `docker compose up llm`.
- **Front:** `cd web && npm install && npm run dev`. O Vite 8 exige **Node ≥ 20.19** (recomendado 22 LTS); a máquina de desenvolvimento ainda tem Node 18. O proxy do Vite manda `/api` para `http://localhost:5000` (o back do compose); para usar um Flask local, rode `VITE_API_PROXY=http://localhost:5555 npm run dev`. Se o front for servido longe do back (ex.: dentro do BDQueimadas), defina `VITE_API_BASE_URL` no build.
- Não há testes automatizados ainda. Para validar o front, use `npm run build` e a página no navegador; para validar o back, use `curl` nas rotas abaixo.

## API do back

Os erros usam o formato `{"error": "<mensagem em português>"}`, com status 400 para entrada inválida e 502 quando um serviço externo (BibDigital ou LLM) falha.

| Rota | Corpo | Resposta |
|---|---|---|
| `POST /scrapping` | `{"authors": [...]}` (opcional; padrão `queimadas_authors`) | `{"total", "articles": [...]}` |
| `POST /simplify` | `{"title", "text"}` | `{"simplified"}` |
| `GET /publicacoes` | — | `{"total", "articles": [...]}` (catálogo do acervo) |
| `GET /publicacoes/arquivo/<arquivo>` | — | o documento original, como download (só arquivos do catálogo) |

Pelo front, as mesmas rotas ficam em `/api/scrapping`, `/api/simplify`, `/api/publicacoes` e `/api/publicacoes/arquivo/...`. Cada artigo tem `citation_key`, `reference_type` (tipos do BibDigital, ex.: `Journal Article`), `authors` (`"Sobrenome, Nome; ..."`), `year`, `title`, `link`, `identifier`, `doi`, `abstract` (pode ser `null`), `matched_authors` (quais autores do config deram match) e `source`. Os do acervo (`source: "acervo_queimadas"`) trazem também `file`, `format`, `citation` (referência ABNT), `category`, `summary` (resumo técnico gerado pelo LLM quando não há `abstract`), `summary_source`, `simplified` (explicação já pronta), `status` (`ok` ou `sem_texto`) e, calculados na hora pela rota, `downloadable` e `size` (o arquivo está em `data/publicacoes/`?).

## Configuração do back

`source/config/config.yaml` é uma lista de pares chave/valor lida por `get_params()` em `app.py`. Variáveis de ambiente sobrescrevem só o que muda entre ambientes (hoje, `LLM_SERVICE_URL`).

- `system_prompt`: prompt base da simplificação. É o principal ponto de iteração do pipeline de LLM.
- `queimadas_authors`: pesquisadores do programa usados no scraping.
- `scrap_cache_ttl_seconds`: tempo de vida do cache em memória do `/scrapping` (6 h). O cache se perde quando o container reinicia.

## Scraping do BibDigital (`source/services/data_scraping.py`)

- Para cada autor, busca pelo primeiro nome **e** pelo sobrenome, porque cada busca só retorna os 10 resultados mais recentes e nomes comuns enterram os artigos certos. Depois valida sobrenome + inicial (`_author_matches`) e deduplica por DOI.
- Para cada artigo novo, baixa a página de metadados completos, de onde saem a lista completa de autores, o DOI e o resumo (`abstract`).
- É **lento**: a busca completa dos 8 autores do config leva cerca de 100 s (medido em out/2026; até ~35 s para um único autor). Não chame em loop; o `app.py` guarda o resultado em cache e o front compartilha uma única requisição entre montagens (StrictMode). Para o primeiro visitante não esperar depois de um restart, o `app.py` faz a raspagem padrão em segundo plano assim que sobe (`warm_scrap_cache`); requisições que chegam no meio dela esperam a mesma raspagem (`scrap_lock`), em vez de começar outra. Enquanto isso, o front já mostra as publicações do acervo, com um aviso de que as do BibDigital ainda estão chegando.
- Muitos resumos estão em inglês; o `system_prompt` pede a resposta sempre em português.

## Acervo do programa (`source/services/publications.py`)

O portal do BDQueimadas lista as "Produções Técnicas e Científicas" como arquivos soltos em <https://dataserver-coids.inpe.br/queimadas/queimadas/Publicacoes-Impacto/documentos/>: são ~380 arquivos (~620 MB), de 1986 até hoje, quase todos PDF, mais alguns `.htm`, `.mht`, `.doc`, `.docx` e imagens. O pipeline transforma esse acervo em publicações do hub, que aparecem junto com as do BibDigital. **Por enquanto ele roda à mão** (a ideia é depois disparar sozinho quando a pasta mudar).

O jeito mais simples é o script da raiz, que sobe o LLM se preciso, usa a `venv/` (ou o `python3`) e grava um log em `source/data/publicacoes/logs/`. Ele primeiro baixa **todos** os arquivos que faltam e depois processa tudo o que ainda não está no catálogo:

```bash
./atualizar_acervo.sh                             # baixa tudo e processa tudo (horas na 1ª vez)
./atualizar_acervo.sh --so-baixar                 # só baixa (não precisa do LLM)
./atualizar_acervo.sh --limite 10                 # processa no máximo 10 documentos
./atualizar_acervo.sh ARQUIVO.pdf                 # só estes documentos
./atualizar_acervo.sh --sem-download              # só o que já está em data/publicacoes/
./atualizar_acervo.sh --refazer                   # reprocessa (ex.: depois de trocar o modelo ou um prompt)
./atualizar_acervo.sh --so-metadados              # só recalcula título, autores, ano e tipo (minutos, sem refazer resumos)
```

Os argumentos são os de `cd source && python -m services.publications` (veja `--help`). Enquanto o pipeline roda, o LLM fica ocupado, e as explicações geradas sob demanda no hub (`/simplify`, para o BibDigital) esperam na fila.

- **Incremental:** o catálogo é salvo a cada documento (pode interromper com Ctrl+C) e só é refeito o que é novo ou cujo arquivo mudou (sha256). Uma trava (`data/publicacoes/.atualizacao.lock`) impede duas atualizações ao mesmo tempo, que gravariam o catálogo uma por cima da outra. Depois de mexer na leitura da bibliografia ou na busca de títulos, use `--so-metadados` em vez de `--refazer`. Falhas (LLM fora do ar, `.doc` sem antiword) não são gravadas e são tentadas de novo na próxima rodada. Arquivos idênticos ficam marcados como `duplicado`.
- **Metadados:** vêm da bibliografia oficial do programa (`pub_queimadas.pdf`, no mesmo diretório, padrão ABNT), que liga ~287 dos ~370 documentos a autores, título, ano, DOI e seção (a seção vira o `reference_type`). A bibliografia tem erros de digitação e links cortados, e o parser (`Bibliography`) tolera os mais comuns. Para os outros documentos: título dos metadados do PDF, extraído pelo LLM ou a primeira linha com cara de título (cada um só é aceito se aparecer no texto; senão, o nome do arquivo), ano do nome do arquivo ou do título, pesquisadores pelo sobrenome no nome do arquivo ou pelo nome no começo do texto.
- **Resumo:** se o documento tem um resumo dos autores ("RESUMO:", "Abstract.", ou a tabela "A B S T R A C T" da Elsevier), ele é usado como está (`abstract`). Artigos no formato da Nature, com o resumo sem título, não são detectados e caem no resumo pelo LLM. Senão, o LLM resume em partes (`summary`): até 2 trechos de 7.000 caracteres do começo e 1 do fim, já sem as referências, e depois junta os resumos parciais. A explicação simplificada (`simplified`) parte de um dos dois. `summary_source` diz qual foi a base, e o front identifica tudo o que foi gerado por IA.
- **Sem texto aproveitável** (pôster só com figuras, scan ilegível): entra no catálogo com `status: "sem_texto"` e aparece no hub só com metadados e link. Imagens (`.jpg`, `.gif`) e as próprias bibliografias (`publications_ignore`) ficam de fora.
- **Tempo:** ~20 s por trecho mandado ao LLM; um documento com resumo dos autores leva ~15 s, e um sem resumo ~1,5–2 min, mais o OCR dos scans (~9 s por página, em paralelo).
- **Docker:** o back monta `./source/data` como volume somente leitura e relê o catálogo quando ele muda, sem rebuild nem restart. O download dos documentos no hub sai dessa pasta.
- **No front:** os documentos do acervo têm um selo discreto com o formato de origem (PDF, DOCX, HTML) no card e, no modal, uma faixa "Documento original" com o botão de baixar. O catálogo tem um filtro por fonte (BibDigital ou acervo).
- `.doc` (Word 97-2003) precisa do `antiword` instalado (`sudo apt install antiword`); sem ele, esses 3 arquivos ficam como falha.

## Conversão de PDFs em texto (`source/services/file_reader.py`)

Alguns artigos do hub só existem em PDF. O `FileReader` gera um `.txt` de mesmo nome, ao lado de cada PDF, para servir de entrada ao LLM. Ele também lê `.htm`/`.html`/`.mht` (BeautifulSoup) e `.docx`/`.doc` (`read_document`):

```bash
cd source && python -m services.file_reader          # todos os PDFs de source/data/
python -m services.file_reader data/x.pdf --sobrescrever   # um arquivo, refazendo o .txt
```

- **Texto digital:** extraído pelo `pymupdf4llm` (vem com o PyMuPDF 2.x), que usa um modelo de layout (ONNX) para a ordem de leitura e para descartar cabeçalhos e rodapés. O texto de figuras é descartado, porque mapas e fotos só geram lixo.
- **Páginas escaneadas:** passam por OCR com o Tesseract **embutido no PyMuPDF**, sem instalar nada no sistema. Os modelos `tessdata_fast` (por+eng, ~6 MB) são baixados na primeira vez para `~/.cache/hub_queimadas/tessdata`, ou lidos de `TESSDATA_PREFIX`. O OCR roda em paralelo, uma página por processo, a ~9 s por página. Páginas deitadas ou de cabeça para baixo são detectadas e giradas.
- **Escolha do modelo de OCR** (testado em nov/2026, num scan de 1986 a 96 dpi e em páginas degradadas de propósito): o `tessdata_fast` errou 5–9% das palavras, o mesmo que o `tessdata_best`, acertou mais acentos em português e foi 5× mais rápido. O RapidOCR foi pior no texto datilografado (troca `l`/`I`/`1`).
- **Armadilha:** o modelo de layout apaga o texto invisível (a camada de OCR) de qualquer página que também tenha texto visível. Por isso cada página que passa por OCR é **substituída** pela versão "imagem + texto do OCR", e não sobreposta. Pelo mesmo motivo, só são tratadas como scan as páginas com menos de 200 caracteres de texto digital; se houver algum texto, a imagem precisa cobrir 90% da página.
- `--forcar-ocr` refaz todas as páginas por OCR, para PDFs cujo texto digital sai embaralhado. O relatório avisa quando o texto final parece ilegível, com base na proporção de palavras funcionais (de, que, the, of…).

## Identidade visual (front)

Ela é baseada no portal <https://data.inpe.br/queimadas/> e no Guia de Estilo oficial (<https://data.inpe.br/queimadas/design-system/>).

- **Tokens** em `web/src/styles/tokens.css`, com **os mesmos nomes de variáveis CSS do portal** (`--primary-color-*`, `--secondary-color-*`, `--neutral-gray-*`, `--institutional-blue-*`). Mantenha esses nomes para facilitar a integração.
- **Cores oficiais:** primária *Primary Red* `#cf4c39`; secundária *Secundary Orange* `#e69627`. O azul institucional `#3478b7` vai no texto do logotipo do cabeçalho e o laranja `#f79c04` nos ícones dos cards.
- **Fonte:** Rawline (carregada de `fonts.cdnfonts.com`, como no portal), com fallback para Raleway.
- **Ícones:** Font Awesome (`@fortawesome/react-fontawesome`), o mesmo do portal.
- **Padrões do portal reproduzidos:** títulos de seção em caixa-alta com ícone de fogo entre linhas (`SectionTitle`); cards cinza-claro (`--neutral-gray-50`, raio 15px, sombra `0 3px 6px rgba(0,0,0,.16)`) com ícone laranja em círculo branco; cabeçalho branco com logos do INPE e do programa; rodapé recolhível com títulos sublinhados em laranja.
- **Logotipos** (`web/src/assets/brand/`): são oficiais. O guia pede para não distorcer, não mudar as cores e não aplicar sombra, gradiente ou contorno; use-os sobre fundo neutro, com área de respiro, e em fundo escuro use a versão invertida.
- **Contraste:** texto branco sobre `#cf4c39` não atinge o AA para texto normal. Em botões, use `--primary-color-600` ou mais escuro.

## Convenções

- **Idioma:** interface, comentários, docstrings e mensagens de erro da API em português do Brasil; identificadores de código em inglês (padrão do código existente).
- **Back:** cada integração é uma classe em `source/services/` (`DataScraping`, `LLMService`), instanciada em `app.py`. As rotas e parâmetros ficam no `config.yaml`.
- **Front:** componentes funcionais, um por arquivo, com CSS Modules. As chamadas HTTP passam por `src/api.js` e o estado de dados fica em hooks (`src/hooks/`). Sem bibliotecas de UI; os estilos usam os tokens.
- **Texto gerado por LLM** deve sempre aparecer identificado como tal na interface e com acesso ao texto original. É uma questão de responsabilidade científica.
- Não versionar `node_modules/`, `dist/`, `__pycache__/`, `.env` nem `venv/`.

## Próximos passos sugeridos

- **Persistência e pré-processamento:** o acervo do programa já é processado em lote (`services/publications.py`). Falta fazer o mesmo com o BibDigital, que ainda faz o scraping na consulta e gera a explicação sob demanda em `/simplify`.
- **Acervo automático:** disparar o pipeline sozinho quando houver documento novo (observar `data/publicacoes/` ou consultar o diretório do INPE periodicamente).
- **Qualidade do pipeline:** o modelo de 1.5B (Q4) gera em ~7 s, mas erra termos técnicos (*lightning* virou "estrelas" ou "trovões" em vez de "raios") e ignora o formato pedido (devolve um parágrafo único e longo). Vale testar modelos maiores (Qwen2.5 3B/7B Instruct), saída estruturada (objetivo / como foi feito / por que importa) com `response_format` JSON schema do llama.cpp, métricas de legibilidade e fidelidade, e revisão humana.
- **Curadoria:** incluir projetos além de artigos (relatórios, sistemas) e permitir a revisão dos textos pelos pesquisadores.
- **Integração ao BDQueimadas:** `base` configurável no Vite para servir em um subcaminho, e cabeçalho/rodapé reais do portal (`components/loader.js`).
- **Encoding do BibDigital:** as páginas declaram `ISO-8859-1`, mas usam caracteres do Windows-1252. O navegador trata esse rótulo como Windows-1252; o `requests`, não, e o travessão (byte `0x96`) vira um caractere de controle invisível ("Landsat–Sentinel-2" aparece como "LandsatSentinel-2"). Definir `response.encoding = "cp1252"` nas respostas do `DataScraping` resolve. Já "ContemporaryFire" vem colado do próprio registro no BibDigital.
