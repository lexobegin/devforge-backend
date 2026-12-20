"""DevForge v3 - Manejador HTTP para errores del servicio de IA.

ARCHIVO NUEVO: copiar a  app/ia/manejadores_ia.py  (no se edita).

Se registra desde main.py (ya incluido en el main.py v3 entregado):

    from app.ia.manejadores_ia import registrar_manejadores_ia
    registrar_manejadores_ia(app)

Que hace:
  1) IAIndisponibleError -> responde 503 con {"detalle": "..."} claro,
     en lugar del "500 Internal Server Error" con traceback.
  2) Avisa en el arranque (log WARNING) si la IA quedó sin con qué
     responder: sin respaldos de nube con credenciales (OPENAI_COMPAT_*
     o GEMINI_API_KEY) el chat solo funciona si el motor local (Ollama)
     está activo y con su modelo cargado.
"""
import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.config import settings
from app.ia.llm_provider import IAIndisponibleError

logger = logging.getLogger("devforge")


def registrar_manejadores_ia(app: FastAPI) -> None:
    """Registra el manejador de errores de IA y el aviso de arranque."""

    @app.exception_handler(IAIndisponibleError)
    async def manejar_ia_indisponible(request: Request, exc: IAIndisponibleError) -> JSONResponse:
        logger.warning("IA indisponible (%s %s): %s", request.method, request.url.path, exc)
        mensaje = str(exc)
        # El mismo mensaje en varias claves para que cualquier cliente lo lea.
        return JSONResponse(
            status_code=503,
            headers={"Retry-After": "5"},
            content={"detalle": mensaje, "detail": mensaje, "mensaje": mensaje},
        )

    _avisar_si_ia_sin_respaldo()


def _avisar_si_ia_sin_respaldo() -> None:
    """Aviso de arranque cuando ningún respaldo de nube tiene credenciales."""
    hay_compat = bool(
        (getattr(settings, "OPENAI_COMPAT_BASE_URL", "") or "")
        and (getattr(settings, "OPENAI_COMPAT_API_KEY", "") or "")
    )
    hay_gemini = bool(getattr(settings, "GEMINI_API_KEY", "") or "")
    if hay_compat or hay_gemini:
        return
    logger.warning(
        "IA: ningún respaldo de nube tiene credenciales en el .env "
        "(OPENAI_COMPAT_BASE_URL + OPENAI_COMPAT_API_KEY, o GEMINI_API_KEY). "
        "El chat IA solo funcionará si el motor local (Ollama) está activo "
        "y con su modelo cargado; en caso contrario responderá 503."
    )
