"""
Converte PDFs (artigos, relatórios, laudos) em texto puro, para servir de
entrada ao pipeline de simplificação com LLM. Também lê os outros formatos que
aparecem no acervo do programa: páginas HTML (.htm, .html, .mht) e documentos
do Word (.docx e, se o antiword estiver instalado, .doc).

Uso, a partir de source/:
    python -m services.file_reader                  # todos os documentos de source/data/
    python -m services.file_reader data/artigo.pdf  # documentos ou pastas específicos
    python -m services.file_reader --help

Cada documento vira um .txt de mesmo nome, na mesma pasta (ou em --saida).
"""

import argparse
import contextlib
import email
import email.policy
import logging
import multiprocessing
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
import urllib.request
import zipfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from xml.etree import ElementTree

import pymupdf
import pymupdf4llm
from bs4 import BeautifulSoup
from pymupdf4llm.ocr import OCRMode

DATA_DIR = Path(__file__).resolve().parent.parent / "data"

# texto preenchido ou contornado; sem nenhum dos dois é texto invisível (render
# mode 3), que é como fica a camada de OCR de um PDF escaneado
VISIBLE_TEXT = pymupdf.mupdf.FZ_STEXT_FILLED | pymupdf.mupdf.FZ_STEXT_STROKED

# Palavras funcionais (preposições, artigos, conjunções) são 20-35% das palavras
# de um texto em português, inglês ou espanhol; no OCR de uma página girada ou
# em texto embaralhado ficam abaixo de 12%. Serve para medir se o texto saiu
# legível sem precisar de dicionário.
FUNCTION_WORDS = frozenset(
    "de do da dos das em no na nos nas um uma que para por com não se os as ao aos ou mais foi são "
    "the of and in to is for on with by that from at was were are be this an which "
    "el la los las en con del"
    .split()
)
MIN_LEGIBILITY = 0.12

SUPPORTED_SUFFIXES = (".pdf", ".htm", ".html", ".mht", ".mhtml", ".docx", ".doc")
WORD_NAMESPACE = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


