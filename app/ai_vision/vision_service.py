# app/ai_vision/vision_service.py
"""
Servicio orquestador del reconocimiento de bocetos/imágenes de diagramas.

Flujo:
1. Recibe los bytes de la imagen.
2. Llama a SketchRecognizer para detectar cajas, texto y líneas (local:
   OpenCV + pytesseract).
3. Llama a UMLReconstructor para reconstruir clases, atributos,
   operaciones y relaciones.
4. Devuelve un `VisionReconocimientoResponse` con la estructura resultante
   lista para que el cliente la inserte en el diagrama.

v4 — RESPALDO CON MODELO DE VISIÓN LLM (adiós "ClaseN"):
- Si el pipeline LOCAL no encontró ninguna clase (imagen oscura, foto con
  poco contraste, OCR ausente, umbral que no cierra las cajas…), se
  consulta el modelo de visión LLM de app/ia/vision_ia.py:
      1) Groq  (meta-llama/llama-4-scout-17b-16e-instruct, GROQ_API_KEY)
      2) Gemini (gemini-2.0-flash, GEMINI_API_KEY)
- El LLM devuelve JSON estructurado {clases, relaciones}; se normaliza al
  MISMO formato que produce el reconstructor local (clases con atributos
  y operaciones completas, relaciones con ids locales "ia-clase-N") para
  que el cliente lo inserte igual que siempre.
- Si tampoco hay claves de visión, se devuelve el resultado local con sus
  advertencias (comportamiento del Ciclo 1, sin romper nada).

Dependencias del respaldo: solo las API keys en el .env (sin OpenCV en el
camino del LLM). Las excepciones que usa (AIServiceError,
BadRequestError) existen en el exceptions real del Ciclo 2 (Tanda 19).
"""

import logging
from typing import Any, Optional

from app.config import settings
from app.core.exceptions import AIServiceError, BadRequestError
from app.schemas.ia_schema import VisionReconocimientoResponse

logger = logging.getLogger("devforge.ai_vision")

# Los 6 tipos de relación válidos del lienzo (diagrama_schema.TipoRelacion)
TIPOS_RELACION_VALIDOS = {
    "ASOCIACION",
    "AGREGACION",
    "COMPOSICION",
    "DEPENDENCIA",
    "GENERALIZACION",
    "REALIZACION",
}

# Palabras del LLM → símbolos UML de visibilidad (puente del ejecutor)
_MAPA_VISIBILIDAD = {
    "+": "+",
    "-": "-",
    "#": "#",
    "~": "~",
    "PUBLICO": "+",
    "PÚBLICO": "+",
    "PRIVADO": "-",
    "PROTEGIDO": "#",
    "PAQUETE": "~",
    "PACKAGE": "~",
}


