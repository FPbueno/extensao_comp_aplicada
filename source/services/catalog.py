import json
import os
from datetime import datetime, timezone
from pathlib import Path


class PublicationsCatalog:
    """
    Catálogo das publicações já processadas pelo pipeline (services/publications.py):
    um JSON com os documentos do acervo, seus metadados e os textos gerados
    pelo LLM. O pipeline grava; a rota /publicacoes do back só lê, e relê o
    arquivo sempre que ele muda, sem precisar reiniciar o container.
    """

    def __init__(self, path):
        self.path = Path(path)
        self._cache = None
        self._cache_mtime = None

    def load(self):
        """Documentos do catálogo, por nome de arquivo ({} se ele ainda não existe)."""
        try:
            mtime = self.path.stat().st_mtime
        except FileNotFoundError:
            return {}
        if mtime != self._cache_mtime:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            self._cache = {entry["file"]: entry for entry in data.get("articles", [])}
            self._cache_mtime = mtime
        return self._cache

    def articles(self):
        """Lista para o front, das mais recentes para as mais antigas."""
        return sorted(self.load().values(), key=lambda a: (a.get("year") or "", a["file"]), reverse=True)

    def save(self, entries):
        """
        Grava o catálogo inteiro de uma vez, num arquivo temporário renomeado
        no fim: quem estiver lendo nunca vê um JSON pela metade.
        """
        data = {
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "total": len(entries),
            "articles": sorted(entries.values(), key=lambda a: a["file"]),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        partial = self.path.with_suffix(".part")
        with open(partial, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
            f.write("\n")
        os.replace(partial, self.path)
        self._cache, self._cache_mtime = dict(entries), self.path.stat().st_mtime
