"""DevForge v4 — Vision con LLM (adios 'ClaseN').

v4.3 — PROVEEDOR DE VISION AUTO-REPARABLE:
Groq RETIRO el modelo meta-llama/llama-4-scout-17b-16e-instruct
(17-jul-2026, tiers free/developer) y a dic-2026 su catalogo ya no lista
modelos de vision estables: con el modelo fijo la llamada devolvia
HTTP 404 y la vision quedaba muerta aunque la clave fuera valida.
Ahora la vision:
  1) Prueba GROQ_MODEL_VISION si el .env lo define;
  2) AUTO-DESCUBRE modelos multimodales con GET {base}/models usando la
     misma clave y filtra por patrones de vision (llama-4, scout,
     maverick, vision, -vl, gemma-3, pixtral, qwen-vl...);
  3) CACHÉA el primer modelo que responde (TTL 10 min) para no repetir
     el descubrimiento en cada imagen;
  4) Si NINGUN modelo de Groq acepta imagenes, el error lista los
     modelos disponibles de la cuenta y sugiere la solucion real:
     GEMINI_API_KEY (gemini-2.0-flash si o si tiene vision) o
     OPENAI_COMPAT_MODEL_VISION (un endpoint OpenAI-compatible propio).

Cadena de fuentes de vision (usa las claves que ya estan en el .env):
    1) Groq          - GROQ_API_KEY (+ GROQ_MODEL_VISION opcional)
    2) Gemini        - GEMINI_API_KEY (+ GEMINI_MODEL_VISION opcional)
    3) Estilo Ciclo 1- AI_API_KEY + AI_BASE_URL + AI_MODEL_VISION
       (OpenAI-compat generico: Groq, OpenRouter, ModelScope... se
       intenta SIEMPRE que la clave y el modelo de vision existan,
       sin exigir que apunte a Groq)
    4) OpenAI-compat - OPENAI_COMPAT_API_KEY + OPENAI_COMPAT_BASE_URL
       + OPENAI_COMPAT_MODEL_VISION (el mismo canal del chat de texto,
       con un modelo multimodal definido aparte)

Variables del .env reconocidas (todas opcionales salvo una clave):
    GROQ_API_KEY                = gsk_...
    GROQ_MODEL_VISION           = (vacio: auto-descubre con GET /models)
    GROQ_BASE_URL               = https://api.groq.com/openai/v1
    GEMINI_API_KEY              = AIza...
    GEMINI_MODEL_VISION         = gemini-2.0-flash
    AI_PROVIDER                 = groq    (estilo Ciclo 1)
    AI_API_KEY                  = gsk_... (estilo Ciclo 1)
    AI_BASE_URL                 = https://api.groq.com/openai/v1
    AI_MODEL_VISION             = modelo con vision (Ciclo 1)
    OPENAI_COMPAT_BASE_URL      = https://api-inference.modelscope.ai/v1
    OPENAI_COMPAT_API_KEY       = ms-...
    OPENAI_COMPAT_MODEL_VISION  = modelo multimodal del endpoint

Claves y modelos ya NO se leen con os.getenv(): se leen PRIMERO de
app.config.settings (el .env que carga pydantic-settings NO se exporta
al entorno del proceso) y SOLO como plan B del entorno (os.getenv).

Endpoint listo para probar INDEPENDIENTE del servicio actual de ai-vision:
    POST /api/v1/ia/vision/reconocer   (multipart, campo 'imagen')

Para conectarlo al 'reconocer' actual de ai-vision, su servicio llama a:
    texto = await analizar_imagen(bytes_imagen, mime, consigna)
    diagrama = extraer_json(texto)
"""
import asyncio
import base64
import json
import logging
import os
import re
import time
from typing import Optional

import httpx
from fastapi import APIRouter, File, Form, HTTPException, UploadFile

from app.config import settings
from app.ia.llm_provider import IAIndisponibleError

logger = logging.getLogger("devforge")

