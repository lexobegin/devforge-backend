# app/services/orquestador_agente_service.py
"""
Lógica del ORQUESTADOR DEL AGENTE DEV (módulo G, CU18-CU21) — CICLO 2.

ARCHIVO NUEVO del Ciclo 2 (no existe en el Ciclo 1): en el Ciclo 1 la
tabla `interacciones_ia` guardaba en una sola fila el mensaje, el
contexto y la "acción" que casi nunca se aplicaba (deficiencia 2 del
Ciclo 1). En el Ciclo 2 este service es el CEREBRO del turno del agente:
habla con la cadena de motores, PARSEA la respuesta JSON del modelo y
convierte cada acción propuesta en un documento AccionIA en estado
PROPUESTA. No toca el lienzo (eso lo hace ejecutor_acciones_service, tras
la confirmación del usuario) ni la conversación (mensajes_chat es del
canal, CU16).

Flujo de `procesar_turno()` (contrato fijado y probado por el stub de la
Tanda 15 en canal_service):
1. LLAMADA POR LA CADENA: recorre construir_cadena() en orden y usa el
   primer proveedor que responda (IAIndisponibleError conmuta; ErrorIA NO:
   responder mal no se arregla cambiando de motor). El modelo pedido a
   cada proveedor es `modelo_para("agente")` — el motor grande
   (qwen2.5:7b en Ollama), el rol CU18-CU21.
2. PARSEO: `extraer_json()` (app.ia.prompts) extrae el objeto
   {"texto_respuesta": ..., "acciones": [...]} de la respuesta (con o sin
   bloque ```json). Si el modelo respondió PROSA sin JSON, el turno NO
   falla: la prosa se entrega como texto_respuesta sin acciones
   (decisión documentada; la conversación nunca se pierde).
3. FILTRO DEL VOCABULARIO: cada acción con tipo_accion fuera de
   VOCABULARIO_ACCIONES (los mismos 9 tipos de la cola offline del módulo
   H + GENERAR_CODIGO) o con payload no-dict se DESCARTA y el motivo se
   anexa al texto_respuesta como aviso; las válidas siguen.
4. CREACIÓN DE AccionIA PROPUESTA: una fila por acción válida en la
   colección acciones_ia (id_usuario, id_diagrama, id_mensaje del turno,
   payload íntegro). La acción NACE PROPUESTA: NINGUNA acción se aplica
   sola — el usuario confirma por ids y el ejecutor (T16) aplica.
5. GENERAR_CODIGO: es la única acción que no apunta a un diagrama (se
   persiste con id_diagrama=None). Como el modelo NO puede inventar el
   id_proyecto (regla "NUNCA inventes ids"), el orquestador lo INYECTA
   REAL: lectura mínima del documento Diagrama del turno para tomar su
   id_proyecto y sobrescribir payload["id_proyecto"] (metadato del turno,
   NO lectura/escritura del lienzo). Si el diagrama ya no existe, el
   payload queda como venga y el ejecutor marcará la acción FALLIDA.

Decisiones de diseño:
- EL MODELO AUDITADO es el que REALMENTE respondió (RespuestaProveedorIA.
  modelo): el canal lo persiste en MensajeChat.modelo; el ContextoIA del
  gestor (CU17) ya guardó el solicitado. Así se comparan motores con
  datos reales aunque la cadena conmute.
- requiere_confirmacion = True SOLO si quedaron acciones válidas por
  confirmar (misma semántica del chat general: sin acciones → False).
- SIN ESTADO y sin dependencia del canal/gestor: recibe `mensajes` ya
  ensamblados (formato canónico OpenAI) — el contexto lo armó el gestor
  CU17 y la validación de acceso ya la hizo el canal vía gestor.
- Costura de PRUEBA: `cadena` inyectable en el constructor (dobles del
  arnés); en producción se omite y se construye con construir_cadena().
  La construcción de la cadena es PEREZOSA (en _llamar_cadena, no en
  __init__) para que el parcheo del factory a nivel de módulo funcione en
  pruebas de integración canal → orquestador.

Cambios v3:
- _llamar_cadena OMITE los proveedores sin credenciales (método
  esta_configurado de app/ia/proveedor_respaldo.py; los que no lo
  implementan se intentan igual que antes), registra cada intento con su
  causa en los logs y, si TODOS conmutan, lanza UN error agregado que
  dice qué revisar en el .env (el manejador de app/ia/manejadores_ia.py
  lo entrega al frontend como HTTP 503 con detalle claro, no más 500).
"""

