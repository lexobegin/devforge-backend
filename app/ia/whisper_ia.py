"""DevForge v4 - Transcripcion de audio a texto (Whisper) y su endpoint.

Cierra el item 'Whisper' de la v3. Usa la API de audio de Groq
(https://api.groq.com/openai/v1/audio/transcriptions) con whisper-large-v3-turbo.

v4.2 — CORRECCION: las claves ya NO se leen con os.getenv() como fuente
principal. El backend carga el .env con pydantic-settings (app.config),
que NO exporta las variables al entorno del proceso: con os.getenv() la
voz decia "Whisper no configurado" aunque GROQ_API_KEY estuviera en el
.env. Ahora se lee PRIMERO de app.config.settings y SOLO como plan B del
entorno del proceso, mas el estilo Ciclo 1 (AI_API_KEY) como tercera
opcion.

Variables del .env reconocidas:
    WHISPER_API_KEY    = gsk_...  (opcional: si falta usa GROQ_API_KEY)
    WHISPER_SERVER_URL = https://api.groq.com/openai/v1/audio/transcriptions (opcional)
    WHISPER_MODEL      = whisper-large-v3-turbo
    GROQ_API_KEY       = gsk_...  (requisito en la practica: vision y voz)
    AI_API_KEY         = gsk_...  (estilo Ciclo 1, ultima opcion)

Registro en main.py (2 lineas, junto a los demas include_router):
    from app.ia.whisper_ia import router as router_whisper
    app.include_router(router_whisper, prefix="/api/v1")

Endpoint resultante:  POST /api/v1/ia/transcribir   (multipart, campo 'audio')
"""
import logging
import os

import httpx
from fastapi import APIRouter, File, HTTPException, UploadFile

from app.config import settings
from app.ia.llm_provider import IAIndisponibleError

logger = logging.getLogger("devforge")

router = APIRouter(prefix="/ia", tags=["IA-audio"])

URL_POR_DEFECTO = "https://api.groq.com/openai/v1/audio/transcriptions"
MODELO_POR_DEFECTO = "whisper-large-v3-turbo"
MAX_BYTES = 25 * 1024 * 1024  # limite de la API de Groq
TIMEOUT_HTTP = httpx.Timeout(15.0, read=180.0)  # audios largos tardan mas


def _limpiar(valor) -> str:
    if valor is None:
        return ""
    return str(valor).strip().strip("'\"").strip()


def _valor(nombre: str) -> str:
    """
    Lee una variable de configuracion:
      1) app.config.settings — el .env que carga pydantic-settings;
      2) el entorno del proceso (os.getenv), por si fue exportada a mano.
    """
    try:
        de_settings = _limpiar(getattr(settings, nombre, None))
    except Exception:  # pragma: no cover — defensa
        de_settings = ""
    return de_settings or _limpiar(os.getenv(nombre))


def _cliente() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=TIMEOUT_HTTP)


def _config_whisper():
    # 1) variables propias de Whisper (settings → entorno)
    clave = _valor("WHISPER_API_KEY") or _valor("GROQ_API_KEY")
    # 2) estilo Ciclo 1: AI_API_KEY cuando apunta a Groq
    if not clave:
        clave_ai = _valor("AI_API_KEY")
        if clave_ai and (
            _valor("AI_PROVIDER").lower() == "groq"
            or "groq" in _valor("AI_BASE_URL").lower()
            or clave_ai.lower().startswith("gsk_")
        ):
            clave = clave_ai
    # 3) clave "generica" del entorno que apunte a Groq (plan B historico)
    if not clave and "groq" in _valor("OPENAI_SERVER_URL").lower():
        clave = _valor("OPENAI_API_KEY")
    url = _valor("WHISPER_SERVER_URL") or URL_POR_DEFECTO
    modelo = _valor("WHISPER_MODEL") or MODELO_POR_DEFECTO
    return url, clave, modelo


@router.post("/transcribir")
async def transcribir_audio(audio: UploadFile = File(...)):
    """Transcribe un archivo de audio (mp3, wav, m4a, webm, ogg...) a texto."""
    url, clave, modelo = _config_whisper()
    if not clave:
        raise IAIndisponibleError(
            "Whisper no configurado: defina WHISPER_API_KEY (o GROQ_API_KEY) "
            "en el .env — o el estilo del Ciclo 1 con AI_PROVIDER=groq + AI_API_KEY"
        )

    contenido = await audio.read()
    if not contenido:
        raise HTTPException(status_code=400, detail="El archivo de audio esta vacio")
    if len(contenido) > MAX_BYTES:
        raise HTTPException(status_code=413, detail="El audio supera el limite de 25 MB")

    archivos = {
        "file": (
            audio.filename or "audio.webm",
            contenido,
            audio.content_type or "application/octet-stream",
        )
    }
    datos = {"model": modelo, "response_format": "json"}

    logger.info(
        "IA-audio: transcribiendo '%s' (%d bytes) con '%s'",
        audio.filename,
        len(contenido),
        modelo,
    )
    try:
        async with _cliente() as cliente:
            respuesta = await cliente.post(
                url,
                headers={"Authorization": f"Bearer {clave}"},
                files=archivos,
                data=datos,
            )
    except httpx.TimeoutException as error:
        raise IAIndisponibleError("Whisper: timeout transcribiendo el audio") from error
    except httpx.HTTPError as error:
        raise IAIndisponibleError(
            f"Whisper: sin conexion con {url} ({type(error).__name__})"
        ) from error

    if respuesta.status_code in (401, 403):
        raise IAIndisponibleError(
            f"Whisper: clave rechazada (HTTP {respuesta.status_code}). "
            "Revise WHISPER_API_KEY / GROQ_API_KEY en el .env (clave REAL de "
            "console.groq.com, no el texto de ejemplo 'gsk_...')"
        )
    if respuesta.status_code == 429:
        raise IAIndisponibleError(
            "Whisper: limite de peticiones (HTTP 429), reintente en unos segundos"
        )
    if respuesta.status_code >= 400:
        raise IAIndisponibleError(
            f"Whisper: error HTTP {respuesta.status_code}: {respuesta.text[:200]}"
        )

    try:
        texto = respuesta.json()["text"]
    except (KeyError, ValueError) as error:
        raise IAIndisponibleError("Whisper: respuesta con formato inesperado") from error

    logger.info("IA-audio: transcripcion lista (%d caracteres)", len(texto or ""))
    return {"texto": texto or ""}
