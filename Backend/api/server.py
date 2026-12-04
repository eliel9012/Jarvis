"""Backend unificado JARVIS — FastAPI em 127.0.0.1:8765 (100% local).

Endpoints:
  GET  /health
  GET  /models
  POST /stt          (upload wav)
  POST /chat         {messages: [{role, content}]}
  POST /tts          {text, speed, ref_audio?, ref_text?}
  POST /tts/stream   {text, speed, voice?, ref_audio?, ref_text?} -> NDJSON/PCM16
  GET  /tts/voices
  POST /conversation (upload wav -> STT -> LLM -> TTS)
"""
import base64
import json
import os
import re
import shutil
import threading
import time
import unicodedata
import uuid
from pathlib import Path

import numpy as np
import soundfile as sf
import uvicorn
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from local_llm import LocalLLMEngine
from mcp_client import MCPHub, parse_tool_calls
from rag import KnowledgeBase, format_context

CONFIG_PATH = Path(__file__).resolve().parent.parent.parent / "Config" / "config.json"
PROJECT_ROOT = CONFIG_PATH.parent.parent
SYSTEM_PROMPT_PATH = PROJECT_ROOT / "Config" / "system_prompt.txt"
OUTPUT_DIR = PROJECT_ROOT / "Audio" / "output"

with open(CONFIG_PATH) as f:
    CONFIG = json.load(f)

LLM = CONFIG["llm"]
LLM_MODEL = LLM["model"]
STT_CFG = CONFIG["stt"]
TTS_CFG = CONFIG["tts"]
RAG_CFG = CONFIG.get("rag", {})
MCP_CFG = CONFIG.get("mcp", {})


def hf_snapshot(repo_id: str) -> Path | None:
    """Pasta local do snapshot mais recente de um repo do Hugging Face, se houver."""
    local = Path(os.path.expanduser(repo_id))
    if local.exists():
        return local
    hub = Path(os.environ.get("HF_HUB_CACHE") or (
        Path(os.environ.get("HF_HOME", "~/.cache/huggingface")).expanduser() / "hub"
    ))
    snapshots = hub / f"models--{repo_id.replace('/', '--')}" / "snapshots"
    if not snapshots.is_dir():
        return None
    filled = [p for p in snapshots.iterdir() if p.is_dir() and any(p.iterdir())]
    return max(filled, key=lambda p: p.stat().st_mtime) if filled else None


def hf_cached(repo_id: str) -> bool:
    """True se o repo do Hugging Face já tem snapshot no cache local."""
    if "/" not in repo_id:
        return True  # caminho local, não precisa do Hub
    return hf_snapshot(repo_id) is not None


def prefer_offline_hub() -> bool:
    """Com os modelos em cache, liga HF_HUB_OFFLINE antes do primeiro import do Hub.

    Sem isso, mlx-audio/kokoro chamam snapshot_download a cada abertura: checam
    (e às vezes rebaixam) cada arquivo pela rede, o que levava mais de um minuto.
    """
    if "HF_HUB_OFFLINE" in os.environ:
        return os.environ["HF_HUB_OFFLINE"] not in ("", "0")
    if all(hf_cached(m) for m in (STT_CFG["model"], TTS_CFG["model"])):
        os.environ["HF_HUB_OFFLINE"] = "1"
        print("[hub] modelos em cache: modo offline")
        return True
    print("[hub] modelo ausente no cache: o primeiro uso vai baixar")
    return False


HF_OFFLINE = prefer_offline_hub()


def project_path(value: str) -> Path:
    path = Path(os.path.expanduser(value))
    return path if path.is_absolute() else PROJECT_ROOT / path


KNOWLEDGE = KnowledgeBase(project_path(RAG_CFG.get("dir", "Knowledge")))
MCP_HUB = MCPHub(
    project_path(MCP_CFG.get("config", "Config/mcp.json")),
    max_result_chars=int(MCP_CFG.get("max_result_chars", 4000)),
)

SYSTEM_PROMPT = "Você é Jarvis, um assistente pessoal local."
if SYSTEM_PROMPT_PATH.exists():
    SYSTEM_PROMPT = SYSTEM_PROMPT_PATH.read_text().strip()

app = FastAPI(title="Jarvis Local Backend", version="0.1.4")
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"]
)

_stt_model = None
_stt_warmed = False
_llm_engine = None
_llm_warmed = False
_llm_warmup_error = None
_tts_model = None
_tts_model_id = None
_tts_warmed = False
_tts_warmup_error = None
_vibevoice_model = None

# Os modelos MLX globais não são thread-safe. STT/LLM e TTS usam locks separados:
# isso impede duas gerações do mesmo modelo de se misturarem, mas permite aquecer
# o TTS em segundo plano sem bloquear uma transcrição ou resposta da LLM.
_pipeline_lock = threading.Lock()
_tts_lock = threading.Lock()

