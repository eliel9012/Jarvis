"""RAG caveman: BM25 puro em Python sobre arquivos locais. Sem embeddings, sem rede.

Coloque .txt/.md em Knowledge/ (ou no diretório de config "rag.dir"). O índice é
reconstruído quando algum arquivo muda (mtime) ou via POST /rag/reindex.
"""

import math
import re
import threading
import unicodedata
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

EXTENSIONS = {".txt", ".md", ".markdown"}

# Palavras vazias PT-BR mais comuns: não ajudam no ranking e inflam a consulta.
STOPWORDS = set(
    """a o as os um uma uns umas de do da dos das no na nos nas em por para pra
    com sem e ou que se ao aos à às é são foi ser ter tem como mais mas muito
    eu tu ele ela nós vós eles elas me te lhe meu minha seu sua isso isto esse
    essa este esta aquele aquela qual quais quando onde porque qual sobre
    the of and to in is it for on with""".split()
)


def tokenize(text: str) -> list[str]:
    folded = unicodedata.normalize("NFKD", text.lower())
    folded = "".join(c for c in folded if not unicodedata.combining(c))
    return [w for w in re.findall(r"[a-z0-9]+", folded) if len(w) > 1 and w not in STOPWORDS]


def chunk_text(text: str, max_chars: int = 800, overlap: int = 120) -> list[str]:
    """Quebra por parágrafos; parágrafo enorme vira janela deslizante."""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    chunks: list[str] = []
    current = ""
    for paragraph in paragraphs:
        while len(paragraph) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(paragraph[:max_chars])
            paragraph = paragraph[max_chars - overlap:]
        candidate = f"{current}\n\n{paragraph}".strip()
        if current and len(candidate) > max_chars:
            chunks.append(current)
            current = paragraph
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


@dataclass
class Chunk:
    source: str
    text: str
    terms: Counter
    length: int


class KnowledgeBase:
    def __init__(self, root: Path, k1: float = 1.5, b: float = 0.75):
        self.root = root
        self.k1 = k1
        self.b = b
        self.chunks: list[Chunk] = []
        self.df: Counter = Counter()
        self.avg_len = 0.0
        self._signature: tuple = ()
        self._lock = threading.Lock()

    def _files(self) -> list[Path]:
        if not self.root.exists():
            return []
        return sorted(
            p for p in self.root.rglob("*")
            if p.is_file() and p.suffix.lower() in EXTENSIONS and not p.name.startswith(".")
        )

    def _current_signature(self) -> tuple:
        return tuple((str(p), p.stat().st_mtime_ns, p.stat().st_size) for p in self._files())

    def reindex(self) -> dict:
        with self._lock:
            chunks: list[Chunk] = []
            for path in self._files():
                try:
                    text = path.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                source = str(path.relative_to(self.root))
                for piece in chunk_text(text):
                    terms = Counter(tokenize(piece))
                    if terms:
                        chunks.append(Chunk(source, piece, terms, sum(terms.values())))
            self.chunks = chunks
            self.df = Counter(term for c in chunks for term in c.terms)
            self.avg_len = sum(c.length for c in chunks) / len(chunks) if chunks else 0.0
            self._signature = self._current_signature()
            return {"files": len({c.source for c in chunks}), "chunks": len(chunks)}

    def ensure_fresh(self) -> None:
        if self._current_signature() != self._signature:
            stats = self.reindex()
            print(f"[rag] índice: {stats['files']} arquivos, {stats['chunks']} trechos")

    def search(self, query: str, top_k: int = 3, min_score: float = 0.0,
               relative_cut: float = 0.3) -> list[dict]:
        """Trechos com score > min_score e >= relative_cut * melhor score."""
        self.ensure_fresh()
        terms = tokenize(query)
        if not terms or not self.chunks:
            return []
        n = len(self.chunks)
        scored = []
        for chunk in self.chunks:
            score = 0.0
            for term in terms:
                tf = chunk.terms.get(term)
                if not tf:
                    continue
                idf = math.log(1 + (n - self.df[term] + 0.5) / (self.df[term] + 0.5))
                norm = tf + self.k1 * (1 - self.b + self.b * chunk.length / self.avg_len)
                score += idf * tf * (self.k1 + 1) / norm
            if score > min_score:
                scored.append((score, chunk))
        if not scored:
            return []
        scored.sort(key=lambda item: item[0], reverse=True)
        floor = scored[0][0] * relative_cut
        return [
            {"source": c.source, "text": c.text, "score": round(s, 3)}
            for s, c in scored[:top_k]
            if s >= floor
        ]


def format_context(hits: list[dict]) -> str:
    """Bloco anexado ao system prompt. Vazio quando nada relevante."""
    if not hits:
        return ""
    body = "\n\n".join(f"[{h['source']}]\n{h['text']}" for h in hits)
    return (
        "\n\nNotas locais do usuário que podem ajudar (use só se forem relevantes; "
        "não invente além delas):\n<contexto>\n" + body + "\n</contexto>"
    )
