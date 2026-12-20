"""DevForge v4 - Vision con LLM (adios 'ClaseN').

Primer modulo de la v4: analiza la imagen de un diagrama UML con un modelo
con vision real y devuelve el texto y, si puede, el JSON estructurado.

Cadena de vision (usa las claves que ya estan en el .env):
    1) Groq   - meta-llama/llama-4-scout-17b-16e-instruct  (si hay GROQ_API_KEY)
    2) Gemini - gemini-2.0-flash                            (si hay GEMINI_API_KEY)

Endpoint listo para probar INDEPENDIENTE del servicio actual de ai-vision:
    POST /api/v1/ia/vision/reconocer   (multipart, campo 'imagen')

Registro en main.py (2 lineas, junto a los demas include_router):
    from app.ia.vision_ia import router as router_vision
    app.include_router(router_vision, prefix="/api/v1")

Para conectarlo al 'reconocer' actual de ai-vision (el que hoy responde el
placeholder ClaseN), su servicio puede llamar directamente a:
    texto = await analizar_imagen(bytes_imagen, mime, consigna)
    diagrama = extraer_json(texto)
"""
import base64
import json
import logging
import os
import re
from typing import Optional

import httpx
from fastapi import APIRouter, File, Form, HTTPException, UploadFile

from app.ia.llm_provider import IAIndisponibleError

logger = logging.getLogger("devforge")

router = APIRouter(prefix="/ia/vision", tags=["IA-vision"])

TIMEOUT_HTTP = httpx.Timeout(15.0, read=120.0)
MAX_BYTES = 10 * 1024 * 1024
MIME_PERMITIDOS = {"image/png", "image/jpeg", "image/jpg", "image/webp", "image/gif"}

VISION_GROQ_MODELO_DEFECTO = "meta-llama/llama-4-scout-17b-16e-instruct"
VISION_GEMINI_MODELO_DEFECTO = "gemini-2.0-flash"

CONSIGNA_BASE = (
    "Analiza la imagen de un diagrama UML de clases. Devuelve EXCLUSIVAMENTE un JSON "
    "valido (sin explicaciones, sin bloques de codigo) con esta forma exacta: "
    '{"clases": [{"nombre": "...", "atributos": ["..."], "metodos": ["..."]}], '
    '"relaciones": [{"tipo": "asociacion|herencia|agregacion|composicion|dependencia|'
    'realizacion", "origen": "NombreClase", "destino": "NombreClase", '
    '"multiplicidad_origen": "...", "multiplicidad_destino": "..."}]}. '
    "Si la imagen no contiene un diagrama UML, devuelve "
    '{"clases": [], "relaciones": []}.'
)


def _limpiar(valor) -> str:
    if valor is None:
        return ""
    return str(valor).strip().strip("'\"").strip()


def _cliente() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=TIMEOUT_HTTP)


def _clave_groq() -> str:
    clave = _limpiar(os.getenv("GROQ_API_KEY"))
    if not clave:
        if "groq" in _limpiar(os.getenv("OPENAI_SERVER_URL")).lower():
            clave = _limpiar(os.getenv("OPENAI_API_KEY"))
    return clave


