"""
Pipeline do acervo "Produções Técnicas e Científicas" do Programa Queimadas:
os documentos (PDF, HTML, Word) publicados no servidor de dados do INPE, de
1986 até hoje, que o portal do BDQueimadas só lista como arquivos soltos.

Para cada documento, o pipeline:
  1. baixa para data/publicacoes/ todos os arquivos do diretório que ainda
     não estão lá (imagens inclusive, para a pasta ser uma cópia do acervo);
  2. busca os metadados (autores, título, ano, tipo, DOI) na bibliografia
     oficial do programa (pub_queimadas.pdf, no mesmo diretório);
  3. extrai o texto com o FileReader (com OCR nas páginas escaneadas);
  4. usa o resumo do próprio autor, se o documento tiver um; senão, gera um
     resumo técnico com o LLM a partir do começo e do fim do texto;
  5. gera a explicação simplificada, com o mesmo system_prompt do /simplify;
  6. grava tudo em data/catalogo_publicacoes.json, servido em /publicacoes.

O catálogo é salvo a cada documento e o pipeline é incremental: só processa o
que é novo ou mudou (pelo hash do arquivo). Pode ser interrompido com Ctrl+C.

Uso, a partir de source/ (com o LLM no ar: docker compose up llm), ou pelo
script ../atualizar_acervo.sh, que sobe o LLM e repassa os mesmos argumentos:
    python -m services.publications                 # baixa tudo o que falta e processa tudo
    python -m services.publications --so-baixar     # só baixa os arquivos que faltam
    python -m services.publications --limite 10     # processa no máximo 10 documentos
    python -m services.publications --sem-download  # só o que já está em data/publicacoes/
    python -m services.publications ARQUIVO [...]   # só estes documentos (pelo nome do arquivo)
    python -m services.publications --refazer       # reprocessa mesmo o que já está no catálogo
    python -m services.publications --so-metadados  # só recalcula título, autores, ano e tipo
"""

import argparse
import contextlib
import fcntl
import hashlib
import html
import logging
import os
import re
import sys
import time
import unicodedata
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

import pymupdf
import requests

from config.yaml_reader import ConfigReader
from services.catalog import PublicationsCatalog
from services.data_scraping import DataScraping
from services.file_reader import MIN_LEGIBILITY, SUPPORTED_SUFFIXES, FileReader, _legibility
from services.llm import LLMService

SOURCE_DIR = Path(__file__).resolve().parent.parent
IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff")

# Trechos mandados ao LLM quando o documento não tem resumo: o começo
# (introdução, objetivo, método) e o fim (conclusões), já sem as referências.
# 7.000 caracteres dão ~1.900 tokens, que cabem com folga no contexto de
# 4.096 tokens junto com o prompt e a resposta; cada trecho leva ~20 s.
CHUNK_CHARS = 7000
HEAD_CHUNKS = 2
# documentos com menos texto que isso (pôsteres só com figuras, páginas de
# índice) não têm o que resumir
MIN_TEXT_CHARS = 400


def load_params():
    """Parâmetros do config.yaml, como o get_params() do app.py."""
    config = ConfigReader().read_config(SOURCE_DIR / "config" / "config.yaml")
    return {key: value for item in config.get("configuration_parameters", []) for key, value in item.items()}


class PublicationsSource:
    """Diretório de documentos do programa no servidor de dados do INPE (uma listagem do Apache)."""

    LISTING_LINK = re.compile(r'<td class="indexcolname"><a href="([^"?/][^"]*)">')

    def __init__(self, base_url, folder):
        self.base_url = base_url.rstrip("/") + "/"
        self.folder = Path(folder)
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "Mozilla/5.0 (hub-queimadas)"})

    def remote_files(self):
        """{nome do arquivo: URL} de tudo o que está no diretório (sem subpastas)."""
        response = self.session.get(self.base_url, timeout=60)
        response.raise_for_status()
        files = {}
        for href in self.LISTING_LINK.findall(response.text):
            href = html.unescape(href)
            files[urllib.parse.unquote(href)] = urllib.parse.urljoin(self.base_url, href)
        return files

    def download(self, name, url):
        """Baixa um arquivo para a pasta do acervo, num .part renomeado no fim."""
        self.folder.mkdir(parents=True, exist_ok=True)
        target = self.folder / name
        partial = target.with_name(target.name + ".part")
        with self.session.get(url, stream=True, timeout=120) as response:
            response.raise_for_status()
            with open(partial, "wb") as f:
                for block in response.iter_content(1 << 16):
                    f.write(block)
        os.replace(partial, target)
        return target