router = APIRouter(prefix="/ia/vision", tags=["IA-vision"])

TIMEOUT_HTTP = httpx.Timeout(15.0, read=120.0)
TIMEOUT_MODELS = httpx.Timeout(10.0)
MAX_BYTES = 10 * 1024 * 1024
MIME_PERMITIDOS = {"image/png", "image/jpeg", "image/jpg", "image/webp", "image/gif"}

# ------------------------------------------------------------------
# Candidatos de vision
# ------------------------------------------------------------------
# Patrones de id que sugieren un modelo multimodal (para el
# auto-descubrimiento con GET /models).
PATRONES_VISION = (
    "llama-4",
    "scout",
    "maverick",
    "vision",
    "-vl",
    "vl-",
    "gemma-3",
    "pixtral",
    "qwen-vl",
    "qwen2-vl",
    "qwen2.5-vl",
    "qwen3-vl",
    "vlm",
    "multimodal",
    "minicpm",
    "llava",
)

# Modelos de Groq con vision conocidos (ya retirados o vigentes): se
# prueban al final SOLO si el descubrimiento no encontro nada.
GROQ_MODELOS_HISTORICOS = [
    "meta-llama/llama-4-scout-17b-16e-instruct",
    "meta-llama/llama-4-maverick-17b-128e-instruct",
    "gemma-3-27b-it",
]

# Gemini: el default con vision vigente y dos respaldos si aquel fuera
# retirado en el futuro (mismo esquema auto-reparable que Groq).
GEMINI_MODELOS_RESPALDO = [
    "gemini-2.0-flash",
    "gemini-2.5-flash",
    "gemini-1.5-flash",
]

# Cache del modelo que respondio: { fuente: (modelo, expira_ts) }
_CACHE_MODELO: dict[str, tuple[str, float]] = {}
CACHE_TTL_SEG = 600.0  # 10 minutos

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


# ======================================================================
# Lectura de variables (settings → entorno del proceso)
# ======================================================================
def _limpiar(valor) -> str:
    if valor is None:
        return ""
    return str(valor).strip().strip("'\"").strip()


def _valor(nombre: str) -> str:
    """
    Lee una variable de configuracion de vision/voz:
      1) app.config.settings — el .env que carga pydantic-settings (LA fuente
         real del backend; os.getenv NO ve estas variables);
      2) el entorno del proceso (os.getenv) — por si alguien exporta la
         variable a mano o la define al lanzar uvicorn.
    """
    try:
        de_settings = _limpiar(getattr(settings, nombre, None))
    except Exception:  # pragma: no cover — defensa (settings aun no cargado)
        de_settings = ""
    return de_settings or _limpiar(os.getenv(nombre))


def _cache_get(fuente: str) -> str:
    modelo, expira = _CACHE_MODELO.get(fuente, ("", 0.0))
    if modelo and time.monotonic() < expira:
        return modelo
    return ""


def _cache_set(fuente: str, modelo: str) -> None:
    _CACHE_MODELO[fuente] = (modelo, time.monotonic() + CACHE_TTL_SEG)


def _es_candidato_vision(model_id: str) -> bool:
    texto = (model_id or "").lower()
    return any(patron in texto for patron in PATRONES_VISION)


# ======================================================================
# Auto-descubrimiento de modelos (GET /models — OpenAI-compatible)
# ======================================================================
async def _modelos_disponibles(clave: str, base: str) -> list[str]:
    """Ids de modelos que la clave puede usar (lista vacia si falla)."""
    base = base.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_MODELS) as cliente:
            respuesta = await cliente.get(
                f"{base}/models",
                headers={"Authorization": f"Bearer {clave}"},
            )
        if respuesta.status_code != 200:
            return []
        datos = respuesta.json().get("data", [])
        return [
            str(item.get("id") or "")
            for item in datos
            if isinstance(item, dict) and item.get("id")
        ]
    except Exception:  # noqa: BLE001 — el descubrimiento nunca debe romper
        return []


