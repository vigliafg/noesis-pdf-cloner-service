"""Motore di clonazione headless (adattato da ``noesis-pdf-cloner``).

Differenze rispetto alla versione desktop:

- stato **per documento** (niente variabili globali): più job in parallelo;
- ``doc_key`` = SHA-256 del contenuto (gli upload possono avere nomi uguali);
- cache **versionata** (schema + versione motore + modello) con scritture
  **atomiche** e **lock inter-processo** (CLI e server possono condividerla);
- subprocess in un **process group** così il cancel può terminarlo;
- ``render_thumb`` e ``page_labels`` per l'anteprima.

Motori disponibili (identici al desktop):

* ``google``  → catena gratuita ``gtranslate_cli.py`` via ``--clitranslator``
* ``bing``    → traduttore Bing built-in di pdf2zh_next
* ``llm``     → LLM via OpenRouter (flag pdf2zh ``--openai``; gpt-oss-120b).
                 L'alias ``openai`` è accettato e normalizzato a ``llm``.
"""

from __future__ import annotations

import contextlib
import glob
import hashlib
import logging
import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from pathlib import Path
from typing import Iterator

from . import ocr_scans, text_translate
from .metrics import ENGINE_PROCS, METRICS
from .models import normalize_engine, normalize_llm_model
from .pagelabels import build_page_labels

log = logging.getLogger("noesis.engine")

ENGINES: tuple[str, ...] = ("google", "bing", "llm")
CACHE_SCHEMA_VERSION = "1"
# Marker di cache della feature sperimentale "motore veloce" (allineato a
# ``engine_patch.PATCH_VERSION``).
FAST_ENGINE_TAG = "fast1"
DEFAULT_MODEL = "openai/gpt-oss-120b"
DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
# Timeout per singola chiamata LLM (secondi): identico al desktop. Senza
# ``--openai-timeout`` pdf2zh_next usa il proprio default, che può essere molto
# più alto e lasciare appesa una pagina su un provider lento.
DEFAULT_LLM_TIMEOUT = 90
DEFAULT_QPS_GOOGLE = 2
DEFAULT_QPS_BING = 5
DEFAULT_PAGE_TIMEOUT = 900  # secondi per pagina densa (pdf2zh + BabelDOC)


# ── eccezioni ───────────────────────────────────────────────────────────────


class EngineError(RuntimeError):
    """Errore generico del motore."""


class EngineNotFoundError(EngineError):
    """pdf2zh_next non trovato."""


class TranslationCancelled(EngineError):
    """Traduzione annullata dall'utente."""


# ── classificazione dei fallimenti di pdf2zh_next ───────────────────────────
#
# Stessa logica del desktop (``clone_engine.classify_engine_failure``): il primo
# marcatore che compare nello stderr determina il codice.

_FAILURE_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "invalid_key",
        (
            "401",
            "unauthorized",
            "invalid api key",
            "invalid_api_key",
            "no auth credentials",
            "authentication",
        ),
    ),
    ("forbidden", ("403", "forbidden", "permission denied")),
    (
        "no_credits",
        (
            "402",
            "payment required",
            "insufficient credit",
            "insufficient_quota",
            "quota exceeded",
            "out of credits",
        ),
    ),
    ("rate_limited", ("429", "rate limit", "too many requests")),
    (
        "model_not_found",
        ("404", "model not found", "no endpoints found", "not a valid model"),
    ),
    (
        "network",
        (
            "connection",
            "timed out",
            "timeout",
            "getaddrinfo",
            "name or service not known",
            "temporary failure in name resolution",
            "ssl",
            "proxy",
            "network is unreachable",
            "max retries exceeded",
            "nodename nor servname",
        ),
    ),
)

_FAILURE_MESSAGES = {
    "invalid_key": "chiave OpenRouter non valida o rifiutata (401)",
    "forbidden": "accesso a OpenRouter rifiutato (403)",
    "no_credits": "credito OpenRouter esaurito (402)",
    "rate_limited": "troppe richieste a OpenRouter (429)",
    "model_not_found": "modello LLM non disponibile su OpenRouter (404)",
    "network": "impossibile contattare OpenRouter (rete/proxy/timeout)",
}


def classify_engine_failure(text: str) -> str:
    """Classifica un fallimento di ``pdf2zh_next`` a partire dallo stderr.

    Ritorna uno tra: ``invalid_key``, ``forbidden``, ``no_credits``,
    ``rate_limited``, ``model_not_found``, ``network``, ``unknown``.
    """
    low = (text or "").lower()
    for code, markers in _FAILURE_MARKERS:
        if any(marker in low for marker in markers):
            return code
    return "unknown"


def _engine_failure_code(engine: str, stderr: str, stdout: str) -> str | None:
    """Codice classificato, o ``None`` se non riconosciuto.

    Guarda **sia stderr sia stdout**: con alcune chiavi non valide
    ``pdf2zh_next`` esce con codice **0**, stderr vuoto e l'errore (401) su
    stdout, quindi la sola stderr non basta.
    """
    code = classify_engine_failure((stderr or "") + "\n" + (stdout or ""))
    if code != "unknown" and (engine == "llm" or code == "network"):
        return code
    return None