class Bibliography:
    """
    Lê a bibliografia oficial do programa ("Produção Científica e de
    Divulgação do Programa Queimadas", em padrão ABNT) e liga cada referência
    ao arquivo dela no acervo, pelo link "Disponível em: .../documentos/<arquivo>".
    """

    # seção da bibliografia -> tipo de referência (os mesmos nomes do BibDigital,
    # mais Document, Presentation e News, que o front também conhece)
    SECTION_TYPES = {
        1: "Journal Article", 2: "Journal Article", 3: "Book Section", 4: "Report",
        5: "Conference Paper", 6: "Conference Abstract", 7: "Report", 8: "Report",
        9: "Document", 10: "Conference Paper", 11: "Thesis", 12: "Presentation",
        13: "News", 14: "Electronic Source", 15: "News", 16: "Document",
    }
    PAGE_HEADER = "Produção Científica e de Divulgação"
    SECTION = re.compile(r"^(\d{1,2})\.\s*(.*)$")
    FILE_LINK = re.compile(r"/documentos/([^\s/]+?)\.?(?=\s|$|https?:)")
    # duas referências grudadas, sem linha em branco: o link de uma seguido do
    # sobrenome em maiúsculas da seguinte ("...Cuba.pdf. RODRIGUES, J.A.; ...")
    GLUED = re.compile(r"(\.(?:pdf|html?|docx?)\.?)\s+(?=[A-ZÀ-Ý][A-ZÀ-Ý'´\- ]{1,40},\s*[A-ZÀ-Ý]\.)")
    # "SOBRENOME, A.B. Título...": o último autor, seguido do título
    LAST_AUTHOR = re.compile(
        r"^\s*((?:Mc)?[A-ZÀ-Ý][A-ZÀ-Ý'’´`\- ]*\.?),\s*((?:[A-ZÀ-Ý](?:[a-zà-ý]|-[A-ZÀ-Ý])?\.\s*-?\s*)+)(?:et al\.\s*)?(\S.*)$"
    )
    # os outros autores: só maiúsculas e pontuação, para tolerar os erros de
    # digitação da bibliografia ("HILL, .F.", "PEREIRA JR.; A.C., SLUTSKER")
    OTHER_AUTHOR = re.compile(r"^\s*(?:Mc)?[\sA-ZÀ-Ý.,'’´`\-]{2,80}$")
    # dois autores separados por vírgula em vez de ";" ("C.H.L., PLETSCH, M.A.J.S.")
    COMMA_SEPARATED = re.compile(r",\s*(?=[A-ZÀ-Ý]{2,}[A-ZÀ-Ý ]*,)")
    # pedaço que continua a referência anterior, separado dela por uma linha em
    # branco ou pela virada de página: começa em minúscula, no link ou no
    # "Disponível em"
    CONTINUATION = re.compile(r"^(?:[a-zà-ý(]|http|Dispon[ií]vel|em:)")
    # plano B: tudo em maiúsculas até um ". " seguido de palavra com minúsculas
    AUTHORS_PREFIX = re.compile(r"^([A-ZÀ-Ý][^a-zà-ý]*?)\.\s+(?=[A-ZÀ-Ý]?[a-zà-ý])")
    TITLE_END = re.compile(r"[.?!]\s+(?=In:|[A-ZÀ-Ý0-9])")
    YEAR = re.compile(r"\b(19[5-9]\d|20[0-4]\d)\b")
    DOI = re.compile(r"(?:doi:?\s*|doi\.org/)(10\.\d{4,9}/\S+?)\.?(?=\s|$)", re.IGNORECASE)
    LOWERCASE_PARTICLES = {"da", "das", "de", "do", "dos", "e", "del", "la", "van", "von", "der"}

    def __init__(self, pdf_path):
        self.pdf_path = Path(pdf_path)

    def entries(self):
        """{nome do arquivo: metadados da referência}."""
        candidates = {}
        for section, label, text in self._references():
            if section == 16:  # "terceiros que usam nossos dados": é outra bibliografia
                continue
            files = self.FILE_LINK.findall(text)
            if not files:
                continue
            reference = self._parse(text)
            reference["reference_type"] = self.SECTION_TYPES.get(section, "Document")
            reference["category"] = label
            for name in files:
                candidates.setdefault(urllib.parse.unquote(name).rstrip(",;"), []).append(reference)
        return {name: self._best_reference(name, refs) for name, refs in candidates.items()}

    @staticmethod
    def find(entries, name):
        """
        Referência de um arquivo. Alguns links da bibliografia foram cortados
        na quebra de linha ("200407_freitas_longo_..._setzer"); nesses casos
        vale o link mais longo que é o começo do nome do arquivo.
        """
        if name in entries:
            return entries[name]
        prefixes = [key for key in entries if len(key) >= 15 and name.startswith(key)]
        return entries[max(prefixes, key=len)] if prefixes else None

    @staticmethod
    def _best_reference(name, references):
        """
        Há links copiados por engano para a referência vizinha; quando o mesmo
        arquivo aparece em mais de uma, fica a do primeiro autor que está no
        nome do arquivo ("2021_Wooster_etal_..." -> WOOSTER, M.J.; ...).
        """
        file_name = _normalize(name)
        for reference in references:
            first = (reference["authors"] or "").split(",")[0]
            if first and _normalize(first).split()[-1] in file_name:
                return reference
        return references[0]

    def _lines(self):
        """Linhas do PDF, sem o cabeçalho repetido em cada página."""
        with pymupdf.open(self.pdf_path) as doc:
            for page in doc:
                lines = [line.strip() for line in page.get_text().split("\n")]
                if any(line.startswith(self.PAGE_HEADER) for line in lines[:3]):
                    end = next((i for i, line in enumerate(lines[:8]) if re.fullmatch(r"\(.*\)", line)), 2)
                    lines = lines[end + 1:]
                # sem as linhas em branco do topo, uma referência que começa
                # numa página e termina na outra continua inteira
                while lines and not lines[0]:
                    lines.pop(0)
                yield from lines

    def _references(self):
        """(número da seção, nome da seção, texto da referência), na ordem do PDF."""
        lines = list(self._lines())
        section, label, current, pending = 0, None, [], []

        def flush():
            if current and section:
                text = " ".join(current)
                if pending and self._continues(pending[-1][2], text):
                    pending[-1] = (section, label, f"{pending[-1][2]} {text}")
                else:
                    yield from pending
                    pending[:] = [(section, label, text)]
            current.clear()

        def flush_all():
            yield from flush()
            for ref_section, ref_label, text in pending:
                for part in self.GLUED.sub(r"\1\n", text).split("\n"):
                    yield ref_section, ref_label, part.strip()
            pending.clear()

        i = 0
        while i < len(lines):
            line = lines[i]
            match = self.SECTION.match(line)
            # as seções vêm em ordem (1, 2, 3...); no índice as linhas têm pontilhado
            if match and int(match.group(1)) == section + 1:
                title = match.group(2) or (lines[i + 1] if i + 1 < len(lines) else "")
                if title[:4].isupper() and "....." not in title:
                    yield from flush_all()
                    section = int(match.group(1))
                    label = self._section_label(title)
                    i += 1 if match.group(2) else 2
                    continue
            if not line:
                yield from flush()
            elif current and re.search(r"https?://\S*[/_\-]$", current[-1]):
                current[-1] += line  # link quebrado no fim da linha
            else:
                current.append(line)
            i += 1
        yield from flush_all()

    def _continues(self, previous, text):
        """
        Indica se `text` é o resto da referência `previous`: começa em
        minúscula ou no link, ou `previous` ainda não tem link e ficou
        incompleta: sem o ponto final ou só com a lista de autores (sem
        nenhuma minúscula).
        """
        if self.CONTINUATION.match(text):
            return True
        if "http" in previous:
            return False
        return not previous.rstrip().endswith(".") or not re.search(r"[a-zà-ý]", previous)

    @staticmethod
    def _section_label(title):
        title = re.sub(r"\s*\(.*?\)|\.\s*$", "", title).strip()
        return title[:1] + title[1:].lower()

    def _parse(self, text):
        """Autores, título, ano e DOI de uma referência ABNT."""
        citation = re.sub(r"\s+", " ", text).strip()
        body = re.split(r"\s*Dispon[ií]vel em", citation, maxsplit=1)[0]
        authors, rest = self._split_authors(body)
        title_end = self.TITLE_END.search(rest)
        title = (rest[: title_end.start() + 1] if title_end else rest).strip().rstrip(".")
        years = self.YEAR.findall(body)
        doi = self.DOI.search(citation)
        return {
            "authors": authors,
            "title": title or None,
            "year": years[-1] if years else None,
            "doi": doi.group(1) if doi else None,
            "citation": citation,
        }

    def _split_authors(self, body):
        """
        "ANDREAE, M.O.; SETZER, A.W. Título..." -> ("Andreae, M.O.; Setzer, A.W.", "Título...").
        Se a referência não começa com autores (ex.: boletins), devolve (None, body).
        """
        pieces = body.split(";")
        for i, piece in enumerate(pieces):
            last = self.LAST_AUTHOR.match(piece)
            if last and not self.OTHER_AUTHOR.match(piece):
                authors = pieces[:i] + [f"{last.group(1)}, {last.group(2).strip()}"]
                rest = ";".join([last.group(3)] + pieces[i + 1:])
                return self._format_authors(authors), rest
            if not self.OTHER_AUTHOR.match(piece):
                if i > 1:  # "...; SANTOS, J.E.; Utilização de imagens..."
                    rest = re.sub(r"^\s*(?:[A-ZÀ-Ý]\.\s*)+", "", ";".join(pieces[i:]))
                    return self._format_authors(pieces[:i]), rest
                break
        prefix = self.AUTHORS_PREFIX.match(body)
        if prefix and "," in prefix.group(1):
            return self._format_authors(prefix.group(1).split(";")), body[prefix.end():]
        return None, body

    def _format_authors(self, authors):
        authors = [part for author in authors for part in self.COMMA_SEPARATED.split(author)]
        return "; ".join(self._author_case(author.strip()) for author in authors if author.strip(" .,"))

    def _author_case(self, author):
        """"SILVA DIAS, P.L." -> "Silva Dias, P.L." (mesmo formato do BibDigital: "Sobrenome, Nome")."""
        surname, _, initials = author.partition(",")
        words = re.split(r"([\s\-'’´])", surname.strip().lower())
        words = [
            w if w in self.LOWERCASE_PARTICLES and i > 0 else w[:1].upper() + w[1:]
            for i, w in enumerate(words)
        ]
        initials = initials.strip(" ,")
        return f"{''.join(words)}, {initials}" if initials else "".join(words)