def _orden_candidatos(preferido: str, descubiertos: list[str]) -> list[str]:
    """
    Orden de intento para una fuente OpenAI-compatible:
      1) el modelo cacheado de un intento previo exitoso;
      2) el definido en el .env (GROQ_MODEL_VISION / AI_MODEL_VISION / ...);
      3) los descubiertos con GET /models que parecen multimodales;
      4) los historicos conocidos (por si el catálogo no lista el campo).
    """
    cacheado = _cache_get("orden")
    candidatos: list[str] = []
    for modelo in (cacheado, preferido):
        if modelo and modelo not in candidatos:
            candidatos.append(modelo)
    for modelo in descubiertos:
        if _es_candidato_vision(modelo) and modelo not in candidatos:
            candidatos.append(modelo)
    for modelo in GROQ_MODELOS_HISTORICOS:
        if modelo not in candidatos:
            candidatos.append(modelo)
    return candidatos


class _ModeloSinVision(IAIndisponibleError):
    """El modelo no existe (404) o rechaza imagenes: probar el siguiente."""


def _parece_rechazo_de_imagen(texto: str) -> bool:
    """HTTP 400 del proveedor cuando el modelo no soporta imagenes."""
    texto = (texto or "").lower()
    claves = (
        "image",
        "vision",
        "multimodal",
        "does not support",
        "not supported",
        "imagen",
        "no soporta",
    )
    return any(clave in texto for clave in claves)


# ======================================================================
# Proveedores
# ======================================================================
def _cliente() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=TIMEOUT_HTTP)