def _adivinar_mime(imagen_bytes: bytes) -> Optional[str]:
    """MIME por números mágicos (el LLM necesita el content-type correcto)."""
    if imagen_bytes[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if imagen_bytes[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if imagen_bytes[:4] == b"RIFF" and imagen_bytes[8:12] == b"WEBP":
        return "image/webp"
    if imagen_bytes[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return None


def _visibilidad_uml(valor: Any) -> str:
    """Palabra o símbolo del LLM → símbolo UML (+ - # ~)."""
    texto = str(valor or "").strip().upper()
    return _MAPA_VISIBILIDAD.get(texto, "-")


class VisionService:
    """Servicio de IA de visión para bocetos de diagramas."""

    def __init__(self) -> None:
        # Import diferido: si OpenCV/NumPy no están instalados, el módulo
        # arranca igual y solo falla cuando se invoca el reconocimiento.
        from app.ai_vision.sketch_recognition import SketchRecognizer
        from app.ai_vision.uml_reconstructor import UMLReconstructor

        self.recognizer = SketchRecognizer()
        self.reconstructor = UMLReconstructor()

    # ------------------------------------------------------------------
    # API pública
    # ------------------------------------------------------------------
    async def reconocer_boceto(
        self,
        *,
        imagen_bytes: bytes,
        nombre_archivo: str = "boceto",
        idioma: str = "es",
    ) -> VisionReconocimientoResponse:
        """
        Ejecuta el pipeline completo: detección local + reconstrucción y,
        si el detector local no encontró clases, respaldo con el modelo
        de visión LLM (Groq/Gemini según claves del .env).
        """
        if not imagen_bytes:
            raise BadRequestError("La imagen está vacía")

        # v4.4 — errores REALES del modelo de visión: se recogen y se
        # entregan al usuario en `advertencias` (antes se tragaban y el
        # usuario veía SOLO el aviso genérico "si no hay claves de visión",
        # imposible de diagnosticar cuando la clave SÍ estaba configurada).
        errores_ia: list[str] = []

        try:
            deteccion = self.recognizer.detectar(
                imagen_bytes, idioma=idioma
            )
        except RuntimeError as exc:
            # Dependencias de visión no instaladas → directamente el LLM
            logger.warning(
                "Visión local no disponible (%s); se intenta con el LLM", exc
            )
            fallback = await self._reconocer_con_llm(
                imagen_bytes, errores=errores_ia
            )
            if fallback is not None:
                return VisionReconocimientoResponse(
                    exito=True,
                    confianza=fallback["confianza"],
                    diagrama_reconstruido=fallback["diagrama"],
                    advertencias=fallback["advertencias"],
                    imagen_procesada_url=None,
                )
            raise AIServiceError(str(exc)) from exc
        except ValueError as exc:
            raise BadRequestError(str(exc)) from exc
        except Exception as exc:
            logger.exception("Error en detección de boceto")
            raise AIServiceError(
                f"Error inesperado al procesar la imagen: {exc}"
            ) from exc

        try:
            diagrama = self.reconstructor.reconstruir(deteccion)
        except Exception as exc:
            logger.exception("Error en reconstrucción UML")
            raise AIServiceError(
                f"Error inesperado al reconstruir el diagrama: {exc}"
            ) from exc

        # ------------------------------------------------------------------
        # v4: el detector local no encontró clases → modelo de visión LLM
        # ------------------------------------------------------------------
        if not diagrama.get("clases"):
            advertencias_locales = list(diagrama.get("advertencias", []))
            fallback = await self._reconocer_con_llm(
                imagen_bytes, errores=errores_ia
            )
            if fallback is not None:
                return VisionReconocimientoResponse(
                    exito=True,
                    confianza=fallback["confianza"],
                    diagrama_reconstruido=fallback["diagrama"],
                    advertencias=advertencias_locales + fallback["advertencias"],
                    imagen_procesada_url=None,
                )
            # v4.4: sin respaldo, el aviso local genérico se sustituye por
            # la CAUSA REAL (claves ausentes, modelo sin visión, timeout…)
            # para que el usuario sepa EXACTAMENTE qué revisar del .env.
            advertencias_finales = list(errores_ia)
            if advertencias_finales:
                advertencias_finales.append(
                    "El detector local (OpenCV/OCR) tampoco encontró cajas: "
                    "pruebe con una imagen más nítida o con más contraste."
                )
            else:
                advertencias_finales = advertencias_locales
            confianza = self._calcular_confianza(deteccion, diagrama)
            return VisionReconocimientoResponse(
                exito=False,
                confianza=confianza,
                diagrama_reconstruido={
                    "clases": diagrama.get("clases", []),
                    "relaciones": diagrama.get("relaciones", []),
                },
                advertencias=advertencias_finales,
                imagen_procesada_url=None,
            )

        confianza = self._calcular_confianza(deteccion, diagrama)

        return VisionReconocimientoResponse(
            exito=len(diagrama.get("clases", [])) > 0,
            confianza=confianza,
            diagrama_reconstruido={
                "clases": diagrama.get("clases", []),
                "relaciones": diagrama.get("relaciones", []),
            },
            advertencias=diagrama.get("advertencias", []) + errores_ia,
            imagen_procesada_url=None,   # no persistimos la imagen en esta versión
        )

    # ------------------------------------------------------------------
    # v4: respaldo con el modelo de visión LLM (Groq → Gemini)
    # ------------------------------------------------------------------
    async def _reconocer_con_llm(
        self,
        imagen_bytes: bytes,
        *,
        errores: list[str],
    ) -> Optional[dict]:
        """
        Analiza la imagen con el LLM de visión y normaliza el JSON al
        formato del diagrama reconstruido.

        v4.4: devuelve None si no hay claves de visión, si el modelo falla
        o si no encontró clases — pero ANTES apila en `errores` la CAUSA
        REAL de cada intento (el detalle del IAIndisponibleError de
        app/ia/vision_ia.py: qué proveedores se probaron, qué modelos
        aceptan imágenes y qué variable del .env falta). El llamador
        incluye esas cadenas en `advertencias` de la respuesta HTTP.
        """
        try:
            from app.ia.vision_ia import analizar_imagen, extraer_json
        except Exception as exc:  # pragma: no cover — defensa
            logger.warning("Módulo vision_ia no disponible: %s", exc)
            errores.append(
                f"Visión IA: el módulo de visión no está disponible ({exc})."
            )
            return None

        mime = _adivinar_mime(imagen_bytes)
        if mime is None:
            logger.warning("Visión LLM: tipo de imagen no reconocido")
            errores.append(
                "Visión IA: el archivo no es una imagen reconocible "
                "(se esperaba PNG, JPEG, WEBP o GIF)."
            )
            return None

        try:
            texto = await analizar_imagen(imagen_bytes, mime=mime, consigna="")
        except Exception as exc:
            logger.warning("Visión LLM sin resultado: %s", exc)
            detalle = (str(exc) or type(exc).__name__).strip()
            errores.append(
                "Visión IA no pudo analizar la imagen: " + detalle[:500]
            )
            return None

        datos = extraer_json(texto) or {}
        clases_brutas = datos.get("clases")
        if not isinstance(clases_brutas, list) or not clases_brutas:
            logger.info("Visión LLM: no encontró clases en la imagen")
            errores.append(
                "Visión IA: el modelo respondió pero NO encontró clases de "
                "UML en la imagen (pruebe una imagen más nítida, con las "
                "cajas bien visibles, o una captura en lugar de una foto)."
            )
            return None

        # ---- normalizar clases (mismo formato del reconstructor local) ----
        clases: list[dict[str, Any]] = []
        indice_ids: dict[str, str] = {}
        tope = max(1, int(getattr(settings, "VISION_MAX_CLASES", 30)))
        for i, clase in enumerate(clases_brutas[:tope]):
            if not isinstance(clase, dict):
                continue
            nombre = str(clase.get("nombre") or "").strip()
            if not nombre:
                continue
            id_local = f"ia-clase-{i}"
            # El LLM puede referenciar por id propuesto o por nombre
            indice_ids[str(clase.get("id") or "").strip()] = id_local
            indice_ids[nombre.casefold()] = id_local

            atributos: list[dict[str, Any]] = []
            for j, a in enumerate(clase.get("atributos") or []):
                if not isinstance(a, dict):
                    continue
                nombre_a = str(a.get("nombre") or "").strip()
                if not nombre_a:
                    continue
                atributos.append({
                    "nombre": nombre_a[:100],
                    "tipo_dato": (str(a.get("tipo_dato") or "str").strip() or "str")[:50],
                    "visibilidad": _visibilidad_uml(a.get("visibilidad")),
                    "es_estatico": bool(a.get("es_estatico")),
                    "valor_defecto": (
                        str(a.get("valor_defecto"))[:100]
                        if a.get("valor_defecto") not in (None, "")
                        else None
                    ),
                    "orden": j,
                })

            operaciones: list[dict[str, Any]] = []
            for j, o in enumerate(clase.get("operaciones") or []):
                if not isinstance(o, dict):
                    continue
                nombre_o = str(o.get("nombre") or "").strip()
                if not nombre_o:
                    continue
                operaciones.append({
                    "nombre": nombre_o[:150],
                    "tipo_retorno": (
                        str(o.get("tipo_retorno") or o.get("tipo_dato") or "").strip()[:50]
                        or None
                    ),
                    "visibilidad": _visibilidad_uml(o.get("visibilidad") or "+"),
                    "es_estatico": bool(o.get("es_estatico")),
                    "orden": j,
                    "parametros": [],
                })

            clases.append({
                "id": id_local,
                "nombre": nombre[:150],
                "es_abstracta": bool(clase.get("es_abstracta")),
                "estereotipo": None,
                "pos_x": 0.0,
                "pos_y": 0.0,
                "atributos": atributos,
                "operaciones": operaciones,
            })

        if not clases:
            return None

        # ---- normalizar relaciones (por id o por nombre de clase) ----
        relaciones: list[dict[str, Any]] = []
        for j, relacion in enumerate(datos.get("relaciones") or []):
            if not isinstance(relacion, dict):
                continue
            tipo = str(relacion.get("tipo") or "ASOCIACION").strip().upper()
            tipo = {"HERENCIA": "GENERALIZACION"}.get(tipo, tipo)
            if tipo not in TIPOS_RELACION_VALIDOS:
                continue
            origen = indice_ids.get(
                str(relacion.get("origen") or "").strip().casefold()
            )
            destino = indice_ids.get(
                str(relacion.get("destino") or "").strip().casefold()
            )
            if not origen or not destino or origen == destino:
                continue

            def _mult(valor: Any) -> Optional[str]:
                texto = str(valor or "").strip()
                return texto[:10] or None

            relaciones.append({
                "id": f"ia-rel-{j}",
                "id_clase_origen": origen,
                "id_clase_destino": destino,
                "tipo_relacion": tipo,
                "multiplicidad_origen": _mult(relacion.get("multiplicidad_origen")),
                "multiplicidad_destino": _mult(relacion.get("multiplicidad_destino")),
                "nombre_asociacion": (
                    str(relacion.get("nombre") or "").strip()[:100] or None
                ),
                "clase_asociacion_id": None,
            })

        return {
            "diagrama": {"clases": clases, "relaciones": relaciones},
            "confianza": 0.8,
            "advertencias": [
                "Diagrama reconocido con el modelo de visión IA "
                "(respaldo LLM, sin OCR local)."
            ],
        }

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _calcular_confianza(
        self, deteccion: Any, diagrama: dict[str, Any]
    ) -> float:
        """
        Calcula una confianza aproximada en [0, 1] según:
        - Porcentaje de cajas con texto reconocido
        - Cantidad total de clases detectadas
        - Cantidad de miembros (atributos + operaciones)
        """
        cajas = getattr(deteccion, "cajas", []) or []
        if not cajas:
            return 0.0

        con_texto = sum(1 for c in cajas if c.lineas_texto)
        ratio_texto = con_texto / len(cajas)

        clases = diagrama.get("clases", []) or []
        total_miembros = sum(
            len(c.get("atributos", [])) + len(c.get("operaciones", []))
            for c in clases
        )

        # Normalizaciones simples (0-1)
        factor_clases = min(len(clases) / 5.0, 1.0)         # 5+ clases → 1.0
        factor_miembros = min(total_miembros / 15.0, 1.0)   # 15+ miembros → 1.0

        # Promedio ponderado
        confianza = (
            ratio_texto * 0.5
            + factor_clases * 0.3
            + factor_miembros * 0.2
        )
        return round(min(max(confianza, 0.0), 1.0), 3)


# ======================================================================
# Instancia por defecto (no se usa como singleton; los routers crean una)
# ======================================================================
def get_vision_service() -> VisionService:
    return VisionService()