# ── localizzazione dell'eseguibile ──────────────────────────────────────────


def _is_windows() -> bool:
    return os.name == "nt"


def _bin_name(base: str) -> str:
    return f"{base}.exe" if _is_windows() else base


def _candidate_pdf2zh() -> list[Path]:
    here = Path(__file__).resolve().parent
    roots = [here.parent, Path.cwd()]
    roots.extend([here.parent.parent / "pdfcloner", here.parent.parent / "noesis-pdf-cloner"])
    exe = _bin_name("pdf2zh_next")
    candidates: list[Path] = []
    for root in roots:
        candidates.append(root / ".venv2" / "bin" / exe)
        candidates.append(root / ".venv2" / "Scripts" / exe)
    return candidates


def find_pdf2zh_bin(override: str | Path | None = None) -> Path | None:
    """Priorità: override → env ``PDF2ZH_BIN`` → ``.venv2`` accanto al repo."""
    seen: set[str] = set()
    ordered: list[Path] = []
    if override:
        ordered.append(Path(override).expanduser())
    env = os.environ.get("PDF2ZH_BIN")
    if env:
        ordered.append(Path(env).expanduser())
    ordered.extend(_candidate_pdf2zh())
    for cand in ordered:
        key = str(cand)
        if key in seen:
            continue
        seen.add(key)
        if cand.is_file():
            return cand
    return None


def venv_python_for(pdf2zh_bin: Path) -> str:
    bin_dir = pdf2zh_bin.parent
    for name in (_bin_name("python"), _bin_name("python3")):
        candidate = bin_dir / name
        if candidate.is_file():
            return str(candidate)
    return sys.executable


def _gtranslate_cli_path() -> Path:
    return Path(__file__).resolve().with_name("gtranslate_cli.py")


def _engine_wrapper_path() -> Path:
    """Percorso di ``engine_wrapper.py`` (feature fast, accanto a engine.py)."""
    return Path(__file__).resolve().with_name("engine_wrapper.py")


def _engine_worker_path() -> Path:
    """Percorso di ``engine_worker.py`` (worker persistente, accanto a engine.py)."""
    return Path(__file__).resolve().with_name("engine_worker.py")


def page_has_text(path: str | Path) -> bool:
    """True se la pagina contiene testo estraibile.

    Distingue due casi con lo stesso sintomo (nessun ``.mono.pdf``): pagina
    **senza testo** (copertina, scansione) → si usa l'originale; pagina con
    testo ma nessuna traduzione → errore vero.
    """
    try:
        import pymupdf
    except ImportError:  # pragma: no cover
        return True
    try:
        with pymupdf.open(str(path)) as doc:
            if len(doc) == 0:
                return False
            return bool(doc[0].get_text().strip())
    except Exception:  # noqa: BLE001 — in dubbio non mascherare un errore
        return True


# ── semaforo globale sui processi motore ────────────────────────────────────

_SEM_LOCK = threading.Lock()
_SEMAPHORE: threading.BoundedSemaphore | None = None
_SEM_SIZE = 0


def get_engine_semaphore(max_procs: int) -> threading.BoundedSemaphore:
    """Semaforo condiviso (per processo) che limita i pdf2zh_next simultanei."""
    global _SEMAPHORE, _SEM_SIZE
    size = max(1, int(max_procs))
    with _SEM_LOCK:
        if _SEMAPHORE is None or _SEM_SIZE != size:
            _SEMAPHORE = threading.BoundedSemaphore(size)
            _SEM_SIZE = size
    return _SEMAPHORE


# ── lock inter-processo ─────────────────────────────────────────────────────

try:  # pragma: no cover - dipende dalla piattaforma
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]


@contextlib.contextmanager
def interprocess_lock(target: Path) -> Iterator[None]:
    """Lock esclusivo su file, per coordinare processi diversi sulla cache."""
    target.parent.mkdir(parents=True, exist_ok=True)
    handle = open(target, "a+")
    try:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        if fcntl is not None:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


# ── engine ──────────────────────────────────────────────────────────────────