def load_stt():
    global _stt_model
    if _stt_model is None:
        from mlx_audio.stt.utils import load_model as load_stt_model

        print(f"[stt] carregando {STT_CFG['model']} ...")
        _stt_model = load_stt_model(model_path=STT_CFG["model"])
    return _stt_model


def load_vibevoice():
    """Carrega o VibeVoice-Realtime sob demanda, sem descarregar o Kokoro."""
    global _vibevoice_model
    if _vibevoice_model is None:
        repo = vibevoice_cfg().get("model", "")
        snapshot = hf_snapshot(repo) if repo else None
        if snapshot is None:
            raise RuntimeError(
                f"VibeVoice ({repo or 'sem modelo configurado'}) não está no cache local"
            )
        from mlx_audio.tts.utils import load_model as load_tts_model

        print(f"[tts] carregando {repo} ...")
        # O mlx-audio deduz o tipo do modelo pelo nome da pasta; o snapshot é um hash.
        _vibevoice_model = load_tts_model(model_path=str(snapshot), model_name_parts=["vibevoice"])
    return _vibevoice_model


def configured_llm_path() -> Path:
    value = Path(os.path.expanduser(LLM["model_path"]))
    return value if value.is_absolute() else PROJECT_ROOT / value


def load_llm() -> LocalLLMEngine:
    global _llm_engine
    if _llm_engine is None:
        _llm_engine = LocalLLMEngine(configured_llm_path())
    _llm_engine.load()
    return _llm_engine


def load_tts(model_id: str):
    global _tts_model, _tts_model_id
    if _tts_model is None or _tts_model_id != model_id:
        print(f"[tts] carregando {model_id} ...")
        if is_kokoro_tts(model_id):
            from kokoro_mlx import KokoroTTS

            _tts_model = KokoroTTS.from_pretrained(model_id)
        else:
            from mlx_audio.tts.utils import load_model as load_tts_model

            _tts_model = load_tts_model(model_path=model_id)
        _tts_model_id = model_id
    return _tts_model


def is_kokoro_tts(model_id: str | None = None) -> bool:
    return (
        TTS_CFG.get("provider") == "kokoro_mlx"
        or "kokoro" in (model_id or TTS_CFG.get("model", "")).lower()
    )


def configured_tts_reference() -> tuple[str | None, str | None]:
    value = TTS_CFG.get("ref_audio")
    if not value:
        return None, TTS_CFG.get("ref_text")
    path = Path(os.path.expanduser(value))
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return str(path), TTS_CFG.get("ref_text")


def tts_token_budget(text: str) -> int:
    return min(420, max(180, int(len(text) * 2.2)))


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def run_stt(audio_path: str) -> dict:
    from mlx_audio.stt.generate import generate_transcription

    model = load_stt()
    info = sf.info(audio_path)
    started = time.perf_counter()
    segments = generate_transcription(
        model=model,
        audio=audio_path,
        output_path="-",
        format="txt",
        language=STT_CFG.get("language", "pt"),
        verbose=False,
    )
    processing_time = time.perf_counter() - started
    text = segments.text.strip() if getattr(segments, "text", None) else ""
    return {
        "text": text,
        "language": getattr(segments, "language", STT_CFG.get("language", "pt")),
        "duration": round(info.duration, 2),
        "processing_time": round(processing_time, 3),
        "rtf": round(processing_time / info.duration, 3) if info.duration else None,
    }


