"""DevForge v4 - Proveedores de IA compatibles con la API de OpenAI.

ModelScope y Groq exponen el mismo formato de /chat/completions que OpenAI,
asi que un mismo cliente sirve para las dos. Este modulo arma proveedores a
partir del .env sin tocar el resto del codigo, y entiende TRES estilos de
nombres de variables:

  1) Prefijos claros (recomendado):     MODELSCOPE_API_KEY / GROQ_API_KEY
  2) Estilo documentacion ModelScope:   OPENAI_SERVER_URL + OPENAI_API_KEY + OPENAI_MODEL
  3) Estilo que ya leia el backend v3:  OPENAI_COMPAT_BASE_URL + OPENAI_COMPAT_API_KEY

Cada proveedor expone la misma interfaz que los de la cadena actual:
  .nombre  /  .esta_configurado()  /  .generar_chat(mensajes)
"""
import logging
import os
from typing import List, Optional

import httpx

from app.ia.llm_provider import IAIndisponibleError

logger = logging.getLogger("devforge")

# connect/pool/escritura = 15 s; lectura = 90 s para dejar pensar al modelo
TIMEOUT_HTTP = httpx.Timeout(15.0, read=90.0)

VALORES_POR_DEFECTO = {
    "modelscope": {
        "base_url": "https://api-inference.modelscope.ai/v1",
        "modelo": "Qwen/Qwen4-35B-A3B",
    },
    "groq": {
        "base_url": "https://api.groq.com/openai/v1",
        "modelo": "openai/gpt-oss-20b",
    },
}
ORDEN_DE_PRIORIDAD = {"modelscope": 0, "groq": 1}


def _limpiar(valor) -> str:
    """Quita espacios y comillas que a veces se cuelan en el .env."""
    if valor is None:
        return ""
    return str(valor).strip().strip("'\"").strip()


def _cliente() -> httpx.AsyncClient:
    """Cliente HTTP (uno nuevo por llamada; los tests lo reemplazan)."""
    return httpx.AsyncClient(timeout=TIMEOUT_HTTP)


class ProveedorCompat:
    """Proveedor de chat contra cualquier API compatible con OpenAI."""

    def __init__(self, nombre: str, base_url: str, api_key: str, modelo: str):
        self.nombre = nombre
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = (api_key or "").strip()
        self.modelo = (modelo or "").strip()

    def esta_configurado(self) -> bool:
        return bool(self.base_url and self.api_key and self.modelo)

    async def generar_chat(self, mensajes):
        """Llama a {base_url}/chat/completions y devuelve el texto del asistente."""
        if not self.esta_configurado():
            raise IAIndisponibleError(
                f"Proveedor '{self.nombre}' no configurado (revise el .env)"
            )

        url = f"{self.base_url}/chat/completions"
        carga = {
            "model": self.modelo,
            "messages": mensajes,
            "temperature": 0.2,
            "stream": False,
        }
        cabeceras = {"Authorization": f"Bearer {self.api_key}"}

        try:
            async with _cliente() as cliente:
                respuesta = await cliente.post(url, json=carga, headers=cabeceras)
        except httpx.TimeoutException as error:
            raise IAIndisponibleError(
                f"{self.nombre}: timeout esperando al modelo '{self.modelo}'"
            ) from error
        except httpx.HTTPError as error:
            raise IAIndisponibleError(
                f"{self.nombre}: sin conexion con {self.base_url} ({type(error).__name__})"
            ) from error

        if respuesta.status_code in (401, 403):
            raise IAIndisponibleError(
                f"{self.nombre}: clave rechazada (HTTP {respuesta.status_code}). "
                "Revise la API key en el .env"
            )
        if respuesta.status_code == 404:
            raise IAIndisponibleError(
                f"{self.nombre}: el modelo '{self.modelo}' no existe en "
                f"{self.base_url} (HTTP 404). Revise el nombre del modelo en el .env"
            )
        if respuesta.status_code == 429:
            raise IAIndisponibleError(
                f"{self.nombre}: limite de peticiones (HTTP 429), reintente en unos segundos"
            )
        if respuesta.status_code >= 400:
            raise IAIndisponibleError(
                f"{self.nombre}: error HTTP {respuesta.status_code}: {respuesta.text[:200]}"
            )

        try:
            datos = respuesta.json()
            texto = datos["choices"][0]["message"]["content"]
        except (KeyError, IndexError, ValueError) as error:
            raise IAIndisponibleError(
                f"{self.nombre}: respuesta con formato inesperado"
            ) from error

        if not texto or not str(texto).strip():
            raise IAIndisponibleError(
                f"{self.nombre}: el modelo devolvio una respuesta vacia"
            )
        return texto


