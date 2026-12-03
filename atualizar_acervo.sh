#!/usr/bin/env bash
# Atualiza o acervo de documentos do Programa Queimadas no hub:
#   1. baixa para source/data/publicacoes/ todos os arquivos que faltam do
#      diretório de publicações do INPE;
#   2. extrai o texto, resume e simplifica com o LLM tudo o que ainda não foi
#      processado e grava em source/data/catalogo_publicacoes.json.
# O hub (back) relê o catálogo sozinho: os documentos aparecem sem reiniciar
# nada, junto com as publicações raspadas do BibDigital.
#
# Uso (da raiz do projeto):
#   ./atualizar_acervo.sh                 # baixa tudo e processa tudo o que falta
#   ./atualizar_acervo.sh --so-baixar     # só baixa
#   ./atualizar_acervo.sh --limite 20     # processa no máximo 20 documentos
#   ./atualizar_acervo.sh --refazer       # reprocessa tudo (ex.: depois de trocar o modelo)
# Os argumentos vão direto para `python -m services.publications` (veja --help).
# Pode ser interrompido com Ctrl+C: na próxima vez ele continua de onde parou.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

# portas e modelo do .env, se houver (as mesmas variáveis do docker-compose.yml)
if [[ -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi
LLM_PORT="${LLM_PORT:-8081}"
export LLM_SERVICE_URL="http://localhost:${LLM_PORT}"

if [[ -x venv/bin/python ]]; then
  PYTHON="$ROOT/venv/bin/python"
else
  PYTHON="$(command -v python3)"
fi
if ! "$PYTHON" -c "import pymupdf4llm, requests, yaml, bs4" 2>/dev/null; then
  echo "Faltam dependências do back para $PYTHON. Instale com:" >&2
  echo "  $PYTHON -m pip install -r source/requirements.txt" >&2
  exit 1
fi

# o LLM só é necessário para processar; --so-baixar não precisa dele
if [[ " $* " != *" --so-baixar "* && " $* " != *" --help "* && " $* " != *" -h "* ]]; then
  if ! curl -sf "${LLM_SERVICE_URL}/health" >/dev/null; then
    echo "Subindo o serviço llm (docker compose up -d llm)..."
    docker compose up -d llm
    echo -n "Aguardando o modelo carregar (na primeira vez ele é baixado, ~1 GB)"
    for _ in $(seq 1 180); do
      if curl -sf "${LLM_SERVICE_URL}/health" >/dev/null; then
        break
      fi
      echo -n "."
      sleep 5
    done
    echo
    if ! curl -sf "${LLM_SERVICE_URL}/health" >/dev/null; then
      echo "O LLM não respondeu em ${LLM_SERVICE_URL} depois de 15 min; veja: docker compose logs llm" >&2
      exit 1
    fi
  fi
fi

LOG_DIR="$ROOT/source/data/publicacoes/logs"
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/atualizacao_$(date +%Y%m%d_%H%M%S).log"
echo "Log desta rodada: $LOG"

cd source
"$PYTHON" -u -m services.publications "$@" 2>&1 | tee "$LOG"
exit "${PIPESTATUS[0]}"