class CloneEngine:
    """Pipeline split → pdf2zh_next → cache, per documento ed engine."""

    def __init__(
        self,
        cache_root: str | Path,
        *,
        pdf2zh_bin: str | Path | None = None,
        max_engine_procs: int = 4,
        page_timeout: int = DEFAULT_PAGE_TIMEOUT,
        cache_version: str = "1",
        llm_model: str = DEFAULT_MODEL,
        llm_base_url: str = DEFAULT_BASE_URL,
        llm_timeout: int = DEFAULT_LLM_TIMEOUT,
        qps_google: int = DEFAULT_QPS_GOOGLE,
        qps_bing: int = DEFAULT_QPS_BING,
        api_key: str | None = None,
        llm_pool_workers: int = 4,
        fast_engine: bool = False,
        fast_flags: bool = False,
        fast_worker: bool = False,
        llm_reasoning_effort: str = "",
        llm_json_mode: bool = False,
        numeric_lists: bool = False,
        llm_system_prompt: str = "",
        ocr_config=None,
        ocr_enabled: bool = False,
    ) -> None:
        self.cache_root = Path(cache_root)
        self.split_root = self.cache_root / "split"
        self.translated_root = self.cache_root / "translated"
        # Tag del worker persistente: engine diversi devono avere cartelle di
        # ready/log separate, altrimenti i client si connettono al worker
        # sbagliato (conflitto su ``worker.ready``).
        self._worker_tag = uuid.uuid4().hex[:12]
        self._pdf2zh_override = str(pdf2zh_bin) if pdf2zh_bin else ""
        self._pdf2zh_bin: Path | None = None
        self.max_engine_procs = max(1, int(max_engine_procs))
        self.page_timeout = int(page_timeout)
        self.cache_version = cache_version
        self.llm_model = normalize_llm_model(llm_model) or DEFAULT_MODEL
        self.llm_base_url = llm_base_url
        self.llm_timeout = max(1, int(llm_timeout))
        # Rate limit per richiesta: configurabili come nel desktop.
        self.qps_google = max(1, int(qps_google))
        self.qps_bing = max(1, int(qps_bing))
        self.api_key = api_key or ""
        self.llm_pool_workers = max(1, int(llm_pool_workers))
        # Feature sperimentale "motore veloce" (default OFF, reversibile).
        # Kill switch d'ambiente: NOESIS_FAST_ENGINE=0 / NOESIS_FAST_FLAGS=0.
        self.fast_engine = bool(fast_engine)
        self.fast_flags = bool(fast_flags)
        # Fase 2/3 (sperimentali): worker persistente e opzioni LLM avanzate.
        self.fast_worker = bool(fast_worker)
        self.llm_reasoning_effort = (llm_reasoning_effort or "").strip()
        self.llm_json_mode = bool(llm_json_mode)
        # Opt-in: riconoscimento liste numerate/alfabetiche (patch runtime).
        self.numeric_lists = bool(numeric_lists)
        self.llm_system_prompt = (llm_system_prompt or "").strip()
        # OCR delle pagine scansionate (Mistral via OpenRouter → Markdown).
        self.ocr_config = ocr_config
        self.ocr_enabled = bool(ocr_enabled)
        self._worker_client = None
        self._worker_lock = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._doc_key_cache: dict[tuple, str] = {}
        self.split_root.mkdir(parents=True, exist_ok=True)
        self.translated_root.mkdir(parents=True, exist_ok=True)

    # ── documento ────────────────────────────────────────────────────────
    @staticmethod
    def compute_doc_key(path: str | Path) -> str:
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def doc_key(self, path: str | Path) -> str:
        p = Path(path)
        try:
            st = p.stat()
            key = (str(p), st.st_size, st.st_mtime_ns)
        except OSError:
            return self.compute_doc_key(p)
        cached = self._doc_key_cache.get(key)
        if cached:
            return cached
        value = self.compute_doc_key(p)
        self._doc_key_cache[key] = value
        return value

    def pdf2zh_bin(self) -> Path | None:
        if self._pdf2zh_bin is None or not self._pdf2zh_bin.is_file():
            self._pdf2zh_bin = find_pdf2zh_bin(self._pdf2zh_override)
        return self._pdf2zh_bin

    def available(self) -> bool:
        return self.pdf2zh_bin() is not None

    # ── percorsi cache ───────────────────────────────────────────────────
    def _version_tag(self) -> str:
        tag = f"cs{CACHE_SCHEMA_VERSION}-e{self.cache_version}"
        if self.api_key:  # il modello LLM incide sul risultato
            tag += "-" + hashlib.sha1(self.llm_model.encode()).hexdigest()[:8]
        if self._fast_engine_active():
            tag += f"-{FAST_ENGINE_TAG}"
        if self.numeric_lists:
            tag += "-lists1"
        prompt = (self.llm_system_prompt or "").strip()
        if prompt:
            tag += "-p" + hashlib.sha1(prompt.encode()).hexdigest()[:6]
        return tag

    def split_path(self, doc_key: str, page: int) -> Path:
        return self.split_root / doc_key / f"page_{page:06d}.pdf"

    def _ocr_tag(self) -> str:
        config = self.ocr_config
        return config.tag() if config is not None else ocr_scans.OcrConfig("").tag()

    def ocr_markdown_path(self, doc_key: str, page: int) -> Path:
        return (
            self.split_root / doc_key / self._ocr_tag()
            / f"page_{page:06d}.md"
        )

    def ocr_assets_dir(self, doc_key: str, page: int) -> Path:
        return (
            self.split_root / doc_key / self._ocr_tag()
            / "assets" / f"page_{page:06d}"
        )

    def markdown_path(
        self, doc_key: str, page: int, engine: str, lang_in: str, lang_out: str
    ) -> Path | None:
        path = self.translated_markdown_path(
            doc_key, page, engine, lang_in, lang_out
        )
        return path if path.is_file() else None

    def translated_markdown_path(
        self, doc_key: str, page: int, engine: str, lang_in: str, lang_out: str
    ) -> Path:
        return self.translated_path_for(
            doc_key, page, engine, lang_in, lang_out
        ).with_suffix(".md")

    def translated_path_for(
        self,
        doc_key: str,
        page: int,
        engine: str,
        lang_in: str,
        lang_out: str,
    ) -> Path:
        tag = self._version_tag()
        if self.ocr_markdown_path(doc_key, page).is_file():
            tag += "-" + self._ocr_tag()
        return (
            self.translated_root
            / doc_key
            / engine
            / f"{lang_in}-{lang_out}"
            / tag
            / f"page_{page:06d}.pdf"
        )

    def is_cached(self, doc_key, page, engine, lang_in, lang_out) -> bool:
        return self.translated_path_for(doc_key, page, engine, lang_in, lang_out).is_file()

    def cached_pages(
        self, doc_key, pages, engine, lang_in, lang_out
    ) -> list[int]:
        return [
            p
            for p in pages
            if self.is_cached(doc_key, p, engine, lang_in, lang_out)
        ]

    def _lock_for(self, key: str) -> threading.Lock:
        with self._locks_guard:
            if key not in self._locks:
                self._locks[key] = threading.Lock()
            return self._locks[key]

    # ── split ────────────────────────────────────────────────────────────
    def ensure_split(self, src: str | Path, doc_key: str, page: int) -> Path:
        """Estrae la singola pagina in un PDF leggero (cache). ``page`` 0-based."""
        path = self.split_path(doc_key, page)
        if path.is_file():
            return path
        path.parent.mkdir(parents=True, exist_ok=True)
        import pymupdf  # import locale: l'app può girare senza la parte render

        tmp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
        try:
            with pymupdf.open(str(src)) as document:
                new = pymupdf.open()
                try:
                    new.insert_pdf(document, from_page=page, to_page=page)
                    new.save(str(tmp), garbage=4, deflate=True)
                finally:
                    new.close()
            os.replace(tmp, path)
        except Exception as exc:
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise EngineError(f"impossibile estrarre la pagina {page + 1}: {exc}") from exc
        return path

    # ── anteprima ────────────────────────────────────────────────────────
    @staticmethod
    def page_count(path: str | Path) -> int:
        import pymupdf

        with pymupdf.open(str(path)) as document:
            return document.page_count

    @staticmethod
    def page_labels(path: str | Path) -> list[str]:
        import pymupdf

        with pymupdf.open(str(path)) as document:
            count = document.page_count
            spec = []
            if hasattr(document, "get_page_labels"):
                with contextlib.suppress(Exception):
                    spec = document.get_page_labels()
        return build_page_labels(spec, count)

    @staticmethod
    def toc(path: str | Path) -> list:
        import pymupdf

        with pymupdf.open(str(path)) as document:
            with contextlib.suppress(Exception):
                return list(document.get_toc())
        return []

    @staticmethod
    def render_thumb(path: str | Path, page: int, width: int = 200) -> bytes:
        """Rende la pagina come PNG di larghezza ``width`` (per l'anteprima)."""
        import pymupdf

        with pymupdf.open(str(path)) as document:
            if page < 0 or page >= document.page_count:
                raise EngineError(f"pagina {page + 1} fuori intervallo")
            pdf_page = document[page]
            rect = pdf_page.rect
            zoom = max(0.05, float(width) / max(rect.width, 1.0))
            pixmap = pdf_page.get_pixmap(
                matrix=pymupdf.Matrix(zoom, zoom), alpha=False
            )
            return pixmap.tobytes("png")

    # ── esportazione ─────────────────────────────────────────────────────
    def export_pdf(
        self, doc_key, pages, engine, dest: str | Path, lang_in, lang_out
    ) -> int:
        """Unisce i mono-PDF tradotti delle ``pages`` (0-based) in ``dest``."""
        import pymupdf

        destination = Path(dest)
        destination.parent.mkdir(parents=True, exist_ok=True)
        merged = 0
        with pymupdf.open() as out:
            for page in pages:
                src = self.translated_path_for(doc_key, page, engine, lang_in, lang_out)
                if not src.is_file():
                    continue
                with pymupdf.open(str(src)) as document:
                    out.insert_pdf(document)
                    merged += 1
            if merged == 0:
                raise EngineError("nessuna pagina tradotta da esportare")
            tmp = destination.with_suffix(destination.suffix + ".tmp")
            out.save(str(tmp), garbage=4, deflate=True)
            os.replace(tmp, destination)
        return merged

    def export_zip(
        self, doc_key, pages, engine, dest: str | Path, lang_in, lang_out, stem=None
    ) -> int:
        """Raccoglie i mono-PDF tradotti in un archivio ZIP."""
        destination = Path(dest)
        destination.parent.mkdir(parents=True, exist_ok=True)
        prefix = stem or "page"
        written = 0
        tmp = destination.with_suffix(destination.suffix + ".tmp")
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as archive:
            for page in pages:
                src = self.translated_path_for(doc_key, page, engine, lang_in, lang_out)
                if not src.is_file():
                    continue
                archive.write(src, arcname=f"{prefix}_p{page + 1:04d}.pdf")
                written += 1
        if written == 0:
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise EngineError("nessuna pagina tradotta da esportare")
        os.replace(tmp, destination)
        return written

    # ── traduzione ───────────────────────────────────────────────────────
    def _fast_engine_active(self) -> bool:
        """True se la feature "motore veloce" è attiva (setting o env).

        ``NOESIS_FAST_ENGINE=0`` è il kill switch di rollback: riporta al
        percorso storico anche se il setting è attivo.
        """
        raw = os.environ.get("NOESIS_FAST_ENGINE")
        if raw is not None and raw.strip():
            return raw.strip().lower() in ("1", "true", "yes", "on")
        return bool(self.fast_engine)

    def _fast_flags_active(self) -> bool:
        """True se il preset "traduzione rapida" (flag B2) è attivo."""
        if not self._fast_engine_active():
            return False
        raw = os.environ.get("NOESIS_FAST_FLAGS")
        if raw is not None and raw.strip():
            return raw.strip().lower() in ("1", "true", "yes", "on")
        return bool(self.fast_flags)

    def _persistent_active(self) -> bool:
        """True se va usato il worker persistente (Fase 2)."""
        if not self._fast_engine_active():
            return False
        if not bool(getattr(self, "fast_worker", False)):
            return False
        return _engine_worker_path().is_file()

    def _get_worker_client(self, pdf2zh: Path):
        """Crea (una volta) il client del worker persistente."""
        with self._worker_lock:
            if self._worker_client is None:
                from . import engine_client  # noqa: PLC0415

                self._worker_client = engine_client.EngineWorkerClient(
                    venv_python_for(pdf2zh),
                    _engine_worker_path(),
                    engine_client.default_work_dir(
                        self.cache_root, self._worker_tag
                    ),
                    idle_timeout=300.0,
                )
            return self._worker_client

    def close(self) -> None:
        """Termina il worker persistente, se attivo (idempotente)."""
        with self._worker_lock:
            if self._worker_client is not None:
                with contextlib.suppress(Exception):
                    self._worker_client.close()
                self._worker_client = None

    def _run_via_worker(
        self,
        pdf2zh: Path,
        argv: list[str],
        env: dict,
        cancel_event: threading.Event | None,
    ):
        """Job sul worker persistente; ``None`` se non disponibile (fallback)."""
        from . import engine_client  # noqa: PLC0415

        client = self._get_worker_client(pdf2zh)
        try:
            return client.run(
                argv, env, cancel_event=cancel_event, timeout=self.page_timeout
            )
        except engine_client.WorkerCancelled as exc:
            raise TranslationCancelled("traduzione annullata") from exc
        except engine_client.WorkerTimeout as exc:
            raise EngineError("timeout della traduzione") from exc
        except engine_client.WorkerError as exc:
            log.warning(
                "worker persistente non disponibile (%s): uso il subprocess", exc
            )
            return None

    def warmup(self) -> None:
        """Pre-avvia il worker persistente in background (best effort)."""
        if not self._persistent_active():
            return
        with self._worker_lock:
            if getattr(self, "_warmup_started", False):
                return
            self._warmup_started = True

        def _go() -> None:
            try:
                pdf2zh = self.pdf2zh_bin()
                if pdf2zh is None:
                    return
                self._get_worker_client(pdf2zh).ensure_started(self._engine_env())
            except Exception:  # noqa: BLE001
                log.warning("pre-avvio worker fallito", exc_info=True)

        threading.Thread(target=_go, name="engine-warmup", daemon=True).start()

    def _engine_launch_prefix(self, pdf2zh: Path) -> list[str]:
        """Prefisso del comando: wrapper (patch runtime) o binario diretto.

        Fail-safe: se il wrapper manca si usa il binario, così l'esperimento
        non può bloccare la traduzione.
        """
        if self._fast_engine_active():
            wrapper = _engine_wrapper_path()
            if wrapper.is_file():
                py = venv_python_for(pdf2zh)
                return [py, str(wrapper)]
            log.warning(
                "fast_engine attivo ma engine_wrapper.py assente: uso il binario"
            )
        elif self.numeric_lists:
            # La patch delle liste numerate gira nel wrapper.
            wrapper = _engine_wrapper_path()
            if wrapper.is_file():
                return [venv_python_for(pdf2zh), str(wrapper)]
        return [str(pdf2zh)]

    def _quality_flags(self, split: Path) -> list[str]:
        """Flag "traduzione rapida" (B2), solo a feature attiva."""
        if not self._fast_flags_active():
            return []
        flags = [
            "--skip-formula-offset-calculation",
            "--no-remove-non-formula-lines",
        ]
        try:
            from_text = page_has_text(split)
        except Exception:  # noqa: BLE001
            from_text = False
        if from_text:
            flags.append("--skip-scanned-detection")
        return flags

    def _translator_flags(self, engine: str) -> tuple[list[str], str]:
        if normalize_engine(engine) == "llm":
            # La chiave NON va passata come flag: finirebbe in argv
            # (/proc/<pid>/cmdline, leggibile da altri utenti locali). Viene
            # iniettata nell'ambiente in `_translate_uncached` (PDF2ZH_OPENAI_API_KEY).
            flags = [
                "--openai",
                "--openai-model", self.llm_model,
                "--openai-base-url", self.llm_base_url,
                "--openai-timeout", str(int(self.llm_timeout)),
                # Un giro LLM in meno per pagina: il glossario automatico
                # estrae i termini con una chiamata extra (allineato al desktop).
                "--no-auto-extract-glossary",
            ]
            if self.llm_system_prompt:
                flags += ["--custom-system-prompt", self.llm_system_prompt]
            workers = max(1, int(getattr(self, "llm_pool_workers", 1) or 1))
            if self._fast_engine_active():
                # Pool esplicito (anche =1) + qps allineato: altrimenti pdf2zh
                # usa ``qps`` (default 4) come numero di worker.
                flags += [
                    "--pool-max-workers", str(workers),
                    "--qps", str(workers),
                ]
                if self.llm_reasoning_effort:
                    flags += [
                        "--openai-reasoning-effort", self.llm_reasoning_effort,
                        # Senza questo pdf2zh NON invia l'effort al provider.
                        "--openai-send-reasoning-effort",
                    ]
                if self.llm_json_mode:
                    flags += ["--openai-enable-json-mode"]
            elif workers > 1:
                # Più segmenti tradotti insieme nella stessa pagina anche senza
                # la feature "motore veloce" (comportamento del desktop).
                flags += ["--pool-max-workers", str(workers)]
            return (flags, f"llm ({self.llm_model})")
        if engine == "google":
            pdf2zh = self.pdf2zh_bin() or Path(sys.executable)
            py = venv_python_for(pdf2zh)
            cli = _gtranslate_cli_path()
            return (
                [
                    "--clitranslator",
                    "--clitranslator-command", shlex.join([str(py), str(cli)]),
                    "--clitranslator-timeout", "120",
                    "--qps", str(self.qps_google),
                ],
                "google (gratuito, catena)",
            )
        return (["--bing", "--qps", str(self.qps_bing)], "bing")

    def _run_engine(
        self,
        cmd: list[str],
        env: dict,
        cancel_event: threading.Event | None,
    ) -> subprocess.CompletedProcess:
        """Esegue pdf2zh_next limitando i processi e onorando il cancel."""
        semaphore = get_engine_semaphore(self.max_engine_procs)
        acquired = semaphore.acquire(timeout=self.page_timeout)
        if not acquired:
            raise EngineError("timeout in attesa di uno slot motore")
        METRICS.inc(ENGINE_PROCS, 1)
        process: subprocess.Popen | None = None
        try:
            try:
                process = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    env=env,
                    start_new_session=not _is_windows(),
                )
            except OSError as exc:
                raise EngineNotFoundError(f"avvio pdf2zh_next fallito: {exc}") from exc

            deadline = time.monotonic() + self.page_timeout
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    self._kill(process)
                    raise TranslationCancelled("traduzione annullata")
                if time.monotonic() > deadline:
                    self._kill(process)
                    raise EngineError("timeout della traduzione")
                try:
                    stdout, stderr = process.communicate(timeout=1.0)
                    break
                except subprocess.TimeoutExpired:
                    continue
            return subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr)
        finally:
            METRICS.inc(ENGINE_PROCS, -1)
            semaphore.release()

    @staticmethod
    def _kill(process: subprocess.Popen) -> None:
        if process.poll() is not None:
            return
        try:
            if not _is_windows():
                os.killpg(os.getpgid(process.pid), signal.SIGTERM)
            else:  # pragma: no cover - Windows
                # Termina l'intero albero: pdf2zh_next può generare processi figli.
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    capture_output=True,
                    check=False,
                )
        except (ProcessLookupError, PermissionError):
            return
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover
            with contextlib.suppress(Exception):
                if not _is_windows():
                    os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                else:
                    process.kill()

    def translate_page(
        self,
        src: str | Path,
        doc_key: str,
        page: int,
        engine: str,
        lang_in: str,
        lang_out: str,
        cancel_event: threading.Event | None = None,
    ) -> Path:
        """Traduce una pagina (0-based) e ritorna il PDF tradotto in cache.

        Pagine scansionate con OCR attivo: Mistral → Markdown → traduzione →
        PDF hardcopy (senza layout). Le pagine native restano pdf2zh_next.
        """
        engine = normalize_engine(engine)
        if engine not in ENGINES:
            engine = "google"
        out = self.translated_path_for(doc_key, page, engine, lang_in, lang_out)
        split = self.ensure_split(src, doc_key, page)
        scanned = not page_has_text(split)
        ocr_md = self.ocr_markdown_path(doc_key, page)
        ocr_pending = scanned and self.ocr_enabled and not ocr_md.is_file()
        if out.is_file() and not ocr_pending:
            return out
        if scanned and self.ocr_enabled:
            return self._translate_ocr_page(
                src, doc_key, page, engine, lang_in, lang_out, cancel_event
            )

        pdf2zh = None
        if not scanned:
            pdf2zh = self.pdf2zh_bin()
            if pdf2zh is None:
                raise EngineNotFoundError(
                    "pdf2zh_next non trovato: installa il motore (.venv2) o imposta PDF2ZH_BIN"
                )
        if engine == "llm" and not (self.api_key or os.environ.get("OPENROUTER_API_KEY")):
            raise EngineError("OPENROUTER_API_KEY non impostata per il motore LLM")

        out.parent.mkdir(parents=True, exist_ok=True)
        lock_file = out.parent / f".page_{page:06d}.lock"
        with self._lock_for(str(out)):
            with interprocess_lock(lock_file):
                if out.is_file():
                    return out
                return self._translate_uncached(
                    src, doc_key, page, engine, lang_in, lang_out, out, pdf2zh, cancel_event
                )

    def _ocr_llm_options(self, engine: str) -> dict | None:
        if normalize_engine(engine) != "llm":
            return None
        return {
            "model": self.llm_model,
            "base_url": self.llm_base_url,
            "api_key": self.api_key or os.environ.get("OPENROUTER_API_KEY", ""),
            "system_prompt": self.llm_system_prompt,
            "timeout": self.llm_timeout,
        }

    def _page_label(self, src: str | Path, page: int) -> str:
        try:
            return self.page_labels(src)[page]
        except Exception:  # noqa: BLE001 — etichette assenti/errore
            return str(page + 1)

    def _ensure_ocr_markdown(
        self, doc_key: str, page: int, split: Path, src: str | Path,
        cancel_event: threading.Event | None,
    ) -> Path:
        md = self.ocr_markdown_path(doc_key, page)
        if md.is_file():
            return md
        if self.ocr_config is None:
            raise EngineError(
                "OCR non configurato: serve OPENROUTER_API_KEY (e OCR_SCANS=1)"
            )
        page_data = ocr_scans.ocr_page(
            split, self.ocr_config, page_label=self._page_label(src, page)
        )
        if cancel_event is not None and cancel_event.is_set():
            raise TranslationCancelled("annullato")
        ocr_scans.write_ocr_page(page_data, md, self.ocr_assets_dir(doc_key, page))
        log.info(
            "pagina %d: Markdown OCR pronto (%d immagini)",
            page + 1, len(page_data.images),
        )
        return md

    def _translate_ocr_page(
        self, src, doc_key, page, engine, lang_in, lang_out, cancel_event
    ) -> Path:
        split = self.ensure_split(src, doc_key, page)
        lock_file = split.parent / f".ocr_{page:06d}.lock"
        with self._lock_for(f"ocr:{doc_key}:{page}:{engine}"):
            with interprocess_lock(lock_file):
                md = self._ensure_ocr_markdown(
                    doc_key, page, split, src, cancel_event
                )
                # Il tag OCR esiste solo ora (dipende dal Markdown in cache).
                out = self.translated_path_for(
                    doc_key, page, engine, lang_in, lang_out
                )
                out.parent.mkdir(parents=True, exist_ok=True)
                if out.is_file():
                    return out
                llm = self._ocr_llm_options(engine)
                body, images = ocr_scans.read_ocr_page(
                    md, self.ocr_assets_dir(doc_key, page)
                )
                translated = ocr_scans.translate_markdown(
                    body, lang_in, lang_out, engine, llm=llm
                )
                captions = [image.caption for image in images]
                if captions:
                    try:
                        joined = ocr_scans.translate_markdown(
                            "\n\n".join(captions), lang_in, lang_out,
                            engine, llm=llm,
                        )
                        parts = joined.split("\n\n")
                        if len(parts) == len(captions):
                            for image, caption in zip(images, parts):
                                image.caption = caption.strip()
                    except Exception:  # noqa: BLE001 — didascalie non bloccanti
                        log.warning(
                            "traduzione didascalie fallita pagina %d", page + 1
                        )
                label = self._page_label(src, page)
                md_out = out.with_suffix(".md")
                md_out.write_text(
                    ocr_scans.append_figures(
                        translated, images,
                        assets_dir=self.ocr_assets_dir(doc_key, page),
                        page_label=label,
                    ),
                    encoding="utf-8",
                )
                import pymupdf  # noqa: PLC0415

                with pymupdf.open(str(split)) as doc:
                    rect = doc[0].rect
                pages = ocr_scans.build_pdf_from_markdown(
                    translated, images, out,
                    width=rect.width, height=rect.height, page_label=label,
                )
                log.info(
                    "pagina %d: Markdown tradotto (%s), hardcopy %d pagina/e",
                    page + 1, engine, pages,
                )
                return out

    def _engine_env(self, lang_in: str, lang_out: str) -> dict:
        """Ambiente per il motore (subprocess o worker persistente)."""
        env = dict(os.environ)
        env["PDF_LANG_IN"] = lang_in
        env["PDF_LANG_OUT"] = lang_out
        env["PYTHONIOENCODING"] = "utf-8"
        env["CLONE_ENGINE_EVENTS"] = str(self.cache_root / "engine_events.jsonl")
        env["PDF_LLM_MODEL"] = self.llm_model
        env["PDF_LLM_BASE_URL"] = self.llm_base_url
        llm_key = self.api_key or os.environ.get("OPENROUTER_API_KEY", "")
        if llm_key:
            env["OPENROUTER_API_KEY"] = llm_key
            env["PDF2ZH_OPENAI_API_KEY"] = llm_key
        if self.numeric_lists:
            env["NOESIS_NUMERIC_LISTS"] = "1"
        return env

    def _translate_uncached(
        self, src, doc_key, page, engine, lang_in, lang_out, out, pdf2zh, cancel_event
    ) -> Path:
        split = self.ensure_split(src, doc_key, page)
        if not page_has_text(split):
            # Pagina senza testo estraibile (scansione, copertina): non c'è
            # nulla da tradurre e BabelDOC fallisce ("The document contains no
            # paragraphs"), che il worker persistente riporta come exit 1. Si
            # usa l'originale senza invocare il motore.
            log.info(
                "pagina %d (%s): nessun testo da tradurre, uso l'originale",
                page + 1, engine,
            )
            shutil.copyfile(split, out)
            return out
        t_flags, t_name = self._translator_flags(engine)
        work_dir = self.translated_root / "_tmp" / f"tmp_{doc_key[:12]}_{page:06d}_{engine}_{uuid.uuid4().hex[:8]}"
        shutil.rmtree(work_dir, ignore_errors=True)
        work_dir.mkdir(parents=True, exist_ok=True)
        prefix = self._engine_launch_prefix(pdf2zh)
        argv = [
            str(split),
            "--lang-in", lang_in,
            "--lang-out", lang_out,
            "--output", str(work_dir) + os.sep,
            "--watermark-output-mode", "no_watermark",
            "--no-dual",
            "--only-include-translated-page",
            "--disable-config-auto-save",
            "--disable-gui-sensitive-input",
        ] + t_flags + self._quality_flags(split)
        cmd = prefix + argv
        env = self._engine_env(lang_in, lang_out)
        try:
            log.info("traduzione pagina %d via %s", page + 1, t_name)
            result = None
            if self._persistent_active():
                result = self._run_via_worker(pdf2zh, argv, env, cancel_event)
            if result is None:
                result = self._run_engine(cmd, env, cancel_event)
            if result.returncode != 0:
                code = _engine_failure_code(engine, result.stderr, result.stdout)
                # Per l'LLM riportiamo il codice specifico (chiave, credito,
                # rate limit, modello…); per gli altri motori solo la rete.
                if code is not None:
                    log.warning("pdf2zh_next fallito (%s)", code)
                    raise EngineError(f"{_FAILURE_MESSAGES[code]} [{code}]")
                raise EngineError(
                    f"pdf2zh_next exit {result.returncode}: "
                    f"{(result.stderr or '')[-400:]}"
                )
            monos = glob.glob(str(work_dir / "*.mono.pdf"))
            if not monos:
                # La pagina ha testo (i senza testo escono prima): il motore
                # non ha prodotto nulla, quindi la traduzione è fallita. Anche
                # con exit 0 può essere un errore riconoscibile (es. 401
                # gestito internamente e scritto su stdout): classifica.
                code = _engine_failure_code(
                    engine, result.stderr, result.stdout
                )
                if code is not None:
                    log.warning("pdf2zh_next fallito (%s)", code)
                    raise EngineError(f"{_FAILURE_MESSAGES[code]} [{code}]")
                detail = (result.stderr or "").strip().splitlines()
                if not detail:
                    detail = [
                        ln.strip()
                        for ln in (result.stdout or "").splitlines()
                        if ln.strip()
                    ]
                tail = detail[-1][:200] if detail else ""
                raise EngineError(
                    "il motore non ha tradotto la pagina"
                    + (f": {tail}" if tail else "")
                )
            os.replace(monos[0], out)
            return out
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