def _nombre_por_url(url: str) -> str:
    url = (url or "").lower()
    if "modelscope" in url:
        return "modelscope"
    if "groq" in url:
        return "groq"
    return "openai_compat"


def _proveedor_por_prefijo(prefijo: str) -> Optional[ProveedorCompat]:
    """Crea el proveedor desde variables con prefijo fijo (MODELSCOPE_* / GROQ_*)."""
    MAYUS = prefijo.upper()
    clave = _limpiar(os.getenv(f"{MAYUS}_API_KEY"))
    if not clave:
        return None
    defecto = VALORES_POR_DEFECTO.get(prefijo) or VALORES_POR_DEFECTO["modelscope"]
    base_url = _limpiar(os.getenv(f"{MAYUS}_SERVER_URL")) or defecto["base_url"]
    modelo = _limpiar(os.getenv(f"{MAYUS}_MODEL")) or defecto["modelo"]
    return ProveedorCompat(prefijo, base_url, clave, modelo)


def _proveedor_por_url(
    url_var: str, clave_var: str, variables_de_modelo
) -> Optional[ProveedorCompat]:
    """Crea el proveedor desde el estilo URL + KEY (+ modelo), ej. OPENAI_SERVER_URL."""
    url = _limpiar(os.getenv(url_var))
    clave = _limpiar(os.getenv(clave_var))
    if not url or not clave:
        return None
    nombre = _nombre_por_url(url)
    defecto = VALORES_POR_DEFECTO.get(nombre) or VALORES_POR_DEFECTO["modelscope"]
    modelo = ""
    for variable in variables_de_modelo:
        modelo = _limpiar(os.getenv(variable))
        if modelo:
            break
    return ProveedorCompat(nombre, url, clave, modelo or defecto["modelo"])


def _proveedor_por_clave(clave) -> Optional[ProveedorCompat]:
    """Ultimo recurso: detecta la plataforma por el prefijo de la clave (ms- / gsk_)."""
    clave = _limpiar(clave)
    if clave.startswith("ms-"):
        defecto = VALORES_POR_DEFECTO["modelscope"]
        modelo = _limpiar(os.getenv("OPENAI_MODEL")) or defecto["modelo"]
        return ProveedorCompat("modelscope", defecto["base_url"], clave, modelo)
    if clave.startswith("gsk_"):
        defecto = VALORES_POR_DEFECTO["groq"]
        modelo = _limpiar(os.getenv("OPENAI_MODEL")) or defecto["modelo"]
        return ProveedorCompat("groq", defecto["base_url"], clave, modelo)
    return None


_CACHE = None


def crear_proveedores_compat() -> List[ProveedorCompat]:
    """Devuelve los proveedores de nube definidos en el .env, en orden de prioridad.

    Orden: ModelScope (principal) -> Groq (rapido). No repite plataformas y
    solo se detecta una vez por proceso (el .env no cambia en caliente).
    """
    global _CACHE
    if _CACHE is not None:
        return list(_CACHE)

    hallados: List[ProveedorCompat] = []

    def _agregar(proveedor: Optional[ProveedorCompat]) -> None:
        if proveedor and proveedor.esta_configurado():
            if all(p.nombre != proveedor.nombre for p in hallados):
                hallados.append(proveedor)

    _agregar(_proveedor_por_prefijo("modelscope"))
    _agregar(_proveedor_por_prefijo("groq"))
    # Estilo de la documentacion de ModelScope: OPENAI_SERVER_URL + OPENAI_API_KEY
    _agregar(_proveedor_por_url("OPENAI_SERVER_URL", "OPENAI_API_KEY", ("OPENAI_MODEL", "AI_MODEL_TEXT")))
    # Estilo que ya leia el backend: OPENAI_COMPAT_BASE_URL + OPENAI_COMPAT_API_KEY
    _agregar(_proveedor_por_url(
        "OPENAI_COMPAT_BASE_URL",
        "OPENAI_COMPAT_API_KEY",
        ("OPENAI_COMPAT_MODEL", "OPENAI_MODEL", "AI_MODEL_TEXT"),
    ))
    # Ultimo recurso: una clave suelta con prefijo reconocible (ms- / gsk_)
    if not hallados:
        for variable in ("AI_API_KEY", "OPENAI_API_KEY", "OPENAI_COMPAT_API_KEY"):
            candidato = _proveedor_por_clave(os.getenv(variable))
            if candidato:
                hallados.append(candidato)
                break

    hallados.sort(key=lambda p: ORDEN_DE_PRIORIDAD.get(p.nombre, 2))
    for proveedor in hallados:
        logger.info(
            "IA: proveedor de nube detectado en el .env: '%s' (%s, modelo %s)",
            proveedor.nombre,
            proveedor.base_url,
            proveedor.modelo,
        )
    _CACHE = list(hallados)
    return list(hallados)