class FileReader:
    """
    Extrai o texto de PDFs, digitais ou escaneados, e o devolve limpo e em
    ordem de leitura.

    - Texto digital: o pymupdf4llm usa um modelo de layout para acertar a ordem
      de leitura (colunas), descartar cabeçalhos/rodapés e montar tabelas.
    - Páginas escaneadas (PDFs antigos): passam por OCR com o Tesseract que já
      vem embutido no PyMuPDF, então não é preciso instalar nada no sistema; os
      modelos de idioma são baixados na primeira vez (cerca de 6 MB).
    - Texto de figuras (mapas, gráficos, fotos) é descartado: para resumir o
      artigo ele só atrapalha, e o OCR dele sai quase sempre ilegível.
    """

    # tessdata_fast: num teste com um scan de 1986 e páginas degradadas de
    # propósito, errou tanto quanto o tessdata_best (5-9% das palavras),
    # acertou mais acentos em português e foi 5x mais rápido (~9 s por página)
    TESSDATA_URL = "https://github.com/tesseract-ocr/tessdata_fast/raw/main/{}.traineddata"
    TESSDATA_CACHE = Path(os.getenv("XDG_CACHE_HOME") or Path.home() / ".cache") / "hub_queimadas" / "tessdata"

    # página com pelo menos isso de texto digital legível não passa por OCR:
    # as imagens dela são figuras, e o texto delas não entra no .txt
    MIN_NATIVE_CHARS = 200
    # fração da página coberta por imagens a partir da qual ela é tratada como
    # scan; se a página tem algum texto digital, a imagem precisa cobrir quase
    # tudo (scan com carimbo do repositório), senão é uma capa com foto
    MIN_SCAN_IMAGE_AREA = 0.3
    MIN_SCAN_IMAGE_AREA_WITH_TEXT = 0.9
    # fração de caracteres ilegíveis (U+FFFD, fonte sem mapa de Unicode) que
    # faz o texto digital da página ser descartado e refeito por OCR
    MAX_BAD_CHARS = 0.1

    def __init__(self, ocr_languages="por+eng", ocr_dpi=300, tessdata_dir=None, workers=None, force_ocr=False):
        self.ocr_languages = ocr_languages
        self.ocr_dpi = ocr_dpi
        self.tessdata_dir = tessdata_dir or os.getenv("TESSDATA_PREFIX")
        self.workers = workers or min(8, os.cpu_count() or 1)
        self.force_ocr = force_ocr
        _quiet_mupdf()

    def convert(self, pdf_path, output_dir=None, overwrite=False):
        """
        Gera o .txt de um documento (PDF ou outro formato de SUPPORTED_SUFFIXES).
        Se o .txt já existe e é mais novo que o documento, não refaz (o OCR é
        lento), a menos que overwrite=True.
        """
        pdf_path = Path(pdf_path)
        txt_path = Path(output_dir or pdf_path.parent) / f"{pdf_path.stem}.txt"
        if not overwrite and txt_path.exists() and txt_path.stat().st_mtime >= pdf_path.stat().st_mtime:
            return {"pdf": pdf_path, "txt": txt_path, "skipped": True}

        result = self.read_document(pdf_path)
        txt_path.parent.mkdir(parents=True, exist_ok=True)
        txt_path.write_text(result["text"], encoding="utf-8")
        return {"pdf": pdf_path, "txt": txt_path, "skipped": False, **result}

    def read_document(self, path):
        """
        Lê um documento de qualquer formato de SUPPORTED_SUFFIXES e retorna o
        mesmo dicionário de read_pdf. Fora do PDF não há páginas nem OCR.
        """
        path = Path(path)
        suffix = path.suffix.lower()
        if suffix == ".pdf":
            return self.read_pdf(path)
        if suffix in (".htm", ".html"):
            text = self._html_text(path.read_bytes())
        elif suffix in (".mht", ".mhtml"):
            text = self._mht_text(path.read_bytes())
        elif suffix == ".docx":
            text = self._docx_text(path)
        elif suffix == ".doc":
            text = self._doc_text(path)
        else:
            raise ValueError(f"formato {suffix or 'sem extensão'} não suportado")
        text = self.clean_text(text)
        return {"text": text, "pages": None, "ocr_pages": [], "legibility": _legibility(text)}

    def read_pdf(self, pdf_path):
        """
        Retorna {"text", "pages", "ocr_pages", "legibility"}. ocr_pages lista as
        páginas (a partir de 1) que passaram por OCR; legibility é a fração de
        palavras funcionais do texto (None se ele for curto demais para medir).
        """
        pdf_path = Path(pdf_path)
        with pymupdf.open(pdf_path) as doc:
            if doc.needs_pass:
                raise ValueError("PDF protegido por senha")
            ocr_pages = [page.number for page in doc if self._needs_ocr(page)]
            if ocr_pages:
                self._apply_ocr(doc, pdf_path, ocr_pages)
            text = pymupdf4llm.to_text(
                doc,
                header=False,
                footer=False,
                force_text=False,  # não inclui o texto de dentro de figuras
                ignore_code=True,  # texto em Courier (comum em PDFs antigos) não é código
                use_ocr=OCRMode.NEVER,  # o OCR já foi feito acima, em paralelo
                table_format="github",
                table_max_width=10_000,  # não quebra as células em várias linhas
            )
            pages = doc.page_count
        for warning in pymupdf.TOOLS.mupdf_warnings().splitlines():
            logging.debug("MuPDF (%s): %s", pdf_path.name, warning)

        text = self.clean_text(text)
        return {
            "text": text,
            "pages": pages,
            "ocr_pages": [n + 1 for n in ocr_pages],
            "legibility": _legibility(text),
        }

    # ------------------------------------------------------------------ OCR

    def _needs_ocr(self, page):
        """
        Decide se a página precisa de OCR: quando ela é basicamente uma imagem
        (scan) ou quando o texto digital dela é ilegível. Páginas que já têm
        uma camada de OCR antiga ficam como estão, a menos que force_ocr=True.
        """
        if self.force_ocr:
            return True
        good, bad, invisible = _text_spans(page)
        good_chars = sum(len(s["text"].strip()) for s in good)
        bad_chars = sum(len(s["text"].strip()) for s in bad)
        if bad_chars > self.MAX_BAD_CHARS * (good_chars + bad_chars):
            return True
        if good_chars >= self.MIN_NATIVE_CHARS or invisible:
            return False
        page_area = abs(page.rect) or 1
        image_area = sum(abs(pymupdf.Rect(img["bbox"]) & page.rect) for img in page.get_image_info())
        min_area = self.MIN_SCAN_IMAGE_AREA_WITH_TEXT if good_chars else self.MIN_SCAN_IMAGE_AREA
        return image_area / page_area >= min_area

    def _apply_ocr(self, doc, pdf_path, page_numbers):
        """
        Faz o OCR das páginas em paralelo (o Tesseract usa um núcleo só) e
        troca cada uma pela sua versão "pesquisável": a imagem da página com o
        texto reconhecido por cima, invisível. Apagar só o texto digital da
        página original não funciona sempre (algumas fontes antigas resistem),
        e o modelo de layout descarta o texto invisível do OCR se sobrar texto
        visível na página.
        """
        tessdata = self._ensure_tessdata()
        args = [(str(pdf_path), n, self.ocr_dpi, self.ocr_languages, tessdata) for n in page_numbers]
        workers = min(self.workers, len(page_numbers))
        if workers > 1:
            # "spawn": o MuPDF não lida bem com processos criados por fork
            with ProcessPoolExecutor(workers, mp_context=multiprocessing.get_context("spawn")) as pool:
                results = list(pool.map(_ocr_page, *zip(*args)))
        else:
            results = [_ocr_page(*a) for a in args]

        for page_number, ocr_pdf in zip(page_numbers, results):
            with pymupdf.open("pdf", ocr_pdf) as ocr_doc:
                doc.insert_pdf(ocr_doc, start_at=page_number)
            doc.delete_page(page_number + 1)

    def _ensure_tessdata(self):
        """
        Pasta com os modelos de idioma do Tesseract. Usa tessdata_dir (ou a
        variável TESSDATA_PREFIX) quando informada; senão, baixa os modelos que
        faltarem para ~/.cache/hub_queimadas/tessdata.
        """
        folder = Path(self.tessdata_dir or self.TESSDATA_CACHE)
        for lang in self.ocr_languages.split("+"):
            model = folder / f"{lang}.traineddata"
            if model.exists():
                continue
            if self.tessdata_dir:
                raise FileNotFoundError(f"modelo de OCR {model} não encontrado")
            logging.info("Baixando o modelo de OCR '%s' para %s ...", lang, folder)
            folder.mkdir(parents=True, exist_ok=True)
            partial = model.with_suffix(".part")
            urllib.request.urlretrieve(self.TESSDATA_URL.format(lang), partial)
            partial.rename(model)
        return str(folder)

    # ------------------------------------------------- outros formatos

    @staticmethod
    def _html_text(data):
        """Texto de uma página HTML; o BeautifulSoup descobre o encoding (meta ou detecção)."""
        soup = BeautifulSoup(data, "html.parser")
        # o servidor de dados do INPE (dataserver-coids) injeta o próprio
        # cabeçalho e uma caixa de busca no começo das páginas que serve
        for tag in soup(["script", "style", "head", "noscript", "input"]) + soup.select("header.top-header"):
            tag.decompose()
        for tag in soup.find_all(["p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6", "table"]):
            tag.append("\n\n" if tag.name != "br" else "\n")
        return soup.get_text()

    @classmethod
    def _mht_text(cls, data):
        """Página salva pelo navegador num arquivo só (.mht): um e-mail MIME com o HTML dentro."""
        message = email.message_from_bytes(data, policy=email.policy.default)
        part = message.get_body(preferencelist=("html", "plain"))
        if part is None:
            raise ValueError("arquivo .mht sem conteúdo HTML ou texto")
        content = part.get_content()
        return cls._html_text(content) if part.get_content_subtype() == "html" else content

    @staticmethod
    def _docx_text(path):
        """Parágrafos de um .docx (um zip com XML), sem depender do python-docx."""
        with zipfile.ZipFile(path) as docx:
            root = ElementTree.fromstring(docx.read("word/document.xml"))
        paragraphs = []
        for paragraph in root.iter(f"{WORD_NAMESPACE}p"):
            parts = []
            for node in paragraph.iter():
                if node.tag == f"{WORD_NAMESPACE}t":
                    parts.append(node.text or "")
                elif node.tag == f"{WORD_NAMESPACE}tab":
                    parts.append(" ")
            paragraphs.append("".join(parts))
        return "\n\n".join(paragraphs)

    @staticmethod
    def _doc_text(path):
        """
        .doc (Word 97-2003) é um formato binário sem leitor em Python puro;
        usamos o antiword, se estiver instalado (apt install antiword).
        """
        if not shutil.which("antiword"):
            raise ValueError("arquivos .doc precisam do antiword (sudo apt install antiword)")
        result = subprocess.run(
            ["antiword", "-m", "UTF-8.txt", "-w", "0", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
        )
        if result.returncode != 0:
            raise ValueError(f"o antiword não conseguiu ler o arquivo: {result.stderr.strip()}")
        return result.stdout

    # ----------------------------------------------------------- limpeza

    LIGATURES = str.maketrans({"ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl", "ﬅ": "st", "ﬆ": "st"})
    # espaços especiais viram espaço comum; hífen condicional e caracteres de
    # largura zero somem
    SPACES = re.compile(r"[  -   　\t]")
    INVISIBLE = re.compile(r"[­​-‍⁠﻿�]")
    # bytes 0x80-0x9f soltos: texto em Windows-1252 lido como Latin-1 (ex.: o
    # travessão 0x96, como acontece no BibDigital)
    C1_CONTROLS = re.compile(r"[\x80-\x9f]")
    CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
    # PDFs antigos gerados em LaTeX extraem "S˜ao", "cient´ıfico" e "¸c" com o
    # acento separado da letra (só vogais e "n": "´" também é usado como apóstrofo)
    SPACING_ACCENTS = re.compile(r"([˜´ˆ¨`])([aeiouAEIOUınN])")
    COMBINING = {"˜": "̃", "´": "́", "ˆ": "̂", "¨": "̈", "`": "̀"}
    CEDILLA = re.compile(r"([cC])¸|¸([cC])")
    DOT_LEADERS = re.compile(r"(?: ?\.){4,}")  # pontilhado de sumário
    LIST_ITEM = re.compile(r"^(?:[a-z]|[ivx]+|\d+(?:\.\d+)*)[.)]\s|^[-•–*]\s")
    SENTENCE_END = (".", "!", "?", ":", ";", "…", '."', ".”", ".)")

    @classmethod
    def clean_text(cls, text):
        """
        Normaliza caracteres problemáticos de PDFs, remove espaços e
        pontilhados sobrando e reúne parágrafos partidos por quebras de página
        ou de coluna.
        """
        text = cls.C1_CONTROLS.sub(lambda m: m.group().encode("latin-1").decode("cp1252", "ignore"), text)
        text = cls.CONTROLS.sub("", text)
        text = cls.INVISIBLE.sub("", cls.SPACES.sub(" ", text.translate(cls.LIGATURES)))
        text = cls.SPACING_ACCENTS.sub(lambda m: m.group(2).replace("ı", "i") + cls.COMBINING[m.group(1)], text)
        text = cls.CEDILLA.sub(lambda m: (m.group(1) or m.group(2)) + "̧", text)
        text = unicodedata.normalize("NFC", text)

        lines = []
        for line in text.split("\n"):
            line = re.sub(r"^> ?", "", line)  # notas de rodapé vêm marcadas como citação
            line = cls.DOT_LEADERS.sub(" ", line)
            if line.startswith("|"):
                line = re.sub(r"-{4,}", "---", line)  # separador de tabela
            lines.append(re.sub(r" {2,}", " ", line).strip())

        paragraphs = [p for p in re.split(r"\n{2,}", "\n".join(lines)) if p.strip()]
        merged = []
        for paragraph in paragraphs:
            if merged and cls._continues(merged[-1], paragraph):
                previous = merged[-1]
                if previous.endswith("-") and previous[-2:-1].isalpha():
                    merged[-1] = previous[:-1] + paragraph  # palavra hifenizada na quebra
                else:
                    merged[-1] = f"{previous} {paragraph}"
            else:
                merged.append(paragraph)
        return "\n\n".join(merged) + "\n"

    @classmethod
    def _continues(cls, previous, paragraph):
        """
        Indica se `paragraph` é a continuação de `previous` (frase cortada pela
        virada de página/coluna ou por uma figura no meio): o anterior não
        termina em pontuação final e o seguinte começa em minúscula, ou em
        número logo depois de uma palavra em minúscula ("nos dias | 22, 23 e 24").
        """
        if previous.startswith("|") or paragraph.startswith("|"):
            return False
        if previous.endswith(cls.SENTENCE_END) or cls.LIST_ITEM.match(paragraph):
            return False
        first, last = paragraph[0], previous[-1]
        if first.islower():
            return True
        return first.isdigit() and last.islower() and len(previous) >= 80


def _legibility(text):
    """Fração de palavras funcionais no texto (ver FUNCTION_WORDS); None se houver menos de 30 palavras."""
    words = re.findall(r"[^\W\d_]+", text.lower())
    if len(words) < 30:
        return None
    return sum(w in FUNCTION_WORDS for w in words) / len(words)


def _quiet_mupdf():
    """Manda as mensagens do MuPDF/pymupdf4llm para o logging em vez do terminal."""
    pymupdf.set_messages(pylogging=True, pylogging_level=logging.DEBUG)
    pymupdf.TOOLS.mupdf_display_errors(False)
    pymupdf.TOOLS.mupdf_display_warnings(False)


@contextlib.contextmanager
def _silent_stderr():
    """Descarta o que for escrito no stderr do processo (o Tesseract escreve direto nele)."""
    sys.stderr.flush()
    saved = os.dup(2)
    with open(os.devnull, "w") as devnull:
        os.dup2(devnull.fileno(), 2)
    try:
        yield
    finally:
        os.dup2(saved, 2)
        os.close(saved)


def _text_spans(page):
    """
    Separa os trechos de texto da página em legíveis, ilegíveis (com U+FFFD,
    de fontes sem mapa de Unicode) e invisíveis (camada de OCR já existente).
    """
    good, bad, invisible = [], [], []
    for block in page.get_text("dict", flags=pymupdf.TEXT_ACCURATE_BBOXES)["blocks"]:
        for line in block.get("lines", []):
            for span in line["spans"]:
                if not span["text"].strip():
                    continue
                if not span["char_flags"] & VISIBLE_TEXT or span["alpha"] == 0:
                    invisible.append(span)
                elif "�" in span["text"]:
                    bad.append(span)
                else:
                    good.append(span)
    return good, bad, invisible


def _ocr_page(pdf_path, page_number, dpi, languages, tessdata):
    """
    Faz o OCR de uma página e devolve um PDF de uma página com a imagem dela,
    já em pé, e o texto reconhecido por cima. Fica fora da classe porque roda
    em outro processo.
    """
    _quiet_mupdf()
    best = None
    with pymupdf.open(pdf_path) as doc:
        page = doc[page_number]
        # Scans deitados ou de cabeça para baixo (comuns em tabelas e mapas de
        # relatórios antigos) dão um OCR ilegível; nesse caso, tenta as outras
        # orientações e fica com a mais legível.
        for angle in (0, 90, 270, 180):
            pixmap = page.get_pixmap(matrix=pymupdf.Matrix(dpi / 72, dpi / 72).prerotate(angle))
            pixmap.set_dpi(dpi, dpi)  # senão a página do OCR sai com tamanho (e fontes) errados
            with _silent_stderr():
                ocr_pdf = pixmap.pdfocr_tobytes(language=languages, tessdata=tessdata)
            with pymupdf.open("pdf", ocr_pdf) as ocr_doc:
                legibility = _legibility(ocr_doc[0].get_text())
            if best is None or (legibility or 0) > (best[0] or 0):
                best = (legibility, ocr_pdf)
            # pouco texto (foto, página quase em branco) ou texto legível: para
            if legibility is None or legibility >= MIN_LEGIBILITY:
                break
    return best[1]


def _find_documents(paths):
    for path in map(Path, paths):
        if path.is_dir():
            yield from sorted(p for p in path.iterdir() if p.suffix.lower() in SUPPORTED_SUFFIXES)
        elif path.suffix.lower() in SUPPORTED_SUFFIXES and path.exists():
            yield path
        else:
            logging.warning("Ignorado (formato não suportado ou não existe): %s", path)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Converte PDFs (com OCR nas páginas escaneadas) e páginas HTML/Word em .txt para o pipeline de simplificação com LLM.",
    )
    parser.add_argument("caminhos", nargs="*", default=[DATA_DIR], help=f"documentos ou pastas com documentos (padrão: {DATA_DIR})")
    parser.add_argument("--saida", help="pasta dos .txt (padrão: a mesma de cada PDF)")
    parser.add_argument("--sobrescrever", action="store_true", help="refaz mesmo os .txt que já estão atualizados")
    parser.add_argument(
        "--forcar-ocr", action="store_true",
        help="faz OCR de todas as páginas e descarta o texto digital (para PDFs cujo texto sai embaralhado)",
    )
    parser.add_argument("--idiomas", default="por+eng", help="idiomas do OCR, no formato do Tesseract (padrão: por+eng)")
    parser.add_argument("--dpi", type=int, default=300, help="resolução usada no OCR (padrão: 300)")
    parser.add_argument("--processos", type=int, help="páginas processadas em paralelo no OCR (padrão: até 8)")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    reader = FileReader(args.idiomas, args.dpi, workers=args.processos, force_ocr=args.forcar_ocr)

    failures = 0
    for pdf_path in _find_documents(args.caminhos):
        start = time.time()
        try:
            result = reader.convert(pdf_path, args.saida, overwrite=args.sobrescrever or args.forcar_ocr)
        except Exception as error:
            failures += 1
            logging.error("ERRO  %s: %s", pdf_path.name, error)
            continue
        if result["skipped"]:
            logging.info("--    %s: .txt já atualizado (use --sobrescrever para refazer)", pdf_path.name)
            continue
        ocr = f", OCR nas págs. {', '.join(map(str, result['ocr_pages']))}" if result["ocr_pages"] else ""
        pages = f"{result['pages']} págs.{ocr}, " if result["pages"] else ""
        logging.info(
            "ok    %s -> %s (%s%d caracteres, %.1f s)",
            pdf_path.name, result["txt"].name, pages, len(result["text"]), time.time() - start,
        )
        if result["legibility"] is not None and result["legibility"] < MIN_LEGIBILITY:
            logging.warning(
                "      atenção: o texto parece embaralhado; confira o .txt%s",
                "" if args.forcar_ocr else " ou tente --forcar-ocr",
            )
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