async def _vision_openai_compat(
    nombre: str,
    clave: str,
    base: str,
    modelo: str,
    imagen_b64: str,
    mime: str,
    consigna: str,
) -> str:
    """Vision via endpoint OpenAI-compatible (Groq, OpenRouter, etc.)."""
    base = base.rstrip("/")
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
        raise IAIndisponibleError(f"{nombre}-vision ({modelo}): timeout") from error
    except httpx.HTTPError as error:
        raise IAIndisponibleError(
            f"{nombre}-vision: sin conexion ({type(error).__name__})"
        ) from error

    if respuesta.status_code in (401, 403):
        raise IAIndisponibleError(
            f"{nombre}-vision: clave rechazada (HTTP 401/403). Revise la API "
            "key en el .env (debe ser una clave REAL, no el texto de ejemplo)"
        )
    if respuesta.status_code == 404:
        raise _ModeloSinVision(
            f"{nombre}-vision: el modelo '{modelo}' no existe (HTTP 404)"
        )
    if respuesta.status_code == 400 and _parece_rechazo_de_imagen(
        respuesta.text[:400]
    ):
        raise _ModeloSinVision(
            f"{nombre}-vision: el modelo '{modelo}' no acepta imagenes (HTTP 400)"
        )
    if respuesta.status_code == 429:
        raise IAIndisponibleError(f"{nombre}-vision: limite de peticiones (HTTP 429)")
    if respuesta.status_code >= 400:
        raise IAIndisponibleError(
            f"{nombre}-vision: error HTTP {respuesta.status_code}: "
            f"{respuesta.text[:200]}"
        )
    try:
        return respuesta.json()["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, ValueError) as error:
        raise IAIndisponibleError(
            f"{nombre}-vision: respuesta con formato inesperado"
        ) from error


async def _vision_groq(
    imagen_b64: str, mime: str, consigna: str, clave: str
) -> str:
    """
    Vision via Groq con lista auto-reparable de modelos: prueba los
    candidatos en orden hasta que uno acepte la imagen; cachea el ganador.
    """
    base = _base_groq()
    preferido = (
        _valor("GROQ_VISION_MODEL")
        or _valor("VISION_MODEL")
        or _valor("GROQ_MODEL_VISION")
    )
    cacheado = _cache_get("groq")
    descubiertos = await _modelos_disponibles(clave, base)

    candidatos: list[str] = []
    for modelo in (cacheado, preferido):
        if modelo and modelo not in candidatos:
            candidatos.append(modelo)
    for modelo in descubiertos:
        if _es_candidato_vision(modelo) and modelo not in candidatos:
            candidatos.append(modelo)
    for modelo in GROQ_MODELOS_HISTORICOS:
        if modelo not in candidatos:
            candidatos.append(modelo)

    probados: list[str] = []
    ultimo_error_404 = ""
    for modelo in candidatos:
        try:
            texto = await _vision_openai_compat(
                "groq", clave, base, modelo, imagen_b64, mime, consigna
            )
        except _ModeloSinVision as error:
            probados.append(modelo)
            ultimo_error_404 = str(error)
            logger.info("IA-vision: Groq '%s' sin vision, probando el siguiente", modelo)
            continue
        # Ganador: se cachea para no repetir el descubrimiento.
        _cache_set("groq", modelo)
        logger.info("IA-vision: Groq modelo de vision activo: %s", modelo)
        return texto

    disponibles_txt = ", ".join(descubiertos[:12]) or "(no se pudo listar)"
    raise IAIndisponibleError(
        "groq-vision: su cuenta NO tiene ningun modelo de vision disponible "
        f"(probados: {', '.join(probados)}; ultimo error: {ultimo_error_404}). "
        "Soluciones: (a) defina GROQ_MODEL_VISION en el .env con un modelo "
        "multimodal vigente de su cuenta; (b) agregue GEMINI_API_KEY "
        "(gemini-2.0-flash tiene vision); (c) defina "
        "OPENAI_COMPAT_MODEL_VISION con un modelo multimodal de su endpoint "
        f"OpenAI-compatible. Modelos disponibles en su cuenta: {disponibles_txt}"
    )


def _base_groq() -> str:
    return _valor("GROQ_BASE_URL") or _valor("AI_BASE_URL") or "https://api.groq.com/openai/v1"


async def _vision_gemini(
    imagen_b64: str, mime: str, consigna: str, clave: str
) -> str:
    """Vision via Gemini (REST generateContent con inline_data), con respaldos."""
    candidatos: list[str] = []
    for modelo in (
        _cache_get("gemini"),
        _valor("GEMINI_MODEL_VISION") or _valor("GEMINI_VISION_MODEL"),
    ):
        if modelo and modelo not in candidatos:
            candidatos.append(modelo)
    for modelo in GEMINI_MODELOS_RESPALDO:
        if modelo not in candidatos:
            candidatos.append(modelo)

    probados: list[str] = []
    for modelo in candidatos:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{modelo}:generateContent"
        )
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
            raise IAIndisponibleError(
                f"gemini-vision ({modelo}): timeout"
            ) from error
        except httpx.HTTPError as error:
            raise IAIndisponibleError(
                f"gemini-vision: sin conexion ({type(error).__name__})"
            ) from error

        if respuesta.status_code == 404:
            probados.append(modelo)
            continue
        if respuesta.status_code in (401, 403):
            raise IAIndisponibleError(
                "gemini-vision: clave rechazada (revise GEMINI_API_KEY)"
            )
        if respuesta.status_code == 429:
            raise IAIndisponibleError(
                "gemini-vision: limite de peticiones (HTTP 429)"
            )
        if respuesta.status_code >= 400:
            raise IAIndisponibleError(
                f"gemini-vision: error HTTP {respuesta.status_code}: "
                f"{respuesta.text[:200]}"
            )
        try:
            partes = respuesta.json()["candidates"][0]["content"]["parts"]
            texto = "".join(parte.get("text", "") for parte in partes)
        except (KeyError, IndexError, ValueError) as error:
            raise IAIndisponibleError(
                "gemini-vision: respuesta vacia o bloqueada por seguridad"
            ) from error
        _cache_set("gemini", modelo)
        return texto

    raise _ModeloSinVision(
        "gemini-vision: ningun modelo respondio (probados: "
        f"{', '.join(probados)}). Defina GEMINI_MODEL_VISION en el .env"
    )