import logging
from dataclasses import dataclass, field
from typing import Any, List, Optional

from beanie import PydanticObjectId

from app.ia.llm_provider import (
    ErrorIA,
    IAIndisponibleError,
    LlmProvider,
    RespuestaProveedorIA,
    construir_cadena,
)
from app.ia.prompts import VOCABULARIO_ACCIONES, extraer_json
from app.models.accion_ia import AccionIA
from app.repositories.accion_ia_repository import AccionIARepository
from app.repositories.diagrama_repository import DiagramaRepository
from app.schemas.agente_schema import AccionIAPropuesta

logger = logging.getLogger("devforge")


# ======================================================================
# Resultado del turno (lo que consume canal_service)
# ======================================================================
@dataclass
class TurnoAgente:
    """
    Salida del orquestador para un turno del Agente Dev:
    - texto_respuesta: explicación en lenguaje natural (JSON del modelo,
      prosa recortada si no hubo JSON, con avisos de acciones descartadas).
    - acciones_propuestas: acciones válidas ya PERSISTIDAS como AccionIA
      (estado PROPUESTA), en el formato ligero AccionIAPropuesta; el
      frontend confirma por ids que obtiene del listado de pendientes del
      ejecutor (AccionIAResponse), no de aquí.
    - modelo: motor que REALMENTE respondió (auditoría en MensajeChat).
    - requiere_confirmacion: True solo si hay acciones por confirmar.
    """

    texto_respuesta: str
    acciones_propuestas: list[AccionIAPropuesta] = field(default_factory=list)
    modelo: str = ""
    requiere_confirmacion: bool = False


# ======================================================================
# Firma de acciones (v4.4 — dedupe de propuestas reemplazadas)
# ======================================================================
def _firma_accion(tipo_accion: str, payload: dict) -> Optional[str]:
    """
    Huella lógica de una acción sobre el diagrama: acciones DISTINTAS del
    modelo con la misma firma compiten por el mismo objetivo (dos
    CREAR_CLASE "Horario" en turnos seguidos) y la VIEJA debe descartarse
    cuando llega una nueva, para que la confirmación no aplique duplicados
    (dos clases Horario en el lienzo) ni ediciones desactualizadas.
    None = acción sin objetivo único (GENERAR_CODIGO, payload incompleto):
    no participa del dedupe.
    """
    datos = payload or {}
    tipo = (tipo_accion or "").strip().upper()

    def _s(*partes: Any) -> Optional[str]:
        limpios = [str(p).strip() for p in partes if p not in (None, "")]
        if len(limpios) < len(partes):
            return None
        return f"{tipo}|{'|'.join(limpios)}"

    if tipo == "CREAR_CLASE":
        nombre = str(datos.get("nombre") or "").strip().casefold()
        return _s(nombre)
    if tipo in ("MODIFICAR_CLASE", "ELIMINAR_CLASE"):
        return _s(datos.get("id_clase"))
    if tipo == "AGREGAR_ATRIBUTO":
        return _s(
            datos.get("id_clase"),
            str(datos.get("nombre") or "").strip().casefold(),
        )
    if tipo in ("MODIFICAR_ATRIBUTO", "ELIMINAR_ATRIBUTO"):
        return _s(datos.get("id_atributo"))
    if tipo == "CREAR_RELACION":
        return _s(
            datos.get("id_clase_origen"),
            datos.get("id_clase_destino"),
            str(datos.get("tipo_relacion") or "").strip().upper(),
        )
    if tipo == "ELIMINAR_RELACION":
        return _s(datos.get("id_relacion"))
    return None