class PublicationsPipeline:
    """Processa os documentos do acervo e mantém o catálogo (ver a docstring do módulo)."""

    ABSTRACT_HEADING = re.compile(
        r"^[#*\s]*(resumo|abstract|resumen|summary|a b s t r a c t|r e s u m o)\b[*\s]*[:.\-–—]?[*\s]*", re.IGNORECASE
    )
    ABSTRACT_STOP = re.compile(
        r"^[#*\s]*(?:palavras[- ]chave|key[- ]?words|descritores|index terms|introdu[cç][aã]o|introduction"
        r"|introducción|resumo|abstract|resumen|summary|\d+(?:\.\d+)*\.?\s+[A-ZÀ-Ý])",
        re.IGNORECASE,
    )
    REFERENCES_HEADING = re.compile(
        r"(?:\d+(?:\.\d+)*\.?\s*)?(?:refer[êe]ncias(?: bibliogr[áa]ficas)?|references(?: cited)?|bibliografia"
        r"|referencias(?: bibliogr[áa]ficas)?|literature cited|bibliography)\s*:?",
        re.IGNORECASE,
    )
    # palavras do nome do arquivo -> tipo, para documentos fora da bibliografia
    FILENAME_TYPES = [
        (re.compile(r"msc|tese|thesis|disserta|phd|doutorado|mestrado", re.I), "Thesis"),
        (re.compile(r"relat|laudo|report|sumario|boletim", re.I), "Report"),
        (re.compile(r"palestra|apresenta|curso", re.I), "Presentation"),
        (re.compile(r"noticia|premio|jornal|mundogeo|folheto|time_|midia", re.I), "News"),
        (re.compile(r"poster|sbsr|congr|conf|simp|egu|wildfire|selper|cbmet|anais", re.I), "Conference Paper"),
    ]

    def __init__(self, folder, catalog, reader, llm, source, bibliography_file, ignore, researchers):
        self.folder = Path(folder)
        self.texts_folder = self.folder / "texto"
        self.catalog = catalog
        self.reader = reader
        self.llm = llm
        self.source = source
        self.bibliography_file = bibliography_file
        self.ignore = set(ignore)
        self.researchers = researchers
        self.model = None

    def run(self, only=None, limit=None, redo=False, download=True, download_only=False):
        """
        Fase 1: baixa do servidor do INPE todos os arquivos que ainda não estão
        na pasta. Fase 2: processa os documentos pendentes. Devolve um resumo.
        """
        report = {
            "baixados": 0, "falhas_download": 0, "ok": 0, "sem_texto": 0, "duplicados": 0,
            "falhas": 0, "ignorados": 0, "pendentes": 0,
        }
        remote = {}
        if download:
            remote = self.source.remote_files()
            logging.info("%d arquivos no servidor de dados do INPE", len(remote))
            self._download_missing(remote, only, report)
        if download_only:
            return report

        bibliography = self._bibliography(remote)
        self.model = self.llm.model_name()
        entries = dict(self.catalog.load())
        queue = self._queue(remote, only, redo, entries, report)
        if limit is not None and len(queue) > limit:
            report["pendentes"] = len(queue) - limit
            queue = queue[:limit]
        logging.info("\nProcessando %d documento(s) com o modelo %s", len(queue), self.model)

        started = time.time()
        for position, name in enumerate(queue, start=1):
            start = time.time()
            try:
                if not (self.folder / name).exists():
                    self.source.download(name, remote[name])
                sha256 = _sha256(self.folder / name)
                # o acervo tem o mesmo arquivo com nomes diferentes: não gasta o LLM de novo
                twin = next((e["file"] for e in entries.values() if e["file"] != name and e["sha256"] == sha256), None)
                if twin:
                    entry = self._duplicate(name, sha256, twin, remote.get(name))
                else:
                    entry = self.process(name, Bibliography.find(bibliography, name), remote.get(name))
            except KeyboardInterrupt:
                raise
            except Exception as error:
                report["falhas"] += 1
                logging.error("[%d/%d] ERRO  %s: %s", position, len(queue), name, error)
                continue
            entries[name] = entry
            self.catalog.save(entries)
            report[{"ok": "ok", "sem_texto": "sem_texto"}.get(entry["status"], "duplicados")] += 1
            remaining = (time.time() - started) / position * (len(queue) - position)
            logging.info(
                "[%d/%d] %-3s %s: %s (%.0f s; faltam ~%s)",
                position, len(queue), "ok" if entry["status"] == "ok" else "--", name,
                entry["status_detail"], time.time() - start, _duration(remaining),
            )
        return report

    def _download_missing(self, remote, only, report):
        """Baixa todos os arquivos do diretório remoto (imagens inclusive) que faltam na pasta."""
        missing = [
            name for name in sorted(remote)
            if not (self.folder / name).exists() and (not only or name in only or name == self.bibliography_file)
        ]
        if not missing:
            logging.info("Todos os arquivos do servidor já estão em %s", self.folder)
            return
        logging.info("Baixando %d arquivo(s) para %s ...", len(missing), self.folder)
        for position, name in enumerate(missing, start=1):
            try:
                path = self.source.download(name, remote[name])
            except KeyboardInterrupt:
                raise
            except Exception as error:
                report["falhas_download"] += 1
                logging.error("[%d/%d] ERRO ao baixar %s: %s", position, len(missing), name, error)
                continue
            report["baixados"] += 1
            logging.info("[%d/%d] baixado %s (%s)", position, len(missing), name, _size(path.stat().st_size))

    def _queue(self, remote, only, redo, entries, report):
        """Documentos a processar, dos mais recentes para os mais antigos."""
        local = {
            p.name for p in self.folder.glob("*")
            if p.is_file() and not p.name.endswith(".part") and not p.name.startswith(".")
        }
        # mais recentes primeiro: com --limite, os documentos digitais (rápidos)
        # entram antes dos scans antigos; os sem ano no nome ficam por último
        names = sorted(set(remote) | local, key=_newest_first, reverse=True)
        if only:
            for name in sorted(set(only) - set(names)):
                logging.warning("--    %s: não está no servidor nem em %s", name, self.folder)
            names = [name for name in names if name in only]

        queue = []
        for name in names:
            if name in self.ignore or name == self.bibliography_file or Path(name).suffix.lower() not in SUPPORTED_SUFFIXES:
                report["ignorados"] += 1
                continue
            entry = entries.get(name)
            if entry and not redo and (name not in local or entry.get("sha256") == _sha256(self.folder / name)):
                continue  # já processado e o arquivo não mudou
            queue.append(name)
        return queue

    @staticmethod
    def _duplicate(name, sha256, twin, url):
        """Entrada mínima de um arquivo idêntico a outro do catálogo (não aparece no hub)."""
        return {
            "file": name,
            "link": url,
            "source": "acervo_queimadas",
            "sha256": sha256,
            "status": "duplicado",
            "status_detail": f"mesmo arquivo que {twin}",
            "processed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }

    def process(self, name, reference, url):
        """Monta a entrada do catálogo de um documento já baixado."""
        path = self.folder / name
        result = self._read_text(path)
        text = result["text"]
        readable = self._readable(result)
        entry = {
            "file": name,
            "format": path.suffix.lower().lstrip("."),
            "link": url,
            "source": "acervo_queimadas",
            **self._metadata(path, reference, text if readable else None),
            "abstract": None,
            "summary": None,
            "summary_source": None,
            "simplified": None,
            "pages": result["pages"],
            "ocr_pages": len(result["ocr_pages"]),
            "chars": len(text),
            "sha256": _sha256(path),
            "model": None,
            "processed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        if not readable:
            problem = "texto curto demais" if len(text) < MIN_TEXT_CHARS else "texto ilegível"
            entry.update(status="sem_texto", status_detail=f"{problem} ({len(text)} caracteres)")
            return entry

        abstract = self.find_abstract(text)
        if abstract:
            technical = entry["abstract"] = abstract
            entry["summary_source"] = "resumo do autor"
            detail = "resumo do autor"
        else:
            chunks = self.select_chunks(text)
            technical = entry["summary"] = self.llm.summarize(chunks, entry["title"])
            entry["summary_source"] = "texto completo"
            detail = f"resumo gerado de {len(chunks)} trecho(s) do texto"
        entry["simplified"] = self.llm.simplify(technical, entry["title"])
        entry.update(status="ok", status_detail=detail, model=self.model)
        return entry

    def refresh_metadata(self, only=None):
        """
        Recalcula só os metadados (título, autores, ano, tipo...) dos documentos
        já catalogados, sem refazer resumos nem explicações: serve para aplicar
        melhorias na leitura da bibliografia ou na busca de títulos sem gastar
        horas de LLM. Devolve quantos documentos mudaram.
        """
        bibliography = self._bibliography({})
        entries = dict(self.catalog.load())
        changed = 0
        for name, entry in sorted(entries.items()):
            path = self.folder / name
            if entry.get("status") not in ("ok", "sem_texto") or (only and name not in only) or not path.exists():
                continue
            result = self._read_text(path)
            text = result["text"] if self._readable(result) else None
            metadata = self._metadata(path, Bibliography.find(bibliography, name), text)
            diff = {key: value for key, value in metadata.items() if entry.get(key) != value}
            if diff:
                entry.update(diff)
                changed += 1
                logging.info("atualizado %s: %s", name, ", ".join(sorted(diff)))
        if changed:
            self.catalog.save(entries)
        return changed

    @staticmethod
    def _readable(result):
        """O texto extraído dá para resumir? (não é curto demais nem embaralhado)"""
        legibility = result["legibility"]
        return len(result["text"]) >= MIN_TEXT_CHARS and legibility is not None and legibility >= MIN_LEGIBILITY

    def _metadata(self, path, reference, text):
        """
        Metadados do documento: os da bibliografia do programa e, no que
        faltar, os que dá para tirar do próprio documento (text=None quando
        ele não tem texto aproveitável).
        """
        reference = reference or {}
        authors = reference.get("authors")
        metadata = {
            "reference_type": reference.get("reference_type") or self._type_from_filename(path.name),
            "category": reference.get("category"),
            "title": reference.get("title"),
            "title_source": "bibliografia" if reference.get("title") else None,
            "authors": authors,
            "year": _year_from_filename(path.name) or reference.get("year"),
            "doi": reference.get("doi"),
            "citation": reference.get("citation"),
            "matched_authors": self._matched_authors(path.name, authors),
        }
        if not metadata["title"]:
            if text:
                metadata["title"], metadata["title_source"] = self._find_title(path, text)
            else:
                metadata["title"], metadata["title_source"] = _title_from_filename(path.name), "arquivo"
        if not metadata["year"]:  # "Relatório do trabalho de campo: ... Roraima – 2013"
            years = Bibliography.YEAR.findall(metadata["title"])
            metadata["year"] = years[-1] if years else None
        if not authors and text:
            found = self._researchers_in_text(text)
            metadata["matched_authors"] += [r for r in found if r not in metadata["matched_authors"]]
        return metadata

    # ---------------------------------------------------------------- texto

    def _read_text(self, path):
        """
        Texto do documento, com cache em data/publicacoes/texto/<arquivo>.txt
        (o nome inteiro, porque há "altera.html" e "altera.pdf" no acervo).
        """
        cache = self.texts_folder / f"{path.name}.txt"
        if cache.exists() and cache.stat().st_mtime >= path.stat().st_mtime:
            text = cache.read_text(encoding="utf-8")
            return {"text": text, "pages": None, "ocr_pages": [], "legibility": _legibility(text)}
        result = self.reader.read_document(path)
        self.texts_folder.mkdir(parents=True, exist_ok=True)
        cache.write_text(result["text"], encoding="utf-8")
        return result

    @classmethod
    def find_abstract(cls, text):
        """
        Resumo escrito pelos autores, se o documento tiver um ("RESUMO: ...",
        "Abstract. ..." ou um título "Abstract" seguido do texto). Prefere o
        resumo em português, quando há mais de um.
        """
        paragraphs = [p.strip() for p in text[:30_000].split("\n\n") if p.strip()]
        found = cls._table_abstracts(paragraphs)
        for i, paragraph in enumerate(paragraphs):
            heading = cls.ABSTRACT_HEADING.match(paragraph)
            if not heading:
                continue
            parts = [paragraph[heading.end():].strip()]
            for following in paragraphs[i + 1: i + 6]:
                if sum(map(len, parts)) >= 1500 or cls.ABSTRACT_STOP.match(following):
                    break
                parts.append(following)
            abstract = " ".join(p for p in parts if p)
            if 300 <= len(abstract) <= 5000:
                found.append((heading.group(1).lower().replace(" ", ""), abstract))
        portuguese = [abstract for lang, abstract in found if lang == "resumo"]
        return (portuguese or [abstract for _, abstract in found] or [None])[0]

    @staticmethod
    def _table_abstracts(paragraphs):
        """
        Layout da Elsevier: o resumo fica numa tabela, com "A B S T R A C T"
        no cabeçalho de uma coluna e o texto na linha de baixo.
        """
        found = []
        for paragraph in paragraphs:
            rows = [
                [cell.strip() for cell in line.strip().strip("|").split("|")]
                for line in paragraph.split("\n") if line.startswith("|")
            ]
            for i, row in enumerate(rows):
                for col, cell in enumerate(row):
                    heading = re.sub(r"[\s*]", "", cell).lower()
                    if heading not in ("abstract", "resumo"):
                        continue
                    below = [r[col] for r in rows[i + 1:] if col < len(r) and len(r[col]) >= 300]
                    if below:
                        found.append((heading, below[0]))
        return found

    @classmethod
    def select_chunks(cls, text):
        """
        Trechos para o resumo: o começo do texto e, se ele for longo, também o
        fim (onde ficam as conclusões), depois de cortar as referências.
        """
        paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
        cut = None
        for i, paragraph in enumerate(paragraphs):
            if i > len(paragraphs) * 0.4 and cls.REFERENCES_HEADING.fullmatch(paragraph.strip("#* ")):
                cut = i  # a última ocorrência, já na segunda metade do texto
        body = "\n\n".join(paragraphs[:cut])

        chunks = _split_chunks(body, CHUNK_CHARS)
        if len(chunks) <= HEAD_CHUNKS + 1:
            return chunks
        tail = _split_chunks(body[-CHUNK_CHARS:], CHUNK_CHARS)[-1]
        return chunks[:HEAD_CHUNKS] + [tail]

    # ------------------------------------------------------------ metadados

    def _bibliography(self, remote):
        """Referências da bibliografia oficial, baixando-a se ainda não estiver na pasta."""
        path = self.folder / self.bibliography_file
        if not path.exists() and self.bibliography_file in remote:
            self.source.download(self.bibliography_file, remote[self.bibliography_file])
        if not path.exists():
            logging.warning("Bibliografia %s não encontrada: os metadados virão só dos arquivos", path)
            return {}
        entries = Bibliography(path).entries()
        logging.info("%d documentos com referência na bibliografia do programa", len(entries))
        return entries

    def _find_title(self, path, text):
        """
        Título de um documento fora da bibliografia: o dos metadados do PDF, o
        que o LLM achar no começo do texto ou a primeira linha com cara de
        título, desde que ele apareça de fato no documento; senão, o nome do
        arquivo.
        """
        start = _normalize(text[:4000])
        candidates = []
        if path.suffix.lower() == ".pdf":
            with pymupdf.open(path) as doc:
                candidates.append(((doc.metadata or {}).get("title") or "").strip())
        candidates.append(lambda: self.llm.extract_title(text[:2500]))
        candidates.append(self._first_line_title(text))
        for candidate in candidates:
            title = candidate() if callable(candidate) else candidate
            words = re.findall(r"\w{3,}", _normalize(title))
            if 2 <= len(words) and len(title) <= 250 and sum(w in start for w in words) >= 0.8 * len(words):
                return re.sub(r"\s+", " ", title), "documento"
        return _title_from_filename(path.name), "arquivo"

    TITLE_NOISE = re.compile(
        r"@|https?:|www\.|issn|isbn|doi|contents|anais|proceedings|journal|revista|copyright|vol\.|volume"
        r"|universidade|university|instituto nacional|minist[ée]rio|resumo|abstract|^\|",
        re.IGNORECASE,
    )

    @classmethod
    def _first_line_title(cls, text):
        """
        Um dos primeiros parágrafos, se ele tiver cara de título: de 3 a 25
        palavras, sem ponto final, sem números demais e sem cara de cabeçalho
        de revista ou de evento ("O Banco de Dados de Queimadas do INPE").
        """
        for paragraph in [p.strip() for p in text[:3000].split("\n\n") if p.strip()][:3]:
            words = paragraph.split()
            digits = sum(c.isdigit() for c in paragraph)
            if (
                3 <= len(words) <= 25 and len(paragraph) <= 200 and not paragraph.endswith(".")
                and digits <= 0.1 * len(paragraph) and not cls.TITLE_NOISE.search(paragraph)
            ):
                return re.sub(r"\s+", " ", paragraph.strip("#* "))
        return ""

    def _type_from_filename(self, name):
        return next((kind for pattern, kind in self.FILENAME_TYPES if pattern.search(name)), "Document")

    def _matched_authors(self, name, authors):
        """
        Pesquisadores do config que assinam o documento: pela lista de autores
        da bibliografia (mesmo critério do scraping) ou, sem ela, pelo
        sobrenome no nome do arquivo ("2019_Morelli_etal_...").
        """
        if authors:
            return [r for r in self.researchers if DataScraping._author_matches(authors, r)]
        tokens = {_normalize(t) for t in re.split(r"[_&\-.\s]+", name)}
        return [r for r in self.researchers if _normalize(r.split()[-1]) in tokens]


    def _researchers_in_text(self, text):
        """Pesquisadores do config citados pelo nome no começo do documento ("Fabiano Morelli")."""
        start = _normalize(text[:3000])
        found = []
        for researcher in self.researchers:
            tokens = _normalize(researcher).split()
            if re.search(rf"\b{re.escape(tokens[0])}\b[\w\s.]{{0,40}}?\b{re.escape(tokens[-1])}(?![a-z])", start):
                found.append(researcher)
        return found


def _split_chunks(text, size):
    """Divide o texto em pedaços de até `size` caracteres, sem cortar parágrafos (se der)."""
    chunks, current = [], ""
    for paragraph in text.split("\n\n"):
        while len(paragraph) > size:  # parágrafo gigante (tabela, OCR sem quebras)
            if current:
                chunks.append(current)
                current = ""
            chunks.append(paragraph[:size])
            paragraph = paragraph[size:]
        if current and len(current) + len(paragraph) + 2 > size:
            chunks.append(current)
            current = ""
        current = f"{current}\n\n{paragraph}" if current else paragraph
    if current.strip():
        chunks.append(current)
    return chunks


def _size(size):
    """1536 -> "1.5 KB"."""
    for unit in ("B", "KB", "MB"):
        if size < 1024 or unit == "MB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024


def _duration(seconds):
    """4000 -> "1 h 07 min"."""
    minutes = round(seconds / 60)
    return f"{minutes // 60} h {minutes % 60:02d} min" if minutes >= 60 else f"{minutes} min"


def _year_from_filename(name):
    match = re.match(r"(19[5-9]\d|20[0-4]\d)", name)
    return match.group(1) if match else None


def _title_from_filename(name):
    """"2019_Setzer_etal_BancoDadosQueimadas_VIICIIF.pdf" -> "Setzer et al. Banco Dados Queimadas VIICIIF"."""
    stem = re.sub(r"^\d{4,8}[_\-]?", "", Path(name).stem)
    stem = re.sub(r"(?<=[a-zà-ý])(?=[A-ZÀ-Ý])", " ", stem)  # CamelCase
    words = ["et al." if word.lower() == "etal" else word for word in re.split(r"[_\s]+", stem) if word]
    return " ".join(words) or name


def _newest_first(name):
    return (_year_from_filename(name) or "0000", name)


def _normalize(text):
    text = unicodedata.normalize("NFD", text or "")
    return "".join(c for c in text if not unicodedata.combining(c)).lower()


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


@contextlib.contextmanager
def _exclusive(folder):
    """
    Uma atualização do acervo por vez: duas ao mesmo tempo gravariam o
    catálogo uma por cima da outra.
    """
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / ".atualizacao.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("outra atualização do acervo já está rodando; espere ela terminar") from None
        yield


def build_pipeline():
    """Monta o pipeline a partir do config.yaml (caminhos relativos a source/)."""
    params = load_params()
    folder = SOURCE_DIR / params["publications_dir"]
    llm = LLMService(
        os.getenv("LLM_SERVICE_URL") or params["llm_service_url"],
        params["system_prompt"],
        summary_prompt=params["summary_prompt"],
        combine_prompt=params["summary_combine_prompt"],
        title_prompt=params["title_prompt"],
    )
    return PublicationsPipeline(
        folder=folder,
        catalog=PublicationsCatalog(SOURCE_DIR / params["publications_catalog"]),
        reader=FileReader(),
        llm=llm,
        source=PublicationsSource(params["publications_url"], folder),
        bibliography_file=params["publications_bibliography"],
        ignore=params.get("publications_ignore") or [],
        researchers=params.get("queimadas_authors") or [],
    )


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Baixa os documentos do acervo do Programa Queimadas, resume e simplifica com o LLM e atualiza o catálogo do hub.",
    )
    parser.add_argument("arquivos", nargs="*", help="processa só estes documentos (nomes dos arquivos)")
    parser.add_argument("--limite", type=int, help="processa no máximo N documentos nesta rodada")
    parser.add_argument("--refazer", action="store_true", help="reprocessa mesmo os documentos que já estão no catálogo")
    parser.add_argument(
        "--sem-download", action="store_true",
        help="não consulta o servidor do INPE: processa só os arquivos que já estão na pasta",
    )
    parser.add_argument("--so-baixar", action="store_true", help="só baixa os arquivos que faltam, sem processar")
    parser.add_argument(
        "--so-metadados", action="store_true",
        help="só recalcula título, autores, ano e tipo dos documentos já catalogados (sem refazer os resumos)",
    )
    args = parser.parse_args(argv)
    if args.so_baixar and args.sem_download:
        parser.error("--so-baixar e --sem-download não combinam")
    if args.so_metadados and (args.so_baixar or args.refazer or args.limite):
        parser.error("--so-metadados não combina com --so-baixar, --refazer nem --limite")

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    start = time.time()
    pipeline = build_pipeline()
    try:
        with _exclusive(pipeline.folder):
            if args.so_metadados:
                changed = pipeline.refresh_metadata(args.arquivos or None)
                logging.info("\nFim (%s): metadados de %d documento(s) atualizados.", _duration(time.time() - start), changed)
                return 0
            report = pipeline.run(
                args.arquivos or None, args.limite, args.refazer, not args.sem_download, args.so_baixar
            )
    except KeyboardInterrupt:
        logging.info("\nInterrompido. O que já foi processado está salvo no catálogo.")
        return 130
    except requests.RequestException as error:
        logging.error("Falha de conexão (o LLM está no ar? docker compose up llm): %s", error)
        return 1
    except RuntimeError as error:
        logging.error("Não foi possível começar: %s.", error)
        return 1

    logging.info("\nFim (%s).", _duration(time.time() - start))
    if report["baixados"] or report["falhas_download"]:
        logging.info("Download: %d arquivo(s) baixado(s), %d falha(s).", report["baixados"], report["falhas_download"])
    if not args.so_baixar:
        logging.info(
            "Processamento: %d com explicação, %d sem texto aproveitável, %d duplicados, %d falhas, "
            "%d pendentes%s, %d ignorados (imagens e afins).",
            report["ok"], report["sem_texto"], report["duplicados"], report["falhas"], report["pendentes"],
            " (--limite)" if report["pendentes"] else "", report["ignorados"],
        )
    return 1 if report["falhas"] or report["falhas_download"] else 0


if __name__ == "__main__":
    sys.exit(main())