async def _vision_groq(imagen_b64: str, mime: str, consigna: str, clave: str) -> str:
    """Vision via Groq (API compatible con OpenAI, contenido multimodal)."""
    modelo = (
        _limpiar(os.getenv("GROQ_VISION_MODEL"))
        or _limpiar(os.getenv("VISION_MODEL"))
        or VISION_GROQ_MODELO_DEFECTO
    )
    base = _limpiar(os.getenv("GROQ_SERVER_URL")) or "https://api.groq.com/openai/v1"
    carga = {
        "model": modelo,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": consigna},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{imagen_b64}"},
                    },
                ],
            }
        ],
        "temperature": 0.1,
        "max_tokens": 2048,
    }
    try:
        async with _cliente() as cliente:
            respuesta = await cliente.post(
                f"{base}/chat/completions",
                json=carga,
                headers={"Authorization": f"Bearer {clave}"},
            )
    except httpx.TimeoutException as error:
        raise IAIndisponibleError(f"groq-vision ({modelo}): timeout") from error
    except httpx.HTTPError as error:
        raise IAIndisponibleError(
            f"groq-vision: sin conexion ({type(error).__name__})"
        ) from error

    if respuesta.status_code in (401, 403):
        raise IAIndisponibleError("groq-vision: clave rechazada (revise GROQ_API_KEY)")
    if respuesta.status_code == 404:
        raise IAIndisponibleError(
            f"groq-vision: el modelo '{modelo}' no existe (HTTP 404). "
            "Defina GROQ_VISION_MODEL en el .env con un modelo con vision"
        )
    if respuesta.status_code == 429:
        raise IAIndisponibleError("groq-vision: limite de peticiones (HTTP 429)")
    if respuesta.status_code >= 400:
        raise IAIndisponibleError(
            f"groq-vision: error HTTP {respuesta.status_code}: {respuesta.text[:200]}"
        )
    try:
        return respuesta.json()["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, ValueError) as error:
        raise IAIndisponibleError("groq-vision: respuesta con formato inesperado") from error


async def _vision_gemini(imagen_b64: str, mime: str, consigna: str, clave: str) -> str:
    """Vision via Gemini (REST generateContent con inline_data)."""
    modelo = _limpiar(os.getenv("GEMINI_VISION_MODEL")) or VISION_GEMINI_MODELO_DEFECTO
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent"
    carga = {
        "contents": [
            {
                "parts": [
                    {"text": consigna},
                    {"inline_data": {"mime_type": mime, "data": imagen_b64}},
                ]
            }
        ]
    }
    try:
        async with _cliente() as cliente:
            respuesta = await cliente.post(
                url, json=carga, headers={"x-goog-api-key": clave}
            )
    except httpx.TimeoutException as error:
        raise IAIndisponibleError(f"gemini-vision ({modelo}): timeout") from error
    except httpx.HTTPError as error:
        raise IAIndisponibleError(
            f"gemini-vision: sin conexion ({type(error).__name__})"
        ) from error

    if respuesta.status_code in (401, 403):
        raise IAIndisponibleError("gemini-vision: clave rechazada (revise GEMINI_API_KEY)")
    if respuesta.status_code == 404:
        raise IAIndisponibleError(
            f"gemini-vision: el modelo '{modelo}' no existe (HTTP 404). "
            "Defina GEMINI_VISION_MODEL en el .env"
        )
    if respuesta.status_code == 429:
        raise IAIndisponibleError("gemini-vision: limite de peticiones (HTTP 429)")
    if respuesta.status_code >= 400:
        raise IAIndisponibleError(
            f"gemini-vision: error HTTP {respuesta.status_code}: {respuesta.text[:200]}"
        )
    try:
        partes = respuesta.json()["candidates"][0]["content"]["parts"]
        texto = "".join(parte.get("text", "") for parte in partes)
    except (KeyError, IndexError, ValueError) as error:
        raise IAIndisponibleError(
            "gemini-vision: respuesta vacia o bloqueada por seguridad"
        ) from error
    return texto


async def analizar_imagen(imagen: bytes, mime: str = "image/png", consigna: str = "") -> str:
    """Devuelve el texto del modelo de vision (prueba Groq y luego Gemini)."""
    if not imagen:
        raise ValueError("La imagen esta vacia")

    consigna_final = CONSIGNA_BASE
    if (consigna or "").strip():
        consigna_final += f"\nIndicacion adicional del usuario: {consigna.strip()}"

    imagen_b64 = base64.b64encode(imagen).decode("ascii")
    clave_groq = _clave_groq()
    clave_gemini = _limpiar(os.getenv("GEMINI_API_KEY"))

    if not clave_groq and not clave_gemini:
        raise IAIndisponibleError(
            "Vision no configurada: defina GROQ_API_KEY (modelo con vision) "
            "o GEMINI_API_KEY en el .env"
        )

    intentos = []

    async def _intentar(nombre, funcion, clave) -> Optional[str]:
        try:
            logger.info("IA-vision: intentando con '%s'", nombre)
            return await funcion(imagen_b64, mime, consigna_final, clave)
        except IAIndisponibleError as error:
            intentos.append(f"{nombre}: {error}")
            logger.warning("IA-vision: '%s' fallo: %s", nombre, error)
            return None

    if clave_groq:
        texto = await _intentar("groq", _vision_groq, clave_groq)
        if texto:
            return texto
    if clave_gemini:
        texto = await _intentar("gemini", _vision_gemini, clave_gemini)
        if texto:
            return texto

    raise IAIndisponibleError(
        "Ningun modelo de vision pudo analizar la imagen. "
        f"Intentos: [{'; '.join(intentos)}]"
    )


def extraer_json(texto: str) -> Optional[dict]:
    """Saca el primer JSON valido del texto (tolera ```json ... ``` y texto extra)."""
    if not texto:
        return None
    limpio = texto.strip()
    cercado = re.search(r"```(?:json)?\s*(.*?)```", limpio, re.DOTALL)
    if cercado:
        limpio = cercado.group(1).strip()
    inicio = limpio.find("{")
    fin = limpio.rfind("}")
    if inicio == -1 or fin == -1 or fin <= inicio:
        return None
    try:
        datos = json.loads(limpio[inicio:fin + 1])
    except ValueError:
        return None
    return datos if isinstance(datos, dict) else None


@router.post("/reconocer")
async def reconocer_imagen(
    imagen: UploadFile = File(...),
    consigna: str = Form(default=""),
):
    """Reconoce clases y relaciones en la imagen de un diagrama UML (v4)."""
    mime = (imagen.content_type or "").lower()
    if mime not in MIME_PERMITIDOS:
        raise HTTPException(
            status_code=415,
            detail=(
                f"Tipo de archivo no soportado ({mime or 'desconocido'}). "
                "Use PNG, JPEG, WEBP o GIF."
            ),
        )
    contenido = await imagen.read()
    if not contenido:
        raise HTTPException(status_code=400, detail="La imagen esta vacia")
    if len(contenido) > MAX_BYTES:
        raise HTTPException(status_code=413, detail="La imagen supera el limite de 10 MB")

    texto = await analizar_imagen(contenido, mime, consigna or "")
    return {"texto": texto, "diagrama": extraer_json(texto)}