# ======================================================================
# OrquestadorAgenteService
# ======================================================================
class OrquestadorAgenteService:
    """
    Cerebro del Agente Dev (CU18-CU21): cadena de motores → JSON →
    AccionIA PROPUESTA. El lienzo NO lo toca: propone y espera la
    confirmación del usuario (ejecutor_acciones_service).
    """

    def __init__(
        self,
        cadena: Optional[List[LlmProvider]] = None,
    ) -> None:
        """
        `cadena` es una costura de PRUEBA (inyección de dobles del arnés);
        en producción se omite y _llamar_cadena() materializa
        construir_cadena(). La construcción es perezosa para que el
        factory sea parcheable a nivel de módulo en pruebas de integración.
        """
        self.acciones = AccionIARepository()
        self.diagramas = DiagramaRepository()
        self._cadena_inyectada = cadena

    # ==================================================================
    # PUNTO DE ENTRADA (contrato fijado en canal_service, T15)
    # ==================================================================
    async def procesar_turno(
        self,
        *,
        id_usuario: PydanticObjectId,
        id_diagrama: PydanticObjectId,
        mensajes: List[dict],
        id_mensaje_origen: Optional[PydanticObjectId],
    ) -> TurnoAgente:
        """
        Turno del AGENTE DEV: llama a la cadena con el contexto armado por
        el gestor (CU17), parsea la respuesta y persiste las acciones
        PROPUESTA. El `id_mensaje_origen` es el mensaje USUARIO que el
        canal persistió antes de llamar (traza mensaje ↔ acciones).
        """
        respuesta = await self._llamar_cadena(mensajes)

        texto, acciones_brutas = self._interpretar(respuesta.texto)

        # v4.4 — pendientes ANTES de crear las nuevas: toda AccionIA
        # PROPUESTA anterior del diagrama con la MISMA firma que una
        # acción nueva queda RECHAZADA ("reemplazada"), para que la
        # confirmación (botón o texto) no aplique dos veces el mismo
        # objetivo (p. ej. la clase Horario propuesta en turnos seguidos).
        try:
            pendientes_previos = list(
                await self.acciones.list_pendientes_by_diagrama(id_diagrama)
            )
        except Exception:  # noqa: BLE001 — sin pendientes el turno sigue
            pendientes_previos = []

        propuestas: list[AccionIAPropuesta] = []
        firmas_del_turno: set[str] = set()
        avisos_dedupe: list[str] = []
        for tipo, payload, descripcion in acciones_brutas:
            if tipo == "GENERAR_CODIGO":
                # Única acción sin diagrama: el backend inyecta el
                # id_proyecto REAL (el modelo no puede inventarlo).
                payload = await self._fijar_id_proyecto(payload, id_diagrama)

            firma = _firma_accion(tipo, payload)
            if firma:
                # a) duplicado DENTRO del mismo turno (el modelo propone
                #    dos veces lo mismo): solo la primera se persiste.
                if firma in firmas_del_turno:
                    avisos_dedupe.append(
                        f"acción duplicada descartada ({tipo}): ya estaba "
                        "propuesta en este mismo turno"
                    )
                    continue
                firmas_del_turno.add(firma)
                # b) propuestas VIEJAS con el mismo objetivo: reemplazadas.
                for vieja in pendientes_previos:
                    if (
                        vieja.estado == "PROPUESTA"
                        and _firma_accion(vieja.tipo_accion, vieja.payload)
                        == firma
                    ):
                        vieja.marcar_rechazada(
                            "Reemplazada por una propuesta más reciente del "
                            "Agente Dev"
                        )
                        try:
                            await self.acciones.update(vieja)
                        except Exception as exc:  # noqa: BLE001
                            logger.warning(
                                "No se pudo descartar la propuesta vieja "
                                "%s: %s",
                                vieja.id,
                                exc,
                            )

            accion = await self.acciones.create(
                AccionIA(
                    id_usuario=id_usuario,
                    id_diagrama=None if tipo == "GENERAR_CODIGO" else id_diagrama,
                    id_mensaje=id_mensaje_origen,
                    tipo_accion=tipo,
                    payload=payload,
                    estado="PROPUESTA",
                )
            )
            propuestas.append(
                AccionIAPropuesta(
                    # v4: el id real del documento AccionIA viaja en la
                    # respuesta: el frontend confirma DIRECTAMENTE por id
                    # (antes solo tipo/payload y tenía que listar por
                    # mensaje — fuente del bug del "✓ Aplicado" sin efecto).
                    id=str(accion.id),
                    tipo_accion=accion.tipo_accion,
                    payload=accion.payload,
                    descripcion=descripcion,
                )
            )

        if avisos_dedupe:
            texto = texto.rstrip() + "\n\n" + "\n".join(
                f"(Aviso: {a}.)" for a in avisos_dedupe
            )

        return TurnoAgente(
            texto_respuesta=texto,
            acciones_propuestas=propuestas,
            modelo=respuesta.modelo,
            requiere_confirmacion=bool(propuestas),
        )

    # ==================================================================
    # CADENA DE PROVEEDORES (misma conmutación que el chat general)
    # ==================================================================
    async def _llamar_cadena(self, mensajes: List[dict]) -> RespuestaProveedorIA:
        """
        Recorre la cadena en orden y usa el primer proveedor que responda.

        v3:
        - Sin credenciales → el proveedor se OMITE (no se gasta la llamada):
          se detecta con esta_configurado() (app/ia/proveedor_respaldo.py);
          los proveedores que no lo implementan se intentan igual que antes.
        - IAIndisponibleError conmuta al siguiente; ErrorIA se PROPAGA
          (reintentar con otro motor no arregla una respuesta inválida).
        - Cada intento y cada fallo quedan en los logs con su causa.
        - Si TODOS conmutan se lanza UN error agregado que lista los
          intentos y qué variables del .env revisar (el manejador de
          app/ia/manejadores_ia.py lo entrega como HTTP 503 con detalle).
        """
        cadena = self._cadena_inyectada or construir_cadena()
        ultimo_error: Optional[Exception] = None
        intentos: List[str] = []

        for proveedor in cadena:
            nombre = getattr(proveedor, "nombre", None) or type(proveedor).__name__

            # v3: sin credenciales no se intenta (estado normal de un respaldo).
            esta_config = getattr(proveedor, "esta_configurado", None)
            if callable(esta_config) and not esta_config():
                logger.warning(
                    "IA: proveedor '%s' omitido (no configurado; revise el .env)",
                    nombre,
                )
                intentos.append(f"{nombre}: no configurado")
                continue

            try:
                logger.info("IA: intentando con el proveedor '%s'", nombre)
                return await proveedor.generar_chat(
                    mensajes,
                    modelo=proveedor.modelo_para("agente"),
                )
            except IAIndisponibleError as exc:
                logger.warning("IA: proveedor '%s' indisponible: %s", nombre, exc)
                intentos.append(f"{nombre}: {exc}")
                ultimo_error = exc  # conmutar: intentar el siguiente
                continue
            except ErrorIA as exc:
                # Igual que antes: una respuesta inválida NO se arregla
                # cambiando de motor → se propaga (ahora con su log).
                logger.error("IA: el proveedor '%s' respondió mal: %s", nombre, exc)
                raise

        detalle = "; ".join(intentos) if intentos else "cadena de proveedores vacía"
        raise IAIndisponibleError(
            "Ningún proveedor IA respondió para el Agente Dev. "
            f"Intentos: [{detalle}]. "
            "Revise el .env del backend: motor local activo (Ollama con su "
            "modelo cargado) y respaldos de nube (OPENAI_COMPAT_BASE_URL + "
            "OPENAI_COMPAT_API_KEY, o GEMINI_API_KEY)."
        ) from ultimo_error

    # ==================================================================
    # INTERPRETACIÓN DE LA RESPUESTA DEL MODELO
    # ==================================================================
    def _interpretar(self, texto_modelo: str) -> tuple[str, list[tuple[str, dict, Optional[str]]]]:
        """
        Respuesta cruda del motor → (texto_respuesta, acciones válidas).

        - Objeto JSON esperado: {"texto_respuesta": str,
          "acciones": [{"tipo_accion": str, "payload": dict,
                        "descripcion": str?}]}.
        - Sin JSON parseable o forma inesperada (lista, string…) → la
          prosa completa se entrega como texto_respuesta SIN acciones
          (el turno no se pierde; decisión documentada).
        - Acciones descartadas (tipo fuera del vocabulario, payload no
          dict, item no-dict) anexan un aviso al texto_respuesta y NO se
          persisten: el vocabulario es cerrado (módulo H + GENERAR_CODIGO).
        """
        datos: Any = extraer_json(texto_modelo)

        if not isinstance(datos, dict):
            # Prosa sin JSON (o JSON de forma inesperada): responder solo
            # con texto, sin acciones ni confirmación.
            return texto_modelo.strip(), []

        texto = datos.get("texto_respuesta")
        if not isinstance(texto, str) or not texto.strip():
            # Modelo parsimonioso: texto genérico en español.
            total = len(datos.get("acciones") or [])
            texto = (
                f"Propuse {total} acción(es) para tu solicitud."
                if total
                else "Revisé tu solicitud; no propongo cambios por ahora."
            )

        acciones: list[tuple[str, dict, Optional[str]]] = []
        descartes: list[str] = []
        for item in datos.get("acciones") or []:
            if not isinstance(item, dict):
                descartes.append(
                    "acción descartada: el item no es un objeto JSON"
                )
                continue
            tipo = str(item.get("tipo_accion", "")).strip().upper()
            if tipo not in VOCABULARIO_ACCIONES:
                descartes.append(
                    f"acción descartada: tipo '{tipo or 'vacío'}' "
                    f"está fuera del vocabulario soportado"
                )
                continue
            payload = item.get("payload")
            if payload is None:
                payload = {}
            if not isinstance(payload, dict):
                descartes.append(
                    f"acción descartada ({tipo}): el payload no es un objeto"
                )
                continue
            descripcion = item.get("descripcion")
            if isinstance(descripcion, str):
                # El esquema AccionIAPropuesta limita descripcion a 255.
                descripcion = descripcion.strip()[:255] or None
            else:
                descripcion = None
            acciones.append((tipo, payload, descripcion))

        if descartes:
            texto = texto.rstrip() + "\n\n" + "\n".join(
                f"(Aviso: {d}.)" for d in descartes
            )
        return texto, acciones

    # ==================================================================
    # GENERAR_CODIGO: inyección del id_proyecto REAL
    # ==================================================================
    async def _fijar_id_proyecto(
        self,
        payload: dict,
        id_diagrama: PydanticObjectId,
    ) -> dict:
        """
        GENERAR_CODIGO no puede depender de que el modelo "recuerde" el
        id del proyecto (regla: NUNCA inventes ids): el orquestador toma
        el id_proyecto REAL del diagrama del turno (lectura mínima de
        metadatos del documento; el lienzo no se toca) y sobrescribe
        payload["id_proyecto"]. Si el diagrama ya no existe, el payload
        queda intacto y el ejecutor marcará la acción FALLIDA.
        """
        diagrama = await self.diagramas.get_by_id(id_diagrama)
        if diagrama is not None:
            payload = dict(payload)  # no mutar el dict del modelo
            payload["id_proyecto"] = str(diagrama.id_proyecto)
        return payload
