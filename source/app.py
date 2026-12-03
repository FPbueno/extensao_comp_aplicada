from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS
from config.yaml_reader import ConfigReader
from services.catalog import PublicationsCatalog
from services.data_scraping import DataScraping
from services.llm import LLMService
import logging
import os
import threading
import time
import traceback
from pathlib import Path

app = Flask(__name__)
CORS(app)

config_reader = ConfigReader()
app_config = config_reader.read_config("./config/config.yaml")

params = app_config.get('configuration_parameters', [])

def get_params(param_name):
    return next((param.get(param_name) for param in params if param_name in param), None)

port = get_params('port')
host =  get_params('host')
debug = get_params('debug')
scrap_service_route = get_params('scrap_service_route')
simplify_service_route = get_params('simplify_service_route')
publications_service_route = get_params('publications_service_route')
scrap_cache_ttl_seconds = get_params('scrap_cache_ttl_seconds') or 0
queimadas_authors = get_params('queimadas_authors') or []
system_prompt = get_params('system_prompt') or ""
# no docker-compose o back acessa o LLM pelo nome do serviço (LLM_SERVICE_URL=http://llm:8080)
llm_service_url = os.getenv('LLM_SERVICE_URL') or get_params('llm_service_url')

data_scraping = DataScraping()
llm_service = LLMService(llm_service_url, system_prompt)
# gerado pelo pipeline do acervo (python -m services.publications); o back só lê
publications_catalog = PublicationsCatalog(get_params('publications_catalog'))
publications_dir = Path(get_params('publications_dir'))

# o scraping do BibDigital leva minutos (várias buscas por autor), então o
# resultado de cada lista de autores fica em memória por scrap_cache_ttl_seconds
scrap_cache = {}
# uma raspagem por vez: quem chega enquanto ela roda espera e usa o resultado,
# em vez de começar outra igual
scrap_lock = threading.Lock()


def scrap_articles(authors):
    cache_key = tuple(authors)
    with scrap_lock:
        cached = scrap_cache.get(cache_key)
        if cached and time.time() - cached["timestamp"] < scrap_cache_ttl_seconds:
            return cached["articles"]
        articles = data_scraping.search_by_authors(authors)
        scrap_cache[cache_key] = {"timestamp": time.time(), "articles": articles}
        return articles


def warm_scrap_cache():
    """
    Faz a raspagem padrão assim que o back sobe, em segundo plano: depois de
    um restart, o primeiro visitante não espera os ~100 s do BibDigital.
    """
    try:
        articles = scrap_articles(queimadas_authors)
        logging.info("Cache do BibDigital pronto: %d publicações", len(articles))
    except Exception:
        logging.error("Falha ao pré-carregar o BibDigital:\n%s", traceback.format_exc())


@app.route(scrap_service_route, methods=["POST"])
def scrap_service():
    body = request.get_json(silent=True) or {}
    authors = body.get("authors") or queimadas_authors
    if not authors:
        return jsonify({"error": "nenhum autor configurado em queimadas_authors"}), 400
    try:
        articles = scrap_articles(authors)
    except Exception:
        logging.error(traceback.format_exc())
        return jsonify({"error": "falha ao buscar artigos no BibDigital"}), 502
    return jsonify({"total": len(articles), "articles": articles})


@app.route(simplify_service_route, methods=["POST"])
def simplify_service():
    body = request.get_json(silent=True) or {}
    text = (body.get("text") or "").strip()
    if not text:
        return jsonify({"error": "nenhum texto informado para simplificar"}), 400
    try:
        simplified = llm_service.simplify(text, body.get("title"))
    except Exception:
        logging.error(traceback.format_exc())
        return jsonify({"error": "falha ao gerar a explicação simplificada no serviço de LLM"}), 502
    return jsonify({"simplified": simplified})


def visible_publications():
    """Documentos do catálogo que aparecem no hub (os duplicados ficam de fora)."""
    return {a["file"]: a for a in publications_catalog.articles() if a.get("status") in ("ok", "sem_texto")}


@app.route(publications_service_route, methods=["GET"])
def publications_service():
    try:
        articles = []
        for article in visible_publications().values():
            # o download sai do arquivo local (data/publicacoes), quando ele existe
            path = publications_dir / article["file"]
            size = path.stat().st_size if path.is_file() else None
            articles.append({**article, "downloadable": size is not None, "size": size})
    except Exception:
        logging.error(traceback.format_exc())
        return jsonify({"error": "falha ao ler o catálogo de publicações do acervo"}), 500
    return jsonify({"total": len(articles), "articles": articles})


@app.route(f"{publications_service_route}/arquivo/<path:file_name>", methods=["GET"])
def publication_file_service(file_name):
    """Baixa o documento original de uma publicação do acervo (só os que estão no catálogo)."""
    if file_name not in visible_publications():
        return jsonify({"error": "documento não encontrado no acervo"}), 404
    if not (publications_dir / file_name).is_file():
        return jsonify({"error": "o arquivo deste documento ainda não foi baixado para o servidor"}), 404
    return send_from_directory(publications_dir.resolve(), file_name, as_attachment=True)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    threading.Thread(target=warm_scrap_cache, daemon=True).start()
    app.run(host=host, port=port, debug=debug)
