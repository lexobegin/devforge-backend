# app/ia/proveedor_groq.py
"""
Respaldo GROQ del módulo G — v4.

NUEVO v4 (cierra el item "ModelScope + Groq" de la v3): la API de Groq
(https://api.groq.com/openai/v1) es compatible con el dialecto OpenAI,
así que el proveedor es un hermano de OpenAICompatProvider con sus
PROPIAS variables del .env (no comparte OPENAI_COMPAT_*):

    GROQ_API_KEY  = gsk_...
    GROQ_MODEL    = openai/gpt-oss-20b
    GROQ_BASE_URL = https://api.groq.com/openai/v1   (opcional)

Cómo entra a la cadena (construir_cadena de app/ia/llm_provider.py):
- Si el .env lista "groq" en IA_PROVIDER / IA_CADENA_RESPALDO, entra en
  esa posición.
- Además, si GROQ_API_KEY está definida y "groq" NO aparece en la cadena,
  se agrega automáticamente como ÚLTIMO respaldo (así la clave del .env
  se usa sin tocar IA_CADENA_RESPALDO).

Groq NO ofrece embeddings públicos: incrustar() lanza IAIndisponibleError
para que la cadena conmute al siguiente proveedor (es la señal de
conmutación del contrato, no un error del llamante).
"""

from typing import Any, Dict, List, Optional

import httpx

from app.config import Settings
from app.ia.llm_provider import (
    ErrorIA,
    IAIndisponibleError,
    RespuestaEmbeddingsIA,
    RespuestaProveedorIA,
)
from app.ia.proveedor_respaldo import _RespaldoBase

_BASE_GROQ = "https://api.groq.com/openai/v1"


class GroqProvider(_RespaldoBase):
    """Habla con la API de Groq (dialecto OpenAI, respuesta rápida)."""

    nombre = "groq"

    def __init__(
        self,
        settings: Optional[Settings] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ):
        super().__init__(settings, transport)
        self._base_url = (
            self.settings.GROQ_BASE_URL or _BASE_GROQ
        ).rstrip("/")
        self._api_key = self.settings.GROQ_API_KEY or ""

    # ------------------------------------------------------------------
    @property
    def modelo_texto(self) -> str:
        return self.settings.GROQ_MODEL

    @property
    def modelo_ligero(self) -> str:
        # Groq no distingue motor grande/liviano: usa el configurado
        return self.settings.GROQ_MODEL

    @property
    def modelo_embeddings(self) -> str:
        # Sin embeddings en Groq; nunca debería pedirse (incrustar conmuta)
        return self.settings.GROQ_MODEL

    def _falta_configuracion(self) -> Optional[str]:
        if not self._api_key:
            return "GROQ_API_KEY"
        return None

    def _url_salud(self) -> str:
        return f"{self._base_url}/models"

    def _encabezados(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self._api_key}"}

    # ------------------------------------------------------------------
    async def generar_chat(
        self,
        mensajes: List[Dict[str, str]],
        modelo: Optional[str] = None,
        temperatura: float = 0.2,
    ) -> RespuestaProveedorIA:
        self._si_no_configurado()
        self._validar_mensajes(mensajes)
        modelo = modelo or self.modelo_para("agente")
        cliente = self._obtener_cliente(float(self.settings.IA_TIMEOUT_SECONDS))

        cuerpo: Dict[str, Any] = {
            "model": modelo,
            "messages": mensajes,  # formato OpenAI nativo
            "temperature": temperatura,
        }
        inicio = self._medir()
        try:
            respuesta = await cliente.post(
                f"{self._base_url}/chat/completions",
                json=cuerpo,
                headers=self._encabezados(),
            )
        except httpx.HTTPError as exc:
            raise self._envolver_falla_red(exc, self.nombre) from exc

        if respuesta.status_code in (401, 403):
            raise IAIndisponibleError(
                f"{self.nombre}: clave rechazada (HTTP {respuesta.status_code}); "
                "revise GROQ_API_KEY en el .env"
            )
        if respuesta.status_code == 429:
            raise IAIndisponibleError(
                f"{self.nombre}: limite de peticiones (HTTP 429)"
            )
        if respuesta.status_code >= 500:
            raise IAIndisponibleError(
                f"{self.nombre} respondió {respuesta.status_code} en /chat/completions"
            )
        if respuesta.status_code >= 400:
            raise ErrorIA(
                f"{self.nombre} rechazó la petición (HTTP {respuesta.status_code}): "
                f"{respuesta.text[:300]}"
            )

        datos = respuesta.json()
        try:
            texto = (datos["choices"][0]["message"]["content"] or "").strip()
        except (KeyError, IndexError, TypeError):
            raise ErrorIA(
                f"Respuesta de {self.nombre} sin 'choices[0].message.content'"
            ) from None
        if not texto:
            raise ErrorIA(f"{self.nombre} devolvió una respuesta vacía")

        uso = datos.get("usage") or {}
        return RespuestaProveedorIA(
            texto=texto,
            modelo=datos.get("model", modelo),
            proveedor=self.nombre,
            tokens_prompt=uso.get("prompt_tokens"),
            tokens_respuesta=uso.get("completion_tokens"),
            latencia_seg=self._latencia(inicio),
            crudo=datos,
        )

    # ------------------------------------------------------------------
    async def incrustar(
        self, texto: str, modelo: Optional[str] = None
    ) -> RespuestaEmbeddingsIA:
        # Groq no expone embeddings: conmutar al siguiente de la cadena.
        raise IAIndisponibleError(
            "groq no ofrece embeddings; conmutando al siguiente proveedor"
        )