# ======================================================================
# Orquestador de fuentes
# ======================================================================
def _fuentes_vision() -> list[dict]:
    """
    Fuentes de vision disponibles en orden de intento. Cada fuente trae
    su funcion y sus parametros ya resueltos (la fuente que aporta la
    CLAVE aporta tambien su BASE y su MODELO).
    """
    fuentes: list[dict] = []

    clave_groq = _valor("GROQ_API_KEY")
    if clave_groq:
        fuentes.append({"nombre": "groq", "clave": clave_groq})

    clave_gemini = _valor("GEMINI_API_KEY")
    if clave_gemini:
        fuentes.append({"nombre": "gemini", "clave": clave_gemini})

    # Estilo Ciclo 1: AI_API_KEY + AI_BASE_URL + AI_MODEL_VISION.
    # v4.3: OpenAI-compat GENERICO (Groq, OpenRouter, ModelScope...); se
    # intenta siempre que existan clave y modelo de vision.
    clave_ai = _valor("AI_API_KEY")
    modelo_ai = _valor("AI_MODEL_VISION")
    if clave_ai and modelo_ai:
        base_ai = _valor("AI_BASE_URL") or "https://api.groq.com/openai/v1"
        fuentes.append(
            {
                "nombre": "ciclo1",
                "clave": clave_ai,
                "base": base_ai,
                "modelo": modelo_ai,
            }
        )

    # OpenAI-compat del chat de texto (ModelScope u otro), con modelo de
    # vision definido aparte (OPENAI_COMPAT_MODEL_VISION).
    clave_oc = _valor("OPENAI_COMPAT_API_KEY")
    modelo_oc = _valor("OPENAI_COMPAT_MODEL_VISION")
    if clave_oc and modelo_oc:
        base_oc = _valor("OPENAI_COMPAT_BASE_URL") or (
            "https://api-inference.modelscope.ai/v1"
        )
        fuentes.append(
            {
                "nombre": "openai_compat",
                "clave": clave_oc,
                "base": base_oc,
                "modelo": modelo_oc,
            }
        )

    return fuentes


async def analizar_imagen(imagen: bytes, mime: str = "image/png", consigna: str = "") -> str:
    """Devuelve el texto del modelo de vision (prueba todas las fuentes)."""
    if not imagen:
        raise ValueError("La imagen esta vacia")

    consigna_final = CONSIGNA_BASE
    if (consigna or "").strip():
        consigna_final += f"\nIndicacion adicional del usuario: {consigna.strip()}"

    imagen_b64 = base64.b64encode(imagen).decode("ascii")

    fuentes = _fuentes_vision()
    if not fuentes:
        raise IAIndisponibleError(
            "Vision no configurada: defina GROQ_API_KEY o GEMINI_API_KEY en "
            "el .env — o el estilo del Ciclo 1 con AI_API_KEY + "
            "AI_BASE_URL + AI_MODEL_VISION, o OPENAI_COMPAT_API_KEY + "
            "OPENAI_COMPAT_MODEL_VISION"
        )

    intentos: list[str] = []

    async def _intentar(nombre: str, funcion, *args) -> Optional[str]:
        try:
            logger.info("IA-vision: intentando con '%s'", nombre)
            return await funcion(imagen_b64, mime, consigna_final, *args)
        except IAIndisponibleError as error:
            intentos.append(f"{nombre}: {error}")
            logger.warning("IA-vision: '%s' fallo: %s", nombre, error)
            return None

    for fuente in fuentes:
        if fuente["nombre"] == "groq":
            texto = await _intentar("groq", _vision_groq, fuente["clave"])
        elif fuente["nombre"] == "gemini":
            texto = await _intentar("gemini", _vision_gemini, fuente["clave"])
        else:
            texto = await _intentar(
                fuente["nombre"],
                _vision_openai_compat,
                fuente["nombre"],
                fuente["clave"],
                fuente["base"],
                fuente["modelo"],
            )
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