def normalize_tts_text(text: str) -> str:
    """Remove marcação que não deve ser pronunciada e compacta espaços."""
    text = re.sub(r"```(?:\w+)?\s*(.*?)```", r"\1", text, flags=re.DOTALL)
    text = re.sub(r"\[([^\]]+)]\([^)]+\)", r"\1", text)
    text = re.sub(r"^\s{0,3}(?:#{1,6}|[-+*])\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"[`*_~>]", "", text)
    # Emojis/símbolos pictográficos podem fazer o Qwen3-TTS entrar em geração
    # longa ou vazia. O conteúdo textual continua intacto no histórico/UI.
    text = "".join(
        character
        for character in text
        if unicodedata.category(character) not in {"Cs", "So"}
    )
    return re.sub(r"\s+", " ", text).strip()


VIBEVOICE_PREFIX = "vibevoice:"


def vibevoice_cfg() -> dict:
    return TTS_CFG.get("vibevoice") or {}


def default_tts_voice() -> str:
    return TTS_CFG.get("voice", "pm_alex")


def tts_voices() -> list[dict]:
    """Vozes que o app pode escolher. VibeVoice só aparece disponível se estiver em cache."""
    kokoro = TTS_CFG.get("voices") or [default_tts_voice()]
    if isinstance(kokoro, list):
        kokoro = {v: f"Kokoro {v}" for v in kokoro}
    voices = [
        {"id": v, "engine": "kokoro", "label": label, "experimental": False, "available": True}
        for v, label in kokoro.items()
    ]
    vv = vibevoice_cfg()
    if vv.get("model"):
        snapshot = hf_snapshot(vv["model"])
        tokenizer_ok = hf_cached(vv.get("tokenizer", "Qwen/Qwen2.5-0.5B"))
        for name, label in (vv.get("voices") or {}).items():
            available = bool(
                snapshot and tokenizer_ok and (snapshot / "voices" / f"{name}.safetensors").exists()
            )
            voices.append(
                {
                    "id": VIBEVOICE_PREFIX + name,
                    "engine": "vibevoice",
                    "label": label,
                    "experimental": True,
                    "available": available,
                }
            )
    return voices


def split_tts_text(text: str, max_chars: int = 160) -> list[str]:
    """Quebra em frases curtas; frases grandes são divididas por palavras."""
    cleaned = normalize_tts_text(text)
    if not cleaned:
        return []

    units = re.split(r"(?<=[.!?…;:])\s+", cleaned)
    pieces: list[str] = []
    for unit in units:
        words = unit.split()
        current = ""
        for word in words:
            candidate = f"{current} {word}".strip()
            if current and len(candidate) > max_chars:
                pieces.append(current)
                current = word
            else:
                current = candidate
        if current:
            pieces.append(current)

    chunks: list[str] = []
    current = ""
    for piece in pieces:
        candidate = f"{current} {piece}".strip()
        if current and len(candidate) > max_chars:
            chunks.append(current)
            current = piece
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def _generate_tts_chunk(
    generate_audio,
    model,
    text: str,
    out_dir: Path,
    prefix: str,
    speed: float,
    ref_audio,
    ref_text,
    depth: int = 0,
    retry: int = 0,
) -> list[Path]:
    # Qwen3-TTS produz cerca de 12,5 tokens de áudio por segundo. O limite
    # dinâmico impede o loop de 1.200 tokens/96 s observado em textos longos.
    # O piso anterior de 100 tokens causava falsos positivos até em "Bom dia!".
    base_tokens = tts_token_budget(text)
    max_tokens = min(560, int(base_tokens * (1.45 if retry else 1.0)))
    output = out_dir / f"{prefix}.wav"
    generate_audio(
        text=text,
        model=model,
        output_path=str(out_dir),
        file_prefix=prefix,
        audio_format="wav",
        join_audio=True,
        verbose=False,
        max_tokens=max_tokens,
        temperature=TTS_CFG.get("temperature", 0.55),
        speed=speed,
        ref_audio=ref_audio,
        ref_text=ref_text,
        lang_code=TTS_CFG.get("language", "Portuguese"),
        instruct=TTS_CFG.get("instruct"),
    )
    if not output.exists():
        raise HTTPException(500, "TTS não gerou áudio")

    duration = sf.info(output).duration
    token_limit_duration = max_tokens / 12.5
    hit_token_limit = duration >= token_limit_duration * 0.92
    if hit_token_limit and len(text) > 72 and depth < 2:
        output.unlink(missing_ok=True)
        smaller = split_tts_text(text, max_chars=max(40, len(text) // 2))
        if len(smaller) > 1:
            generated: list[Path] = []
            for index, chunk in enumerate(smaller):
                generated.extend(
                    _generate_tts_chunk(
                        generate_audio,
                        model,
                        chunk,
                        out_dir,
                        f"{prefix}_{index:02d}",
                        speed,
                        ref_audio,
                        ref_text,
                        depth + 1,
                    )
                )
            return generated
    if hit_token_limit and retry == 0:
        output.unlink(missing_ok=True)
        return _generate_tts_chunk(
            generate_audio,
            model,
            text,
            out_dir,
            prefix,
            speed,
            ref_audio,
            ref_text,
            depth,
            retry=1,
        )
    if hit_token_limit:
        output.unlink(missing_ok=True)
        raise HTTPException(500, "TTS atingiu o limite de geração antes de concluir a fala")
    return [output]


def cleanup_orphaned_audio(max_age_seconds: float = 3600) -> int:
    """Remove WAVs temporários abandonados por encerramentos inesperados."""
    if not OUTPUT_DIR.exists():
        return 0
    cutoff = time.time() - max_age_seconds
    removed = 0
    for path in OUTPUT_DIR.glob("*.wav"):
        is_generated = path.stem.isdigit() or path.name.startswith("in_")
        if not is_generated:
            continue
        try:
            if path.stat().st_mtime <= cutoff:
                path.unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    return removed


def _join_and_normalize_audio(paths: list[Path], destination: Path) -> float:
    audio_parts: list[np.ndarray] = []
    sample_rate: int | None = None
    for path in paths:
        audio, rate = sf.read(path, dtype="float32", always_2d=True)
        if sample_rate is None:
            sample_rate = rate
        elif rate != sample_rate:
            raise HTTPException(500, "TTS gerou blocos com taxas de amostragem diferentes")
        if audio_parts:
            audio_parts.append(np.zeros((int(rate * 0.12), audio.shape[1]), dtype=np.float32))
        audio_parts.append(audio)

    if not audio_parts or sample_rate is None:
        raise HTTPException(500, "TTS não gerou áudio utilizável")
    joined = np.concatenate(audio_parts, axis=0)
    rms = float(np.sqrt(np.mean(np.square(joined))))
    if rms > 1e-5:
        gain = min(8.0, 0.10 / rms)
        joined *= gain
        peak = float(np.max(np.abs(joined)))
        if peak > 0.95:
            joined *= 0.95 / peak
    sf.write(destination, joined, sample_rate, subtype="PCM_16")
    return len(joined) / sample_rate


def run_tts(text: str, model_id: str, speed: float = 1.0, ref_audio=None, ref_text=None) -> dict:
    if is_kokoro_tts(model_id):
        return run_kokoro_tts(text, model_id, speed)

    from mlx_audio.tts.generate import generate_audio

    model = load_tts(model_id)
    configured_audio, configured_text = configured_tts_reference()
    ref_audio = ref_audio or configured_audio
    ref_text = ref_text or configured_text
    removed = cleanup_orphaned_audio()
    if removed:
        print(f"[tts] removidos {removed} WAVs órfãos do cache")
    prefix = f"{time.time_ns()}"
    out_dir = OUTPUT_DIR / "gen" / prefix
    out_dir.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    final = OUTPUT_DIR / f"{prefix}.wav"
    chunks = split_tts_text(text)
    if not chunks:
        raise HTTPException(400, "Texto vazio para TTS")
    generated: list[Path] = []
    try:
        for index, chunk in enumerate(chunks):
            generated.extend(
                _generate_tts_chunk(
                    generate_audio,
                    model,
                    chunk,
                    out_dir,
                    f"{prefix}_{index:02d}",
                    speed,
                    ref_audio,
                    ref_text,
                )
            )
        duration = _join_and_normalize_audio(generated, final)
    except Exception:
        final.unlink(missing_ok=True)
        raise
    finally:
        for path in generated:
            path.unlink(missing_ok=True)
        shutil.rmtree(out_dir, ignore_errors=True)
    total = time.perf_counter() - started
    return {
        "text": text,
        "audio_path": str(final),
        "audio_duration_s": round(duration, 2),
        "total_s": round(total, 3),
        "rtf": round(total / duration, 3) if duration else None,
        "chunks": len(chunks),
    }


def run_kokoro_tts(text: str, model_id: str, speed: float = 1.0) -> dict:
    """Compatibilidade com o endpoint WAV; o app usa /tts/stream."""
    chunks = split_tts_text(text, max_chars=220)
    if not chunks:
        raise HTTPException(400, "Texto vazio para TTS")
    removed = cleanup_orphaned_audio()
    if removed:
        print(f"[tts] removidos {removed} WAVs órfãos do cache")

    model = load_tts(model_id)
    sample_rate = int(TTS_CFG.get("sample_rate", 24_000))
    started = time.perf_counter()
    generated = []
    for chunk in chunks:
        result = model.generate(
            chunk,
            voice=TTS_CFG.get("voice", "pm_alex"),
            speed=speed,
            sample_rate=sample_rate,
            language=TTS_CFG.get("language", "pt-br"),
        )
        generated.append(np.asarray(result.audio, dtype=np.float32).reshape(-1))
    joined = np.concatenate(generated)
    prefix = f"{time.time_ns()}"
    final = OUTPUT_DIR / f"{prefix}.wav"
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    sf.write(final, np.clip(joined, -0.95, 0.95), sample_rate, subtype="PCM_16")
    total = time.perf_counter() - started
    duration = len(joined) / sample_rate
    return {
        "text": text,
        "audio_path": str(final),
        "audio_duration_s": round(duration, 2),
        "total_s": round(total, 3),
        "rtf": round(total / duration, 3) if duration else None,
        "chunks": len(chunks),
    }


def _stream_event(payload: dict) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


def stream_tts_audio(
    text: str,
    model_id: str,
    speed: float = 1.0,
    ref_audio: str | None = None,
    ref_text: str | None = None,
    voice: str | None = None,
):
    """Entrega PCM16 mono em NDJSON assim que cada bloco do modelo fica pronto."""
    if voice and voice.startswith(VIBEVOICE_PREFIX):
        yield from stream_vibevoice_audio(text, voice[len(VIBEVOICE_PREFIX):])
        return
    if is_kokoro_tts(model_id):
        yield from stream_kokoro_audio(text, model_id, speed, voice)
        return

    cleaned = normalize_tts_text(text)
    configured_audio, configured_text = configured_tts_reference()
    ref_audio = ref_audio or configured_audio
    ref_text = ref_text or configured_text
    started = time.perf_counter()
    generation = None
    total_samples = 0
    sample_rate = 0
    gain = None

    try:
        with _tts_lock:
            model = load_tts(model_id)
            sample_rate = int(model.sample_rate)
            yield _stream_event({"type": "ready", "sample_rate": sample_rate})
            generation = model.generate(
                text=cleaned,
                speed=speed,
                lang_code=TTS_CFG.get("language", "Portuguese"),
                ref_audio=ref_audio,
                ref_text=ref_text,
                instruct=TTS_CFG.get("instruct"),
                temperature=TTS_CFG.get("temperature", 0.55),
                max_tokens=tts_token_budget(cleaned),
                stream=True,
                streaming_interval=TTS_CFG.get("streaming_interval", 0.32),
                verbose=False,
            )
            for result in generation:
                audio = np.array(result.audio, dtype=np.float32).reshape(-1)
                if not audio.size:
                    continue
                if gain is None:
                    rms = float(np.sqrt(np.mean(np.square(audio))))
                    gain = min(4.0, 0.10 / rms) if rms > 1e-5 else 1.0
                normalized = np.clip(audio * gain, -0.95, 0.95)
                pcm = (normalized * 32767.0).astype("<i2").tobytes()
                total_samples += audio.size
                yield _stream_event(
                    {
                        "type": "audio",
                        "sample_rate": sample_rate,
                        "pcm_s16le": base64.b64encode(pcm).decode("ascii"),
                    }
                )

        if not total_samples:
            yield _stream_event({"type": "error", "detail": "TTS não gerou áudio"})
            return
        total = time.perf_counter() - started
        duration = total_samples / sample_rate
        yield _stream_event(
            {
                "type": "done",
                "audio_duration_s": round(duration, 3),
                "total_s": round(total, 3),
                "rtf": round(total / duration, 3) if duration else None,
            }
        )
    except GeneratorExit:
        raise
    except Exception as error:
        yield _stream_event({"type": "error", "detail": f"TTS falhou: {error}"})
    finally:
        if generation is not None:
            generation.close()
        model = _tts_model
        decoder = getattr(getattr(model, "speech_tokenizer", None), "decoder", None)
        if decoder is not None and hasattr(decoder, "reset_streaming_state"):
            decoder.reset_streaming_state()


def _pcm_event(audio: np.ndarray, sample_rate: int) -> bytes:
    pcm = (np.clip(audio, -0.95, 0.95) * 32767.0).astype("<i2").tobytes()
    return _stream_event(
        {
            "type": "audio",
            "sample_rate": sample_rate,
            "pcm_s16le": base64.b64encode(pcm).decode("ascii"),
        }
    )


def stream_kokoro_audio(text: str, model_id: str, speed: float = 1.0, voice: str | None = None):
    """Gera frases curtas com Kokoro e entrega cada uma diretamente ao player."""
    chunks = split_tts_text(text, max_chars=220)
    if not chunks:
        yield _stream_event({"type": "error", "detail": "Texto vazio para TTS"})
        return

    sample_rate = int(TTS_CFG.get("sample_rate", 24_000))
    started = time.perf_counter()
    total_samples = 0
    try:
        with _tts_lock:
            model = load_tts(model_id)
            yield _stream_event({"type": "ready", "sample_rate": sample_rate})
            for chunk in chunks:
                result = model.generate(
                    chunk,
                    voice=voice or default_tts_voice(),
                    speed=speed,
                    sample_rate=sample_rate,
                    language=TTS_CFG.get("language", "pt-br"),
                )
                audio = np.asarray(result.audio, dtype=np.float32).reshape(-1)
                if not audio.size:
                    continue
                total_samples += audio.size
                yield _pcm_event(audio, sample_rate)
        if not total_samples:
            yield _stream_event({"type": "error", "detail": "TTS não gerou áudio"})
            return
        total = time.perf_counter() - started
        duration = total_samples / sample_rate
        yield _stream_event(
            {
                "type": "done",
                "audio_duration_s": round(duration, 3),
                "total_s": round(total, 3),
                "rtf": round(total / duration, 3) if duration else None,
            }
        )
    except GeneratorExit:
        raise
    except Exception as error:
        yield _stream_event({"type": "error", "detail": f"TTS falhou: {error}"})


def stream_vibevoice_audio(text: str, voice: str):
    """VibeVoice-Realtime (experimental): só entrega áudio no fim de cada geração,
    então fatia por frase curta para o primeiro trecho tocar mais cedo."""
    max_chars = int(vibevoice_cfg().get("max_chars", 120))
    chunks = [
        piece
        for sentence in re.split(r"(?<=[.!?…])\s+", normalize_tts_text(text))
        for piece in split_tts_text(sentence, max_chars=max_chars)
    ]
    if not chunks:
        yield _stream_event({"type": "error", "detail": "Texto vazio para TTS"})
        return

    cfg = vibevoice_cfg()
    started = time.perf_counter()
    total_samples = 0
    sample_rate = 24_000
    try:
        with _tts_lock:
            model = load_vibevoice()
            sample_rate = int(model.sample_rate)
            yield _stream_event({"type": "ready", "sample_rate": sample_rate})
            for chunk in chunks:
                for result in model.generate(
                    text=chunk,
                    voice=voice,
                    cfg_scale=cfg.get("cfg_scale", 1.5),
                    ddpm_steps=cfg.get("ddpm_steps"),
                    verbose=False,
                ):
                    audio = np.asarray(result.audio, dtype=np.float32).reshape(-1)
                    if not audio.size:
                        continue
                    total_samples += audio.size
                    yield _pcm_event(audio, sample_rate)
        if not total_samples:
            yield _stream_event({"type": "error", "detail": "TTS não gerou áudio"})
            return
        total = time.perf_counter() - started
        duration = total_samples / sample_rate
        yield _stream_event(
            {
                "type": "done",
                "audio_duration_s": round(duration, 3),
                "total_s": round(total, 3),
                "rtf": round(total / duration, 3) if duration else None,
            }
        )
    except GeneratorExit:
        raise
    except Exception as error:
        yield _stream_event({"type": "error", "detail": f"VibeVoice falhou: {error}"})


def warm_tts_streaming() -> None:
    """Carrega modelo e kernels Metal antes da primeira pergunta."""
    global _tts_warmed, _tts_warmup_error
    time.sleep(0.5)
    generation = None
    try:
        with _tts_lock:
            model = load_tts(TTS_CFG["model"])
            if is_kokoro_tts(TTS_CFG["model"]):
                model.generate(
                    "Pronto.",
                    voice=TTS_CFG.get("voice", "pm_alex"),
                    sample_rate=int(TTS_CFG.get("sample_rate", 24_000)),
                    language=TTS_CFG.get("language", "pt-br"),
                )
            else:
                ref_audio, ref_text = configured_tts_reference()
                generation = model.generate(
                    text="Pronto.",
                    lang_code=TTS_CFG.get("language", "Portuguese"),
                    ref_audio=ref_audio,
                    ref_text=ref_text,
                    instruct=TTS_CFG.get("instruct"),
                    temperature=TTS_CFG.get("temperature", 0.55),
                    max_tokens=80,
                    stream=True,
                    streaming_interval=TTS_CFG.get("streaming_interval", 0.32),
                    verbose=False,
                )
                next(generation, None)
            _tts_warmed = True
            print("[tts] streaming aquecido")
    except Exception as error:
        _tts_warmup_error = str(error)
        print(f"[tts] falha no aquecimento: {error}")
    finally:
        if generation is not None:
            generation.close()
        model = _tts_model
        decoder = getattr(getattr(model, "speech_tokenizer", None), "decoder", None)
        if decoder is not None and hasattr(decoder, "reset_streaming_state"):
            decoder.reset_streaming_state()


def warm_llm() -> None:
    """Carrega pesos e compila os kernels antes da primeira conversa."""
    global _llm_warmed, _llm_warmup_error
    try:
        with _pipeline_lock:
            load_llm().generate(
                [{"role": "user", "content": "Responda somente: pronto."}],
                max_tokens=8,
                temperature=0.0,
            )
            _llm_warmed = True
            print("[llm] Qwen local aquecido")
    except Exception as error:
        _llm_warmup_error = str(error)
        print(f"[llm] falha no aquecimento: {error}")


def warm_stt() -> None:
    """Carrega o Whisper e roda meio segundo de silêncio para compilar os kernels.

    Antes ele só carregava na primeira fala, que pagava o load inteiro.
    """
    global _stt_warmed
    tmp = OUTPUT_DIR / f"warm_{uuid.uuid4().hex}.wav"
    try:
        tmp.parent.mkdir(parents=True, exist_ok=True)
        sf.write(tmp, np.zeros(8000, dtype=np.float32), 16000)
        with _pipeline_lock:
            run_stt(str(tmp))
        _stt_warmed = True
        print("[stt] Whisper aquecido")
    except Exception as error:
        print(f"[stt] falha no aquecimento: {error}")
    finally:
        tmp.unlink(missing_ok=True)


def warm_local_models() -> None:
    # TTS tem lock próprio: aquece em paralelo com LLM + STT.
    threading.Thread(target=warm_tts_streaming, daemon=True).start()
    warm_llm()
    warm_stt()


def start_mcp() -> None:
    if MCP_CFG.get("enabled", True):
        MCP_HUB.start()


@app.on_event("startup")
def schedule_model_warmup() -> None:
    threading.Thread(target=warm_local_models, daemon=True).start()
    threading.Thread(target=start_mcp, daemon=True).start()


@app.on_event("shutdown")
def stop_mcp() -> None:
    MCP_HUB.stop()


class ChatMessage(BaseModel):
    role: str
    content: str


class ChatRequest(BaseModel):
    messages: list[ChatMessage] = Field(default_factory=list)
    model: str | None = None
    max_tokens: int | None = None
    temperature: float | None = None


class TTSRequest(BaseModel):
    text: str
    model: str | None = None
    speed: float = 1.0
    ref_audio: str | None = None
    ref_text: str | None = None
    voice: str | None = None


class ConversationStore:
    """Histórico em memória com compactação antes do limite da LLM."""

    def __init__(self):
        self.turns: list[dict] = []
        self.threshold = LLM.get("context_compaction_threshold", 28000)

    def add(self, user: str, assistant: str):
        self.turns.append({"role": "user", "content": user})
        self.turns.append({"role": "assistant", "content": assistant})
        self.compact()

    def compact(self):
        total = estimate_tokens(SYSTEM_PROMPT) + sum(
            estimate_tokens(t["content"]) for t in self.turns
        )
        while total > self.threshold and len(self.turns) > 4:
            dropped = self.turns.pop(0)
            dropped2 = self.turns.pop(0) if self.turns and self.turns[0]["role"] == "assistant" else None
            total = estimate_tokens(SYSTEM_PROMPT) + sum(
                estimate_tokens(t["content"]) for t in self.turns
            )
            print(f"[conversation] compactado: removida 1 troca (tokens agora ~{total})")

    def messages(self) -> list[dict]:
        msgs = [{"role": "system", "content": SYSTEM_PROMPT}]
        msgs.extend(self.turns)
        return msgs


store = ConversationStore()


def retrieve_context(messages: list[dict]) -> list[dict]:
    """RAG: busca nas notas locais usando a última fala do usuário."""
    if not RAG_CFG.get("enabled", True):
        return []
    query = next(
        (m.get("content", "") for m in reversed(messages) if m.get("role") == "user"),
        "",
    )
    try:
        return KNOWLEDGE.search(
            query,
            top_k=int(RAG_CFG.get("top_k", 3)),
            min_score=float(RAG_CFG.get("min_score", 0.0)),
        )
    except Exception as error:
        print(f"[rag] busca falhou: {error}")
        return []


def with_system_prompt(messages: list[dict], context: str = "") -> list[dict]:
    """Mantém o prompt local como primeira instrução, inclusive no endpoint /chat."""
    conversation = [
        message for message in messages if message.get("role") != "system"
    ]
    return [{"role": "system", "content": SYSTEM_PROMPT + context}, *conversation]


def chat_llm(
    messages: list[dict],
    model: str | None,
    max_tokens: int | None,
    temperature: float | None,
) -> dict:
    if model and model != LLM_MODEL:
        raise HTTPException(400, f"Modelo não disponível: {model}")
    started = time.perf_counter()
    hits = retrieve_context(messages)
    conversation = with_system_prompt(messages, format_context(hits))
    tools = MCP_HUB.tool_schemas() if MCP_CFG.get("enabled", True) else []
    max_steps = int(MCP_CFG.get("max_tool_steps", 4))
    tool_log: list[dict] = []
    usage = None
    reasoning = ""
    try:
        engine = load_llm()
        for step in range(max_steps + 1):
            result = engine.generate(
                conversation,
                max_tokens=max_tokens or LLM.get("max_tokens", 512),
                temperature=(
                    temperature
                    if temperature is not None
                    else LLM.get("temperature", 0.5)
                ),
                tools=tools or None,
            )
            usage = result["usage"]
            reasoning = result["reasoning"]
            content, calls = (
                parse_tool_calls(result["content"]) if tools else (result["content"], [])
            )
            if not calls:
                break
            if step == max_steps:
                content = content or "Parei: muitas chamadas de ferramenta seguidas."
                break
            conversation.append({
                "role": "assistant",
                "content": content,
                "tool_calls": [{"type": "function", "function": c} for c in calls],
            })
            for call in calls:
                print(f"[mcp] chamando {call['name']} {call['arguments']}")
                output = MCP_HUB.call(call["name"], call["arguments"])
                tool_log.append({**call, "result": output})
                conversation.append({"role": "tool", "name": call["name"], "content": output})
    except HTTPException:
        raise
    except Exception as error:
        raise HTTPException(500, f"Qwen local falhou: {error}")
    latency = time.perf_counter() - started
    return {
        "content": content,
        "reasoning": reasoning,
        "latency_s": round(latency, 3),
        "usage": usage,
        "sources": sorted({h["source"] for h in hits}),
        "tool_calls": tool_log,
    }


@app.get("/health")
def health():
    engine = _llm_engine or LocalLLMEngine(configured_llm_path())
    llm_ok = engine.available and _llm_warmup_error is None
    return {
        "status": "ok" if llm_ok else "degraded",
        "local": True,
        "llm": {
            "online": llm_ok,
            "base_url": "local://mlx-lm",
            "loaded": engine.loaded,
            "warmed": _llm_warmed,
            "warmup_error": _llm_warmup_error,
        },
        "stt": {"model": STT_CFG["model"], "loaded": _stt_model is not None, "warmed": _stt_warmed},
        "hub_offline": HF_OFFLINE,
        "tts": {
            "model": TTS_CFG["model"],
            "loaded": _tts_model is not None,
            "warmed": _tts_warmed,
            "warmup_error": _tts_warmup_error,
            "voice": TTS_CFG.get("voice"),
            "vibevoice_loaded": _vibevoice_model is not None,
        },
        "rag": {
            "enabled": RAG_CFG.get("enabled", True),
            "dir": str(KNOWLEDGE.root),
            "chunks": len(KNOWLEDGE.chunks),
        },
        "mcp": MCP_HUB.status(),
        "timestamp": time.time(),
    }


@app.get("/rag/search")
def rag_search(q: str, top_k: int = 5):
    return {"query": q, "hits": KNOWLEDGE.search(q, top_k=top_k, min_score=0.0)}


@app.post("/rag/reindex")
def rag_reindex():
    return KNOWLEDGE.reindex()


@app.get("/mcp")
def mcp_status():
    return {**MCP_HUB.status(), "tools": [t["function"]["name"] for t in MCP_HUB.tool_schemas()]}


@app.post("/mcp/reload")
def mcp_reload():
    with _pipeline_lock:
        MCP_HUB.stop()
        MCP_HUB.servers.clear()
        MCP_HUB.errors.clear()
        start_mcp()
    return mcp_status()


@app.get("/models")
def models():
    return {
        "llm": {
            "model": LLM_MODEL,
            "available": [LLM_MODEL] if configured_llm_path().exists() else [],
        },
        "stt": STT_CFG["model"],
        "tts": {
            "model": TTS_CFG["model"],
            "language": TTS_CFG.get("language", "pt-br"),
            "voice": TTS_CFG.get("voice"),
        },
    }


@app.get("/tts/voices")
def list_tts_voices():
    return {"default": default_tts_voice(), "voices": tts_voices()}


@app.post("/stt")
def stt(file: UploadFile = File(...)):
    tmp = OUTPUT_DIR / f"in_{uuid.uuid4().hex}.wav"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    with open(tmp, "wb") as f:
        shutil.copyfileobj(file.file, f)
    try:
        with _pipeline_lock:
            return run_stt(str(tmp))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"STT falhou: {e}")
    finally:
        tmp.unlink(missing_ok=True)


@app.post("/chat")
def chat(req: ChatRequest):
    try:
        with _pipeline_lock:
            return chat_llm(
                [m.model_dump() for m in req.messages] or store.messages(),
                req.model,
                req.max_tokens,
                req.temperature,
            )
    except HTTPException:
        raise


@app.post("/tts")
def tts(req: TTSRequest):
    model_id = req.model or TTS_CFG["model"]
    try:
        with _tts_lock:
            return run_tts(req.text, model_id, req.speed, req.ref_audio, req.ref_text)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"TTS falhou: {e}")


@app.post("/tts/stream")
def tts_stream(req: TTSRequest):
    if not normalize_tts_text(req.text):
        raise HTTPException(400, "Texto vazio para TTS")
    model_id = req.model or TTS_CFG["model"]
    voice = req.voice or None
    if voice is not None:
        known = {v["id"]: v for v in tts_voices()}
        if voice not in known:
            raise HTTPException(400, f"Voz desconhecida: {voice}")
        if not known[voice]["available"]:
            raise HTTPException(409, f"Voz {voice} não está no cache local")
    return StreamingResponse(
        stream_tts_audio(req.text, model_id, req.speed, req.ref_audio, req.ref_text, voice),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@app.post("/conversation")
def conversation(file: UploadFile = File(...), mode: str = "quality", speed: float = 1.0):
    tmp = OUTPUT_DIR / f"in_{uuid.uuid4().hex}.wav"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    with open(tmp, "wb") as f:
        shutil.copyfileobj(file.file, f)
    t0 = time.perf_counter()
    try:
        with _pipeline_lock:
            transcript = run_stt(str(tmp))
            user_text = transcript["text"].strip()
            if not user_text:
                raise HTTPException(422, "Nenhuma fala detectada no áudio")
            store.add(user_text, "")
            messages = store.messages()
            llm = chat_llm(messages, LLM_MODEL, None, None)
            store.turns[-1]["content"] = llm["content"]
        with _tts_lock:
            audio = run_tts(llm["content"], TTS_CFG["model"], speed)
        return {
            "transcript": user_text,
            "response": llm["content"],
            "reasoning": llm["reasoning"],
            "audio_path": audio["audio_path"],
            "audio_duration_s": audio["audio_duration_s"],
            "latency_s": round(time.perf_counter() - t0, 3),
            "llm_latency_s": llm["latency_s"],
            "tts_rtf": audio["rtf"],
            "stt_processing_s": transcript["processing_time"],
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Pipeline falhou: {e}")
    finally:
        tmp.unlink(missing_ok=True)


if __name__ == "__main__":
    uvicorn.run(app, host=CONFIG["server"]["host"], port=CONFIG["server"]["port"])
